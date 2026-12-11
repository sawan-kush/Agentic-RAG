"""The graph nodes. Each node is a thin step around an EXISTING function; no business logic is duplicated here.

Streaming: a node sends the same NDJSON events the pipeline always produced (trace / token / replace / verified /
artifacts / done) through LangGraph's custom stream writer. runner.py forwards them, unchanged, to main.py.
So the browser sees tokens while a node is still running, not after it finishes.

Building blocks are reached as `P.<name>` (the pipeline module) at call time, never copied with `from ... import`:
that keeps one implementation and keeps the existing tests' monkeypatching (pipeline.llm / pipeline.retrieve /
pipeline.supabase) working against the graph too.
"""
import asyncio, functools, time
from dataclasses import asdict

from langgraph.config import get_stream_writer

from app import cache, pipeline as P
from app.agents import retriever as R
from app.agents.retriever import Chunk
from app.agents.router import format_history
from app.tools import settings as tool_settings, routing as tool_routing, orchestrator as O
from app.tools.common import ToolResult
from app.graph.state import CognixState

DENIED_TEXT = ("Access denied. You don't have permission to access the business SQL database. "
               "Please contact the account owner to request access.")


def timed(fn):
    """Records how long the node took in state['timings'] (visible per step in Studio, no LangSmith needed)."""
    label = fn.__name__

    @functools.wraps(fn)
    async def wrapper(state: CognixState):
        t = time.perf_counter()
        out = await fn(state) or {}
        return {**out, "timings": [{"node": label, "ms": round((time.perf_counter() - t) * 1000)}]}
    return wrapper


def _chunks(state: CognixState) -> list[Chunk]:
    return [Chunk(**c) for c in state.get("chunks", [])]


def _results(state: CognixState) -> list[ToolResult]:
    return [ToolResult(**d) for d in state.get("tool_results", [])]


# ================================================================== input + cache
@timed
async def prepare_input(state: CognixState):
    history = state.get("history") or []
    return {"history": history, "hist_text": format_history(history), "top_k": 5, "attempt": 0,
            "use_cache": state.get("use_cache", True)}


@timed
async def cache_lookup(state: CognixState):
    """Redis answer cache. A hit goes straight to `finalize`. When Redis is off or down, nothing is looked up or stored."""
    if not state.get("use_cache", True):
        return {"cache_key": None, "cache_hit": False}
    w, t = get_stream_writer(), time.perf_counter()
    key = await P.answer_cache_key(state["query"], state["user_id"], state["history"])
    hit = await cache.aget_json(key) if key else None
    if isinstance(hit, dict) and "text" in hit and "sources" in hit:  # anything else counts as a miss
        w(P.trace("Cache", "answer served from Redis", t))
        w({"type": "token", "text": hit["text"]})
        out = {"cache_key": key, "cache_hit": True, "answer": hit["text"], "sources": hit["sources"]}
        if hit.get("verified"):
            w({"type": "verified", **hit["verified"]})
            out["verified"] = hit["verified"]
        return out
    return {"cache_key": key, "cache_hit": False}


# ================================================================== routing
@timed
async def route_query(state: CognixState):
    w, t = get_stream_writer(), time.perf_counter()
    q, history = state["query"], state["history"]
    # Latency: "vector" is by far the most common route, and it needs the rewritten search queries next. So the rewrite
    # LLM call starts NOW, at the same time as the router call, instead of after it (saves one LLM round trip, ~1 s).
    # If the router picks another route the rewrite is simply dropped. Greetings never need one.
    rewrite = None if P.is_chitchat(q) else asyncio.create_task(R.make_queries(q, history))
    if rewrite is not None:
        R.prewarm_pinecone()  # open the Pinecone connections in the background while the LLM calls run
    try:
        r = await P.decide_route(q, history)
        on = tool_settings.enabled_routes()
        w(P.trace("Router", f"{r['route']}: {r.get('reason', '')} [optional tools on: {', '.join(on) if on else 'none'}]", t))
        tools = tool_routing.plan(r) if tool_settings.any_enabled() else None
        out = {"route": r, "plan": r, "tools": tools}
        if rewrite is not None and not tools and r.get("route") not in ("direct", "sql"):
            out["subs"] = await rewrite  # the document route: its search queries are already (nearly) ready
            rewrite = None
        return out
    finally:
        if rewrite is not None:  # not the document route (or the router failed): the speculative call is not needed
            rewrite.cancel()


@timed
async def sql_denied(state: CognixState):
    """Business Text-to-SQL authorization failed. Reached BEFORE any SQL tool runs, so no schema lookup or query happens.
    user_id comes from main.current_user() (verified Supabase JWT); never trust a UID supplied in the chat request."""
    w = get_stream_writer()
    w(P.trace("SQL access", "denied: this account is not authorized to use business SQL", time.perf_counter()))
    w({"type": "token", "text": DENIED_TEXT})
    return {"answer": DENIED_TEXT, "sources": [], "meta": {"ttl": 0, "nocache": True},
            "errors": ["sql_denied: account not authorized"]}


# ================================================================== direct (chit-chat) + metadata SQL
@timed
async def direct_answer(state: CognixState):
    w, q, hist_text = get_stream_writer(), state["query"], state["hist_text"]
    prompt = f"Conversation so far:\n{hist_text}\n\nReply to the latest user message: {q}" if hist_text else q
    parts: list[str] = []
    if tool_settings.WEB_SEARCH_ENABLED:
        # The model answers from its own knowledge FIRST. Only if it says it can't ("[[NEED_WEB]]") do we search the web.
        need_web = False
        async for ev in O.stream_direct(O.DIRECT_NOTE + prompt, parts, lambda p: P.llm.astream(p)):
            if ev["type"] == "_need_web":
                need_web = True
                continue
            w(ev)
        if need_web:
            w(P.trace("Router", "the model needs live data: searching the web", time.perf_counter()))
            return {"need_web": True, "tools": ["web"], "plan": {"search_query": None}}
    else:
        async for ev in P.stream_llm(prompt, parts):
            w(ev)
    return {"answer": "".join(parts), "sources": []}


@timed
async def metadata_sql(state: CognixState):
    """The model never writes SQL here: a fixed query scoped to this user lists the document metadata."""
    w, t, user_id = get_stream_writer(), time.perf_counter(), state["user_id"]
    rows = await asyncio.to_thread(lambda: P.supabase.table("documents")
        .select("file_name,created_at,chunk_count,size_bytes").eq("user_id", user_id).execute().data)
    w(P.trace("Metadata query", f"{len(rows)} rows", t))
    parts: list[str] = []
    async for ev in P.stream_llm(f"Answer using this document list only:\n{rows}\n\nQ: {state['query']}", parts):
        w(ev)
    return {"answer": "".join(parts), "sources": [], "used_sql": True}


# ================================================================== document route: rewrite -> retrieve -> generate -> verify (-> widen -> retrieve ...)
@timed
async def rewrite_query(state: CognixState):
    """Longer questions / follow-ups become standalone search queries (one LLM call; none for short first questions).
    route_query normally prepares them already (in parallel with the router); this only runs the call if it did not."""
    if state.get("subs"):
        return {"subs": state["subs"]}  # unchanged; returned so the latency report shows the real number of queries
    return {"subs": await R.make_queries(state["query"], state["history"])}


@timed
async def retrieve_docs(state: CognixState):
    w, t, top_k = get_stream_writer(), time.perf_counter(), state["top_k"]
    pool = state.get("pool")
    if pool is None:
        # First search: ask for the WIDE list (RETRY_TOP_K) once. The first answer uses the best `top_k` of it; if the
        # verifier asks for a wider search, the extra chunks are already here: no second embedding / Pinecone / keyword round.
        fetched, subs = await P.retrieve(state["query"], state["user_id"], max(top_k, P.RETRY_TOP_K), state["history"],
                                         queries=state.get("subs"))
        pool = [asdict(c) for c in fetched]
        note = ""
    else:
        subs, note = state.get("subs") or [], ", reused from the first search"
    chunks = [Chunk(**c) for c in pool][:top_k]
    w(P.trace("Retriever", f"{len(chunks)} chunks (hybrid), top-k {top_k}, {len(subs)} sub-queries{note}", t))
    return {"chunks": [asdict(c) for c in chunks], "pool": pool, "subs": subs, "attempt_t0": t}


@timed
async def generate_answer(state: CognixState):
    w, t0, attempt = get_stream_writer(), state["attempt_t0"], state["attempt"]
    chunks = _chunks(state)
    prompt = P.answer_prompt(state["query"], chunks, state["hist_text"], allow_web=False if attempt else None)  # retry: documents only
    out: dict = {"general": False, "skip_verify": False}

    if attempt == 0:
        # First try: the user watches the draft appear word by word.
        parts: list[str] = []
        flag = {"general": False, "need_web": False}
        async for ev in P.stream_docs_first(prompt, parts, flag):
            w(ev)
        text = "".join(parts)
        out.update(answer=text, candidate=text)
        if flag["need_web"]:  # neither the documents nor the model's own knowledge can answer it
            if tool_routing._DOC_WORDS.search(state["query"]):  # about the user's own files: never answer those from the public web
                msg = "I couldn't find that in your uploaded documents."
                w({"type": "token", "text": msg})
                return {**out, "answer": msg, "candidate": msg, "skip_verify": True, "sources": []}
            w(P.trace("Answer", "documents and the model's own knowledge had no answer: searching the web", t0))
            return {**out, "answer": "", "candidate": "", "need_web": True, "tools": ["web"], "plan": {"search_query": None}}
        if flag["general"]:  # the documents don't cover it: general knowledge. Nothing to verify or retry.
            w(P.trace("Answer", "documents had nothing relevant: answered with general knowledge", t0))
            return {**out, "general": True, "sources": []}
    else:
        # Retry: generate quietly. The user already has a draft on screen; it is only swapped (with a `replace`
        # event) once the new answer has been checked.
        text = (await P.llm.acomplete(prompt)).text
        out["candidate"] = text
        if text.lstrip().startswith(P.GENERAL):
            general_text = P.GENERAL_NOTE + text.lstrip()[len(P.GENERAL):].lstrip()
            w({"type": "replace", "text": general_text})
            return {**out, "answer": general_text, "candidate": general_text, "general": True, "sources": []}

    # A short "could not find it" reply makes no factual claims: verifying it and retrying only wastes time.
    if len(text) < 200 and P.NOT_FOUND.search(text):
        w(P.trace("Verifier", "skipped: no factual claims to check", time.perf_counter()))
        return {**out, "skip_verify": True, "sources": P.doc_sources(chunks)}
    return out


@timed
async def verify_answer(state: CognixState):
    w, t, chunks, attempt = get_stream_writer(), time.perf_counter(), _chunks(state), state["attempt"]
    candidate = state["candidate"]
    v = await P.safe_verify(candidate, chunks)
    if v["failed"]:
        detail = "check failed, answer not verified"
    else:
        detail = "grounded" if v["grounded"] else f"ungrounded: {len(v['unsupported'])} claims"
    w(P.trace("Verifier", detail, t))
    errors = ["verifier: check failed, answer not verified"] if v["failed"] else []

    if not v["grounded"] and not v["failed"] and attempt < P.MAX_RETRIES:
        return {"verification": v, "retry": True, "errors": errors}

    if attempt > 0:  # the draft is being corrected: overwrite it with the re-checked answer
        w({"type": "replace", "text": candidate})
    verdict = {"grounded": v["grounded"], "unsupported": len(v["unsupported"])}
    w({"type": "verified", **verdict})
    return {"verification": v, "retry": False, "answer": candidate, "verified": verdict,
            "sources": P.doc_sources(chunks), "errors": errors}


@timed
async def widen_search(state: CognixState):
    """The answer was not grounded: widen the search and try once more (a visible loop in Studio)."""
    return {"top_k": P.RETRY_TOP_K, "attempt": state["attempt"] + 1, "retry": False}


# ================================================================== tool route: parallel stage-1 tools -> join -> python -> one answer
def _stage1_node(name: str):
    async def tool_node(state: CognixState):
        res = await O.run_stage1_tool(name, state["query"], state["user_id"], state["history"],
                                      state.get("plan") or {}, P.retrieve)
        out: dict = {"tool_results": [asdict(res)]}
        if res.error:
            out["errors"] = [f"{name}: {res.error}"]
        return out
    tool_node.__name__ = f"tool_{name}"  # before @timed reads it: this is the label shown in `timings`
    return timed(tool_node)


tool_vector, tool_database, tool_web, tool_scrape = (_stage1_node(n) for n in tool_routing.STAGE_ONE)


@timed
async def join_tools(state: CognixState):
    """Waits for all parallel stage-1 tools (does nothing itself)."""
    return {}


@timed
async def tool_python(state: CognixState):
    res = await O.run_python_stage(_results(state), state["query"], state["user_id"], state["history"])
    out: dict = {"tool_results": [asdict(res)]}
    if res.error:
        out["errors"] = [f"python: {res.error}"]
    return out


@timed
async def tool_generate(state: CognixState):
    w = get_stream_writer()
    results = O.sort_results(_results(state))
    for r in results:
        for tr in r.traces:
            w({"type": "trace", **tr})
    artifacts = [a for r in results for a in r.artifacts]
    if artifacts:
        w({"type": "artifacts", "items": artifacts})  # the chart appears now, while the explanation is still being written
    parts: list[str] = []
    async for ev in P.stream_llm(O.final_prompt(state["query"], state["hist_text"], results), parts):
        w(ev)
    return {"answer": "".join(parts), "meta": O.results_meta(results), "sources": O.results_sources(results)}


# ================================================================== the end: store in the cache, then `done`
@timed
async def finalize(state: CognixState):
    w, text, verified, meta = get_stream_writer(), state.get("answer", ""), state.get("verified"), state.get("meta") or {}
    sources, key = state.get("sources", []), state.get("cache_key")
    # Store before `done` goes out. Never store an empty answer, or an answer the verifier could not confirm (a retry
    # might do better). direct/sql answers have no verifier (verified is None). A tool that failed, or whose data must
    # always be fresh (ttl 0), is never cached either.
    if (key and not state.get("cache_hit") and text.strip() and not meta.get("nocache")
            and (verified is None or verified["grounded"])):
        await cache.aset_json(key, {"text": text, "sources": sources, "verified": verified},
                              P.cache_ttl(state.get("used_sql", False), meta))
    w({"type": "done", "sources": sources})
    return {"sources": sources}