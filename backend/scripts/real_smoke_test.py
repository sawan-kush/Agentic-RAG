"""REAL integration smoke test for the LangGraph pipeline. This is the test that talks to your real services.

Everything in tests/ is MOCKED (fake LLMs, fake Pinecone, fake Supabase). This script is not: it uses whatever your
backend/.env points at (Gemini/Groq, Pinecone, Supabase, Redis, SearXNG, the sandbox) and spends real API quota.
Use a TEST user whose documents you don't mind sending to the LLM providers.

Run from the backend folder (so .env is found):

  python scripts/real_smoke_test.py --user-id <supabase-user-uuid> --doc-question "a question your uploaded docs answer"
  python scripts/real_smoke_test.py --user-id ... --only chitchat,docs,multiturn       # a subset
  python scripts/real_smoke_test.py --user-id ... --http http://localhost:8000 --token <supabase access token>

Without --http it runs the graph in-process and reports, per query, the REAL node path, per-node milliseconds, time to
first token and total time. With --http it also checks the same questions through the live FastAPI /chat endpoint.
Scenarios for tools that are switched off in your .env are reported as SKIPPED, never as passed.
Exit code 0 = every non-skipped scenario passed.
"""
import argparse, asyncio, json, os, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# ------------------------------------------------------------------ one query through the graph
async def execute(query: str, user_id: str, history=None, use_cache: bool = False) -> dict:
    """Runs one query through the real graph and returns what happened (node path, timings, events, answer)."""
    from app.graph import get_graph
    t0, nodes, events, first_token, state = time.perf_counter(), [], [], None, {}
    stream = get_graph().astream({"query": query, "user_id": user_id, "history": history or [], "use_cache": use_cache},
                                 stream_mode=["updates", "custom"])
    try:
        async for mode, data in stream:
            if mode == "updates":
                for node, update in data.items():
                    nodes.append(node)
                    state.update({k: v for k, v in (update or {}).items() if k not in ("timings", "errors")})
                    for k in ("timings", "errors"):
                        state.setdefault(k, []).extend((update or {}).get(k) or [])
            else:
                events.append(data)
                if data["type"] == "token" and first_token is None:
                    first_token = time.perf_counter() - t0
    finally:
        await stream.aclose()
    answer = ""
    for e in events:
        if e["type"] == "token":
            answer += e["text"]
        elif e["type"] == "replace":
            answer = e["text"]
    return {"nodes": nodes, "events": events, "answer": answer, "timings": state.get("timings", []), "errors": state.get("errors", []),
            "route": (state.get("route") or {}).get("route"), "first_token_s": first_token, "total_s": time.perf_counter() - t0,
            "agents": [e["agent"] for e in events if e["type"] == "trace"], "types": [e["type"] for e in events]}


# ------------------------------------------------------------------ scenarios: (name, needs, query-builder, check)
def scenarios(args):
    from app.tools import settings as S

    def ok(cond, why):
        return None if cond else why
    sc = [
        ("chitchat", None, "hello, who are you?", lambda r: ok(r["route"] == "direct" and "Retriever" not in r["agents"] and "retrieve_docs" not in r["nodes"],
                                                            f"expected a direct answer without retrieval, got route={r['route']} nodes={r['nodes']}")),
        ("docs", None, args.doc_question, lambda r: ok("retrieve_docs" in r["nodes"] and "verify_answer" in r["nodes"] and "verified" in r["types"],
                                                      f"expected retrieve+verify, got nodes={r['nodes']}")
                                          or ok(r["events"][-1].get("sources"), "a document answer should list its sources")),
        ("general", None, "What is the capital of France?", lambda r: ok("retrieve_docs" in r["nodes"], "documents must be searched first, even for general knowledge")
                                                              or ok("paris" in r["answer"].lower(), f"expected Paris in: {r['answer'][:120]!r}")),
        ("metadata", None, "How many documents have I uploaded?", lambda r: ok("metadata_sql" in r["nodes"], f"expected the metadata route, got {r['nodes']}")),
        ("sql", "SQL_ENABLED", args.sql_question, lambda r: ok("tool_database" in r["nodes"] or "sql_denied" in r["nodes"], f"expected the database tool or a denial, got {r['nodes']}")),
        ("python", "PYTHON_ENABLED", "Calculate 12345 * 6789 using Python.", lambda r: ok("tool_python" in r["nodes"], f"expected the sandbox, got {r['nodes']}")
                                                                              or ok("83810205" in r["answer"].replace(",", ""), f"expected 83810205 in: {r['answer'][:120]!r}")),
        ("web", "WEB_SEARCH_ENABLED", "What is the weather in London today?", lambda r: ok("tool_web" in r["nodes"], f"expected web search, got {r['nodes']}")),
    ]
    return sc, {"SQL_ENABLED": S.SQL_ENABLED, "PYTHON_ENABLED": S.PYTHON_ENABLED, "WEB_SEARCH_ENABLED": S.WEB_SEARCH_ENABLED}


def show(r):
    path = " -> ".join(r["nodes"])
    slow = sorted(r["timings"], key=lambda t: -t["ms"])[:3]
    print(f"    path     : {path}")
    print(f"    timing   : first token {r['first_token_s']:.2f}s" if r["first_token_s"] else "    timing   : (no token)", f"| total {r['total_s']:.2f}s")
    print("    slowest  : " + ", ".join(f"{t['node']} {t['ms']}ms" for t in slow))
    if r["errors"]:
        print(f"    errors   : {r['errors']}")
    print(f"    answer   : {r['answer'][:160].strip()!r}")


async def main(args):
    from app import config  # noqa: F401  (fails fast with a clear KeyError if a required key is missing)
    sc, flags = scenarios(args)
    print(f"Configured: " + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in flags.items()) + f", redis={'on' if os.getenv('REDIS_URL') else 'off'}")
    only = set(args.only.split(",")) if args.only else None
    results = []

    async def record(name, coro_fn, check):
        print(f"\n[{name}]")
        try:
            r = await coro_fn()
            show(r)
            why = check(r)
        except Exception as e:  # a crash is a failure, with the reason
            why = f"{type(e).__name__}: {e}"
        print("    result   : " + ("PASS" if why is None else f"FAIL - {why}"))
        results.append((name, "PASS" if why is None else "FAIL"))
        return why

    for name, needs, query, check in sc:
        if only and name not in only:
            continue
        if needs and not flags[needs]:
            print(f"\n[{name}]\n    result   : SKIPPED ({needs} is off in .env)")
            results.append((name, "SKIPPED"))
            continue
        await record(name, lambda q=query: execute(q, args.user_id), check)

    if not only or "multiturn" in only:
        async def multiturn():
            first = await execute(args.doc_question, args.user_id)
            history = [{"role": "user", "text": args.doc_question}, {"role": "assistant", "text": first["answer"]}]
            return await execute("Can you say that again in one short sentence?", args.user_id, history)
        await record("multiturn", multiturn, lambda r: None if r["answer"].strip() and r["types"][-1] == "done" else "empty or unfinished follow-up")

    if (not only or "cache" in only) and os.getenv("REDIS_URL"):
        async def cached():
            await execute(args.doc_question, args.user_id, use_cache=True)
            return await execute(args.doc_question, args.user_id, use_cache=True)
        await record("cache", cached, lambda r: None if "cache_lookup" in r["nodes"] and "Cache" in r["agents"] and "route_query" not in r["nodes"]
                     else f"second identical question should be a cache hit (agents={r['agents']}). Note: a document answer the verifier "
                          "could not confirm is deliberately never cached")

    if args.http:
        import httpx
        for name, query in (("http-chitchat", "hello"), ("http-docs", args.doc_question)):
            print(f"\n[{name}]")
            t0, first, last, tokens = time.perf_counter(), None, None, 0
            with httpx.stream("POST", f"{args.http}/chat", headers={"Authorization": f"Bearer {args.token}"}, json={"query": query}, timeout=120) as resp:
                for line in resp.iter_lines():
                    if line:
                        last = json.loads(line)
                        if last["type"] == "token":
                            tokens += 1
                            first = first or time.perf_counter() - t0
            good = resp.status_code == 200 and last and last["type"] == "done" and tokens > 0
            print(f"    status {resp.status_code}, {tokens} token events, first token {first or 0:.2f}s, last event {last and last['type']}")
            print("    result   : " + ("PASS" if good else "FAIL"))
            results.append((name, "PASS" if good else "FAIL"))

    print("\n==== SUMMARY (REAL services) ====")
    for name, res in results:
        print(f"  {res:<8} {name}")
    return 0 if all(r != "FAIL" for _, r in results) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user-id", required=True, help="Supabase user id of a TEST user")
    ap.add_argument("--doc-question", default="Summarise my uploaded documents in two sentences.", help="a question your uploaded documents can answer")
    ap.add_argument("--sql-question", default="How many rows are in my business database tables?", help="used only when the SQL tool is enabled")
    ap.add_argument("--only", help="comma-separated: chitchat,docs,general,metadata,sql,python,web,multiturn,cache")
    ap.add_argument("--http", help="also test the running API, e.g. http://localhost:8000")
    ap.add_argument("--token", help="Supabase access token for --http")
    a = ap.parse_args()
    if a.http and not a.token:
        ap.error("--http needs --token")
    sys.exit(asyncio.run(main(a)))