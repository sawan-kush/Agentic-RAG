# LangGraph orchestration + LangGraph Studio

LangGraph now decides **which step runs next** for every chat message. The steps themselves are the same functions as
before (router, retriever, verifier, SQL / Python / web tools); the graph wires them together and makes the path visible.

`main.py`, `voice.py` and the frontend are unchanged: they still call `run_pipeline()` and get the same NDJSON events.

## The graph

```mermaid
flowchart TD
  S([start]) --> prepare_input --> cache_lookup
  cache_lookup -- hit --> finalize
  cache_lookup -- miss --> route_query
  route_query -- tools chosen, SQL not allowed --> sql_denied --> finalize
  route_query -- tools chosen --> T[tool_vector / tool_database / tool_web / tool_scrape<br/>run in parallel] --> join_tools
  join_tools -- python needed --> tool_python --> tool_generate
  join_tools -- no python --> tool_generate
  route_query -- python only --> tool_python
  route_query -- direct chit-chat --> direct_answer
  direct_answer -- needs live data --> tool_web
  direct_answer -- answered --> finalize
  route_query -- document list --> metadata_sql --> finalize
  route_query -- documents --> rewrite_query --> retrieve_docs --> generate_answer
  generate_answer -- general knowledge / "not found" --> finalize
  generate_answer --> verify_answer
  verify_answer -- ungrounded, first try --> widen_search --> retrieve_docs
  verify_answer -- done --> finalize
  tool_generate --> finalize --> E([end])
```

| Node | What it does (existing code it calls) |
|---|---|
| `prepare_input` | normalises history |
| `cache_lookup` / `finalize` | Redis answer cache: lookup, and store-then-`done` (`pipeline.answer_cache_key`, `cache_ttl`) |
| `route_query` | LLM router + regex backstop + documents-first override (`pipeline.decide_route`) |
| `rewrite_query` | standalone search queries (`retriever.make_queries`); skipped LLM call for short first questions |
| `retrieve_docs` | Pinecone dense + Postgres full-text, merged with RRF (`retriever.retrieve`) |
| `generate_answer` | streamed draft, `[[GENERAL]]` handling (`pipeline.stream_docs_first`) |
| `verify_answer` / `widen_search` | grounding check; one retry with top-k 12 |
| `sql_denied` | business-SQL authorization, checked **before** any tool runs; fails closed |
| `tool_*` | one node per tool (`orchestrator.run_stage1_tool`, `run_python_stage`); stage 1 runs in parallel |
| `tool_generate` | one streamed answer from the gathered material |

Routing rules live in `app/graph/builder.py` (the `after_*` functions). Document-first behaviour is unchanged: a general
knowledge question still searches your documents first; `direct` is only chit-chat (with the `[[NEED_WEB]]` escape).

## Studio (development only)

```bash
cd backend
pip install -r requirements-dev.txt          # adds the Studio dev server; never installed in the image
cp studio/.env.example studio/.env           # fill in the same keys as your backend .env (or a TEST project)
cd studio && langgraph dev                   # run it FROM studio/: its relative paths are resolved from the current directory
```

It prints a Studio URL (`https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024`). The graph runs on your machine;
the Studio page is the hosted UI and needs a (free) LangSmith login. If Safari/Brave block the localhost connection, use
`langgraph dev --tunnel`. In the input form fill `query` and `user_id` (a test user's Supabase id; there is no login in Studio).

What to look at:
- **Graph view**: all nodes and the conditional edges (the routing decisions).
- **Run / steps**: which nodes executed for this query, in order, including the verifier retry loop.
- **State**: after each step; `route`, `plan`, `tools`, `subs`, `chunks`, `tool_results`, `verification`, `meta`.
- **`errors`** lists failed tools and verifier failures; **`timings`** lists `{node, ms}` per step: the slowest entry is your bottleneck.
- Tool failures do not crash the run (a tool returns an error that the answer explains); they show up in `errors`.

Optional full latency timelines: LangSmith tracing (`studio/.env`, `LANGSMITH_TRACING=true`). **Traces contain retrieved
document text and prompts and are stored by a third party.** Keep it off for private data, and never enable it in production.

## Production (Docker Compose / Render)

- The graph runs **in-process** inside the existing FastAPI container. No extra service, port or process.
- Only the `langgraph` library is added to `requirements.txt` (17 small pure-Python packages). The Studio CLI is in `requirements-dev.txt`.
- `studio/` and `scripts/` are in `.dockerignore`. `Dockerfile` and `docker-compose.yml` are unchanged.
- No checkpointer: conversation history already lives in Supabase and is passed in, so no second copy of user content is kept.
- Do **not** expose a LangGraph server publicly: `user_id` is a graph input and must only come from `main.current_user()` (verified JWT).
- Tracing is off unless `LANGSMITH_TRACING=true` is set. Do not set it on Render.

## Testing

- `python -m pytest` : everything is **mocked** (fake LLMs / Pinecone / Supabase / web / sandbox, fakeredis).
  `tests/test_graph.py` includes a differential test that runs the ORIGINAL pipeline (`tests/legacy_pipeline.py`) and the graph
  side by side on 27 scenarios and compares every event, every LLM prompt, tool calls and Redis contents.
- `python scripts/real_smoke_test.py --user-id <id> --doc-question "..."` : **real** services, real quota. Prints the actual node path,
  per-node ms and time to first token for chit-chat, documents, general knowledge, metadata, SQL, Python, web, multi-turn and cache.
  Add `--http http://localhost:8000 --token <jwt>` to include the live `/chat` endpoint.
- 8 tests in `tests/test_tools.py` were already failing before this change (stale expectations); they fail identically now.

## Behaviour differences vs the old pipeline

1. The verifier's retry reuses the rewritten queries instead of rewriting the question a second time (one fewer LLM call when Redis does not already cache it).
2. Orchestration adds a small constant cost (graph scheduling), measured in the mocked benchmark at roughly +5 ms to first token and +10 ms to the full answer.
3. Internal `_meta` events no longer exist; the same cache hints live in graph state.

## Rolling back

`tests/legacy_pipeline.py` is the original `pipeline.py`. Copy it over `app/pipeline.py` and the app runs the old code path;
the small additions to `retriever.py` and `orchestrator.py` are backward compatible. (`app/graph/` can then stay unused.)