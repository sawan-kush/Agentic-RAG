"""Tests for the LangGraph orchestration layer (app/graph/). Run from the backend folder:  python -m pytest tests/test_graph.py -v

ALL OF THESE ARE MOCKED TESTS: Gemini, Groq, Supabase, the web, the SQL database and the sandbox are fakes, and
Redis is fakeredis. They prove the WIRING (routing, retries, parallelism, streaming, caching, state) and that the graph
behaves exactly like the original pipeline for the same inputs. They do NOT prove anything about the real services:
for that run scripts/real_smoke_test.py with your own keys.

The main safety net is the DIFFERENTIAL test: tests/legacy_pipeline.py is the original, pre-LangGraph pipeline.py. Each
scenario runs through BOTH and compares every event sent to the browser, every prompt sent to the LLM, and what ends up in Redis.
(legacy_pipeline.py can be deleted once you no longer need that oracle.)
"""
import re
import asyncio, json, time, types
import pytest

from app import cache
from app.config import Reply
from app.agents.retriever import Chunk, make_queries
from app.tools import settings as S, sql_tool, web_tool, python_tool
from app.tools import common
from app.tools.common import ToolResult, step
from conftest import run

import legacy_pipeline as L
import app.pipeline as P
import app.agents.router as router_mod


# ================================================================== fakes
class ScriptedLLM:
    """Stands in for Gemini/Groq. Records every prompt, in order, so two implementations can be compared."""
    def __init__(self, router=None, streams=None, verdicts=None, quiet=None, router_error=False, verifier_error=False):
        self.router = router or {"route": "vector", "reason": "test"}
        self.streams = list(streams or [["Refunds ", "take 30 days."]])
        self.verdicts, self.quiet = list(verdicts or []), list(quiet or [])
        self.router_error, self.verifier_error = router_error, verifier_error
        self.prompts, self.json_calls, self.stream_calls = [], 0, 0

    async def acomplete(self, prompt):
        self.json_calls += 1
        self.prompts.append(("complete", prompt))
        if "Classify the user" in prompt:
            if self.router_error:
                raise RuntimeError("router down")
            return Reply(json.dumps(self.router))
        if "Check every factual claim" in prompt:
            if self.verifier_error:
                raise RuntimeError("verifier down")
            ok = self.verdicts.pop(0) if self.verdicts else True
            return Reply(json.dumps({"grounded": ok, "unsupported": [] if ok else ["claim"]}))
        if "Rewrite the newest question" in prompt:
            return Reply(json.dumps(["standalone query"]))
        return Reply(self.quiet.pop(0) if self.quiet else "Refunds take 30 days.")  # the quiet retry answer

    async def astream(self, prompt):
        self.stream_calls += 1
        self.prompts.append(("stream", prompt))
        pieces = self.streams.pop(0) if len(self.streams) > 1 else self.streams[0]
        for p in pieces:
            await asyncio.sleep(0)
            yield ("reset", "") if p == "<reset>" else ("token", p)


async def fake_retrieve(query, user_id, top_k=5, history=None, queries=None):
    """Behaves like the real retrieve() as far as the LLM is concerned: it rewrites unless queries are passed in."""
    subs = queries or await make_queries(query, history)
    return [Chunk("Refunds take 30 days.", "d1", "policy.pdf", 0.9)], subs


def fake_supabase(rows):
    chain = types.SimpleNamespace(select=lambda *a: chain, eq=lambda *a: chain, execute=lambda: types.SimpleNamespace(data=rows))
    return types.SimpleNamespace(table=lambda name: chain)


def norm(events):
    """Event list with the timing numbers removed (they differ from run to run)."""
    return [{**e, "ms": 0, "detail": re.sub(r"top-k \d+", "top-k N", e["detail"]).replace(", reused from the first search", "")}
            if e["type"] == "trace" else e for e in events]


async def collect(run_fn, query, user, history):
    return [ev async for ev in run_fn(query, user, history)]


def text_of(events):
    parts = []
    for e in events:
        if e["type"] == "token":
            parts.append(e["text"])
        elif e["type"] == "replace":
            parts = [e["text"]]
    return "".join(parts)


def tool_fakes(calls=None, web_error=False, delay=0.0):
    """Fake tool bodies (the same ToolResult shapes the real tools return)."""
    calls = calls if calls is not None else []

    async def web(query, sq):
        calls.append("web"); await asyncio.sleep(delay)
        if web_error:
            raise RuntimeError("searx down")
        return ToolResult("web", context="[1] Example page: it is sunny", sources=[{"kind": "web", "url": "https://e.com", "title": "E"}],
                          traces=[step("Web search", "1 result", time.perf_counter())], ttl=300)

    async def db(query, user_id, history):
        calls.append("database"); await asyncio.sleep(delay)
        return ToolResult("database", context="3 rows: a, b, c", data=[{"n": 1}, {"n": 2}, {"n": 3}], sources=[{"kind": "sql", "title": "q"}],
                          traces=[step("SQL", "3 rows", time.perf_counter())], ttl=60)

    async def py(query, user_id, history, rows, extra):
        calls.append(("python", rows, extra)); await asyncio.sleep(delay)
        art = {"kind": "artifact", "name": "chart.png", "url": "/f/chart.png"}
        return ToolResult("python", context=f"ran on rows={rows}", artifacts=[art], sources=[art],
                          traces=[step("Python", "ok", time.perf_counter())])

    async def scrape(urls, user_id, index, crawl):
        calls.append("scrape"); await asyncio.sleep(delay)
        return ToolResult("scrape", context="[1] page text", sources=[{"kind": "web", "url": urls[0], "title": "P"}],
                          traces=[step("Web page", "read", time.perf_counter())])
    return types.SimpleNamespace(web=web, db=db, py=py, scrape=scrape, calls=calls)


def setup_world(monkeypatch, scen, tools_on=(), allowed=False, **fakes):
    """Patches everything the pipeline touches, for BOTH the original module and the graph's building blocks."""
    llm = ScriptedLLM(**scen)
    for mod in (P, L):
        monkeypatch.setattr(mod, "llm", llm)
        monkeypatch.setattr(mod, "retrieve", fake_retrieve)
        monkeypatch.setattr(mod, "supabase", fake_supabase([{"file_name": "policy.pdf", "created_at": "2026-01-01", "chunk_count": 2, "size_bytes": 10}]))
    monkeypatch.setattr(router_mod, "llm", llm)
    for flag in ("SQL_ENABLED", "PYTHON_ENABLED", "WEB_SEARCH_ENABLED", "WEB_SCRAPE_ENABLED"):
        monkeypatch.setattr(S, flag, flag in tools_on)
    monkeypatch.setattr(S, "SQL_ALLOWED_TABLES", ["documents", "conversations", "orders"])
    monkeypatch.setattr(S, "SQL_TOOL_ALLOWED_USER_IDS", {"u1"} if allowed else set())
    tf = fakes.get("tf") or tool_fakes()
    monkeypatch.setattr(web_tool, "gather_web", tf.web)
    monkeypatch.setattr(web_tool, "gather_scrape", tf.scrape)
    monkeypatch.setattr(sql_tool, "gather_database", tf.db)
    monkeypatch.setattr(python_tool, "gather_python", tf.py)
    common._hits.clear()
    return llm, tf


# ================================================================== differential: the graph vs the original pipeline
SCENARIOS = {
    "chitchat_direct": dict(q="hi there", scen=dict(router={"route": "direct"}, streams=[["Hello ", "there!"]])),
    "direct_failover_reset": dict(q="thanks", scen=dict(router={"route": "direct"}, streams=[["Hel", "<reset>", "Hello ", "again"]])),
    "general_question_goes_docs_first_then_general": dict(
        q="what is the capital of france", scen=dict(router={"route": "direct"}, streams=[["[[GENERAL]] Paris ", "is the capital."]])),
    "vector_grounded_short_query": dict(q="refund policy?", scen=dict()),
    "vector_grounded_long_query_is_rewritten": dict(q="how long do refunds take for damaged items", scen=dict()),
    "vector_followup_with_history": dict(q="and for that one?", history=[{"role": "user", "text": "refunds?"}, {"role": "assistant", "text": "30 days"}], scen=dict()),
    "vector_ungrounded_then_retry_grounded": dict(q="refund policy?", scen=dict(verdicts=[False, True], quiet=["Refunds take 30 days (re-checked)."])),
    "vector_ungrounded_twice": dict(q="refund policy?", scen=dict(verdicts=[False, False], quiet=["Refunds take 31 days."])),
    "vector_retry_turns_general": dict(q="refund policy?", scen=dict(verdicts=[False], quiet=["[[GENERAL]] From my own knowledge: refunds vary."])),
    "vector_retry_says_not_found": dict(q="refund policy?", scen=dict(verdicts=[False], quiet=["I could not find that."])),
    "vector_not_found_skips_verifier": dict(q="refund policy?", scen=dict(streams=[["I could not find that in your documents."]])),
    "vector_verifier_fails": dict(q="refund policy?", scen=dict(verifier_error=True)),
    "vector_failover_reset": dict(q="refund policy?", scen=dict(streams=[["Ref", "<reset>", "Refunds ", "take 30 days."]])),
    "metadata_sql_route": dict(q="how many files did I upload", scen=dict(router={"route": "sql"}, streams=[["You have 1 file."]])),
    "router_returns_garbage": dict(q="refund policy?", scen=dict(router={"route": "banana"})),
    "router_unavailable": dict(q="refund policy?", scen=dict(router_error=True)),
    # ---- optional tools
    "web_only": dict(q="what is the weather in paris today", on=("WEB_SEARCH_ENABLED",),
                     scen=dict(router={"route": "web", "reason": "live data"}, streams=[["It is sunny [1]."]])),
    "web_tool_crashes": dict(q="what is the weather in paris today", on=("WEB_SEARCH_ENABLED",), fakes=dict(web_error=True),
                             scen=dict(router={"route": "web"}, streams=[["I could not search."]])),
    "direct_with_web_on_answers_itself": dict(q="hello", on=("WEB_SEARCH_ENABLED",), scen=dict(router={"route": "direct"}, streams=[["Hi ", "there!"]])),
    "direct_needs_web_marker": dict(q="hello, what is the news", on=("WEB_SEARCH_ENABLED",),
                                    scen=dict(router={"route": "direct"}, streams=[["[[NEED_WEB]]"], ["Latest: sunny."]])),
    "sql_denied_for_unlisted_user": dict(q="how many orders today", on=("SQL_ENABLED",), allowed=False, scen=dict(router={"route": "database"})),
    "sql_allowed_user": dict(q="how many orders today", on=("SQL_ENABLED",), allowed=True, scen=dict(router={"route": "database"}, streams=[["3 orders."]])),
    "database_plus_python_plus_vector": dict(q="chart the orders against our refund policy", on=("SQL_ENABLED", "PYTHON_ENABLED"), allowed=True,
                                             scen=dict(router={"route": "database", "tools": ["vector", "python"]}, streams=[["Here is the chart."]])),
    "python_only": dict(q="integrate x^2 from 0 to 3", on=("PYTHON_ENABLED",), scen=dict(router={"route": "python"}, streams=[["The answer is 9."]])),
    "scrape_without_url": dict(q="read this page for me", on=("WEB_SCRAPE_ENABLED",), scen=dict(router={"route": "scrape"}, streams=[["I need a link."]])),
    "scrape_with_url": dict(q="summarise https://example.com/a", on=("WEB_SCRAPE_ENABLED",), scen=dict(router={"route": "scrape"}, streams=[["Summary."]])),
    "rule_backstop_sends_math_to_python": dict(q="calculate 12 * 7 + 3", on=("PYTHON_ENABLED",), scen=dict(router={"route": "vector"}, streams=[["87."]])),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_graph_matches_the_original_pipeline(name, monkeypatch):
    s = SCENARIOS[name]

    async def once(run_fn):
        llm, tf = setup_world(monkeypatch, s["scen"], s.get("on", ()), s.get("allowed", False), tf=tool_fakes(**s.get("fakes", {})))
        events = await collect(run_fn, s["q"], "u1", s.get("history"))
        return norm(events), llm.prompts, tf.calls

    old = run(once(legacy_no_meta))
    new = run(once(P._run_pipeline))
    assert new[0] == old[0], "events sent to the browser differ"
    assert sorted(new[1]) == sorted(old[1]), "prompts sent to the LLM differ (or a different number of LLM calls)"
    assert new[2] == old[2], "tool calls differ"
    assert old[0][-1]["type"] == "done"


async def legacy_no_meta(query, user, history):
    """The original _run_pipeline also yields internal '_meta' events (consumed by its run_pipeline); the graph keeps
    that information in its state instead, so they are dropped before comparing."""
    async for ev in L._run_pipeline(query, user, history):
        if ev["type"] != "_meta":
            yield ev


def test_original_internal_meta_event_is_the_only_difference_in_the_tool_route(monkeypatch):
    """Documents why legacy_no_meta exists: the legacy _run_pipeline yields a '_meta' event the graph keeps in its state."""
    s = SCENARIOS["web_only"]
    setup_world(monkeypatch, s["scen"], s["on"])
    old = run(collect(L._run_pipeline, s["q"], "u1", None))
    assert any(e["type"] == "_meta" for e in old)


# ================================================================== differential: Redis answer cache (public entry points)
def cache_snapshot():
    c = cache._sync()
    return {k: (json.loads(c.get(k)), c.ttl(k)) for k in c.keys("*:ans:*")}


CACHE_SCENARIOS = ["vector_grounded_short_query", "vector_ungrounded_twice", "vector_ungrounded_then_retry_grounded", "direct_with_web_on_answers_itself",
                   "metadata_sql_route", "web_only", "web_tool_crashes", "sql_denied_for_unlisted_user", "database_plus_python_plus_vector",
                   "vector_not_found_skips_verifier", "general_question_goes_docs_first_then_general"]


@pytest.mark.parametrize("name", CACHE_SCENARIOS)
def test_cache_behaviour_matches_the_original(name, monkeypatch, redis_on):
    s = SCENARIOS[name]

    async def twice(run_fn):
        for k in cache._sync().keys("*"):  # wipe answers AND the router/verifier caches so neither run feeds the other,
            if b":docver:" not in k:        # but keep the library-version key: it is part of the answer key
                cache._sync().delete(k)
        llm, tf = setup_world(monkeypatch, s["scen"], s.get("on", ()), s.get("allowed", False), tf=tool_fakes(**s.get("fakes", {})))
        first = norm(await collect(run_fn, s["q"], "u1", s.get("history")))
        snap = cache_snapshot()
        llm.json_calls = llm.stream_calls = 0
        second = norm(await collect(run_fn, s["q"], "u1", s.get("history")))
        return first, snap, second, (llm.json_calls, llm.stream_calls)

    old = run(twice(L.run_pipeline))
    new = run(twice(P.run_pipeline))
    assert new[0] == old[0], "first (cache miss) events differ"
    assert set(new[1]) == set(old[1]), "different Redis keys were written"
    for k in new[1]:
        assert new[1][k][0] == old[1][k][0], "stored value differs"
        assert abs(new[1][k][1] - old[1][k][1]) <= 1, "stored TTL differs"
    assert new[2] == old[2], "second (cache hit or re-run) events differ"
    assert new[3] == old[3], "LLM call counts on the second run differ"


def test_a_cache_hit_skips_the_llm_entirely(monkeypatch, redis_on):
    llm, _ = setup_world(monkeypatch, {}, ())

    async def go():
        a = await collect(P.run_pipeline, "refund policy?", "u1", None)
        llm.json_calls = llm.stream_calls = 0
        b = await collect(P.run_pipeline, "refund policy?", "u1", None)
        return a, b
    a, b = run(go())
    assert llm.json_calls == 0 and llm.stream_calls == 0
    assert b[0]["agent"] == "Cache" and text_of(b) == text_of(a) and b[-1]["type"] == "done"


def test_the_graph_works_with_redis_down(monkeypatch, redis_down):
    llm, _ = setup_world(monkeypatch, {}, ())
    events = run(collect(P.run_pipeline, "refund policy?", "u1", None))
    assert text_of(events) == "Refunds take 30 days." and events[-1]["type"] == "done"


# ================================================================== graph-specific behaviour
def test_the_graph_has_the_documented_nodes_and_edges():
    from app.graph import get_graph
    g = get_graph().get_graph()
    nodes = set(g.nodes) - {"__start__", "__end__"}
    assert nodes == {"prepare_input", "cache_lookup", "route_query", "sql_denied", "direct_answer", "metadata_sql", "rewrite_query",
                     "retrieve_docs", "generate_answer", "verify_answer", "widen_search", "tool_vector", "tool_database", "tool_web",
                     "tool_scrape", "join_tools", "tool_python", "tool_generate", "finalize"}
    edges = {(e.source, e.target) for e in g.edges}
    for expected in [("__start__", "prepare_input"), ("cache_lookup", "route_query"), ("cache_lookup", "finalize"),
                     ("route_query", "rewrite_query"), ("route_query", "metadata_sql"), ("route_query", "direct_answer"),
                     ("route_query", "sql_denied"), ("route_query", "tool_database"), ("route_query", "tool_python"),
                     ("verify_answer", "widen_search"), ("widen_search", "retrieve_docs"), ("direct_answer", "tool_web"),
                     ("tool_vector", "join_tools"), ("join_tools", "tool_python"), ("join_tools", "tool_generate"),
                     ("tool_python", "tool_generate"), ("finalize", "__end__")]:
        assert expected in edges, f"missing edge {expected}"


def test_tokens_stream_while_a_node_is_still_running(monkeypatch):
    """The browser must see the first token long before the answer node finishes (no buffering until the node ends)."""
    class Slow(ScriptedLLM):
        async def astream(self, prompt):
            for i in range(8):
                await asyncio.sleep(0.05)
                yield ("token", f"w{i} ")
    llm = Slow()
    setup_world(monkeypatch, {}, ())
    for mod in (P, router_mod):
        monkeypatch.setattr(mod, "llm", llm)

    async def go():
        t0, stamps = time.perf_counter(), []
        async for ev in P.run_pipeline("refund policy?", "u1", None):
            stamps.append((ev["type"], time.perf_counter() - t0))
        return stamps
    stamps = run(go())
    first_token = next(t for k, t in stamps if k == "token")
    done = next(t for k, t in stamps if k == "done")
    assert done - first_token > 0.25, f"tokens were buffered: first token at {first_token:.2f}s, done at {done:.2f}s"


def test_independent_tools_really_run_in_parallel_and_python_waits(monkeypatch):
    tf = tool_fakes(delay=0.2)
    setup_world(monkeypatch, dict(router={"route": "database", "tools": ["vector", "web", "python"]}, streams=[["done."]]),
                ("SQL_ENABLED", "PYTHON_ENABLED", "WEB_SEARCH_ENABLED"), allowed=True, tf=tf)

    t0 = time.perf_counter()
    events = run(collect(P.run_pipeline, "chart orders and the weather and our policy", "u1", None))
    took = time.perf_counter() - t0
    # stage 1 = vector + database + web at once (~0.2s), stage 2 = python (~0.2s): sequential would be >= 0.8s
    assert took < 0.65, f"tools did not overlap: {took:.2f}s"
    python_call = next(c for c in tf.calls if isinstance(c, tuple))
    assert python_call[1] == [{"n": 1}, {"n": 2}, {"n": 3}], "python must receive the database rows"
    assert "Example page" in python_call[2], "python must receive the other tools' facts"
    assert any(e["type"] == "artifacts" for e in events) and events[-1]["type"] == "done"


def test_state_exposes_route_timings_and_failed_nodes_for_studio(monkeypatch):
    from app.graph import get_graph
    setup_world(monkeypatch, dict(router={"route": "web"}, streams=[["I could not search."]]), ("WEB_SEARCH_ENABLED",), tf=tool_fakes(web_error=True))
    out = run(get_graph().ainvoke({"query": "weather in paris today", "user_id": "u1", "history": [], "use_cache": False}))
    assert out["route"]["route"] == "web"
    assert any("web:" in e for e in out["errors"]), out["errors"]
    visited = [t["node"] for t in out["timings"]]
    assert visited[:3] == ["prepare_input", "cache_lookup", "route_query"] and "tool_web" in visited and visited[-1] == "finalize"
    assert all(isinstance(t["ms"], int) for t in out["timings"])
    assert "I could not search" in out["answer"]


def test_state_is_plain_json_so_studio_can_show_it(monkeypatch):
    from app.graph import get_graph
    setup_world(monkeypatch, dict(router={"route": "database", "tools": ["vector"]}, streams=[["ok"]]), ("SQL_ENABLED",), allowed=True)

    async def go():
        seen = []
        async for chunk in get_graph().astream({"query": "orders now", "user_id": "u1", "history": [], "use_cache": False}, stream_mode="values"):
            seen.append(chunk)
        return seen
    for snapshot in run(go()):
        json.dumps(snapshot)  # raises if any non-JSON object (dataclass, etc.) leaked into the state


def test_closing_the_stream_cancels_the_run(monkeypatch):
    """The user closes the tab: the generator is closed, the model stream is closed, and no more LLM work is started."""
    state = {"closed": False, "yielded": 0}

    class Endless(ScriptedLLM):
        async def astream(self, prompt):
            try:
                while True:
                    await asyncio.sleep(0.01)
                    state["yielded"] += 1
                    yield ("token", "x ")
            finally:
                state["closed"] = True
    setup_world(monkeypatch, {}, ())
    for mod in (P, router_mod):
        monkeypatch.setattr(mod, "llm", Endless())

    async def go():
        gen = P.run_pipeline("refund policy?", "u1", None)
        n = 0
        async for ev in gen:
            if ev["type"] == "token":
                n += 1
                if n == 3:
                    break
        await gen.aclose()
        await asyncio.sleep(0.1)
        return state["yielded"]
    yielded_at_close = run(go())
    assert state["closed"], "the model stream was left running after the client went away"
    assert state["yielded"] <= yielded_at_close + 1


def test_a_failing_node_surfaces_the_error_like_before(monkeypatch):
    setup_world(monkeypatch, {}, ())

    async def boom(*a, **k):
        raise RuntimeError("vector search exploded")
    for mod in (P, L):
        monkeypatch.setattr(mod, "retrieve", boom)
    for run_fn in (L.run_pipeline, P.run_pipeline):
        with pytest.raises(RuntimeError, match="vector search exploded"):
            run(collect(run_fn, "refund policy?", "u1", None))


def test_the_rewrite_runs_once_even_when_the_verifier_forces_a_retry(monkeypatch):
    """Improvement over the original: the retry reuses the sub-queries instead of rewriting the question a second time
    (with Redis off, or on a cold cache, that second rewrite was a second LLM call)."""
    q = "how long do refunds take for damaged items"
    scen = dict(verdicts=[False, True], quiet=["Refunds take 30 days (re-checked)."])
    count = lambda llm: len([p for kind, p in llm.prompts if "Rewrite the newest question" in p])
    llm_new, _ = setup_world(monkeypatch, scen, ())
    run(collect(P._run_pipeline, q, "u1", None))
    llm_old, _ = setup_world(monkeypatch, dict(scen, verdicts=[False, True], quiet=list(scen["quiet"])), ())
    run(collect(L._run_pipeline, q, "u1", None))
    assert (count(llm_old), count(llm_new)) == (2, 1)


def test_sql_denied_runs_no_tool_at_all(monkeypatch):
    tf = tool_fakes()
    setup_world(monkeypatch, dict(router={"route": "database", "tools": ["vector", "python"]}), ("SQL_ENABLED", "PYTHON_ENABLED"), allowed=False, tf=tf)
    events = run(collect(P.run_pipeline, "orders today", "u1", None))
    assert tf.calls == [] and text_of(events) == S.SQL_DENIED_MESSAGE
    assert events[-1] == {"type": "done", "sources": []}


# ================================================================== Studio / deployment configuration
BACKEND = __import__("pathlib").Path(__file__).resolve().parents[1]


def test_studio_config_points_at_a_real_graph_and_holds_no_secrets():
    cfg = json.loads((BACKEND / "studio" / "langgraph.json").read_text())
    path, attr = cfg["graphs"]["cognix"].split(":")
    assert (BACKEND / "studio" / path).is_file() and attr == "graph"
    assert (BACKEND / "studio" / cfg["dependencies"][0]).resolve() == BACKEND
    text = (BACKEND / "studio" / ".env.example").read_text()
    assert "LANGSMITH_TRACING=false" in text
    for line in text.splitlines():
        if line and not line.startswith("#"):
            assert "=" in line and not line.split("=", 1)[1].strip().startswith(("sk-", "lsv2_", "AIza")), "a real-looking secret in the example"


def test_studio_entry_builds_the_same_graph_as_production():
    import importlib.util
    spec = importlib.util.spec_from_file_location("graph_entry", BACKEND / "studio" / "graph_entry.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from app.graph import get_graph
    assert set(mod.graph.get_graph().nodes) == set(get_graph().get_graph().nodes)


def test_studio_files_never_ship_in_the_docker_image():
    ignore = (BACKEND / ".dockerignore").read_text().splitlines()
    assert "studio/" in ignore and ".env" in ignore


def test_production_requirements_only_get_the_library_not_the_dev_server():
    prod = (BACKEND / "requirements.txt").read_text().splitlines()
    dev = (BACKEND / "requirements-dev.txt").read_text().splitlines()
    assert any(l.startswith("langgraph>=") for l in prod)
    assert not any("langgraph-cli" in l for l in prod) and any("langgraph-cli" in l for l in dev)


# ================================================================== HTTP end to end (FastAPI /chat -> run_pipeline -> graph), mocked services
@pytest.fixture
def http(monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main
    from conftest import make_jwt

    class Auth:
        def get_user(self, token):
            return types.SimpleNamespace(user=types.SimpleNamespace(id="user-1"))
    saved, history = [], []

    async def save(user_id, conv_id, query, answer, sources, trace, verified):
        saved.append(dict(user_id=user_id, conv_id=conv_id, query=query, answer=answer, sources=sources, trace=trace, verified=verified))
        return "11111111-1111-4111-8111-111111111111"

    async def load_history(user_id, conv_id):
        return list(history)
    monkeypatch.setattr(main, "supabase", types.SimpleNamespace(auth=Auth()))
    monkeypatch.setattr(main.convs, "save_exchange", save)
    monkeypatch.setattr(main.convs, "load_history", load_history)
    with TestClient(main.app) as client:
        def chat(query, conversation_id=None):
            body = {"query": query, **({"conversation_id": conversation_id} if conversation_id else {})}
            r = client.post("/chat", json=body, headers={"Authorization": f"Bearer {make_jwt()}"})
            assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
            return [json.loads(line) for line in r.text.splitlines()]
        yield types.SimpleNamespace(chat=chat, saved=saved, history=history)


def test_http_chat_streams_ndjson_through_the_graph_and_saves_the_exchange(http, monkeypatch):
    llm, _ = setup_world(monkeypatch, dict(streams=[["Refunds ", "take 30 days."]]), ())
    events = http.chat("What is the refund policy?")
    assert [e["type"] for e in events][0] == "trace" and events[0]["agent"] == "Router"
    assert events[-1]["type"] == "done" and events[-1]["conversation_id"] == "11111111-1111-4111-8111-111111111111"
    assert events[-1]["sources"] == [{"docId": "d1", "fileName": "policy.pdf"}]
    assert {"type": "verified", "grounded": True, "unsupported": 0} in events
    saved = http.saved[0]
    assert saved["answer"] == text_of(events) == "Refunds take 30 days." and saved["verified"] is True
    assert [t["agent"] for t in saved["trace"]] == ["Router", "Retriever", "Verifier"]
    assert saved["user_id"] == "user-1"  # always the verified JWT user


def test_http_multi_turn_follow_up_uses_the_saved_history(http, monkeypatch):
    llm, _ = setup_world(monkeypatch, dict(streams=[["Refunds take 30 days."], ["Yes, for damaged items too."]]), ())
    first = http.chat("What is the refund policy?")
    http.history[:] = [{"role": "user", "text": "What is the refund policy?"}, {"role": "assistant", "text": text_of(first)}]
    llm.prompts.clear()
    second = http.chat("and for damaged items?", conversation_id="11111111-1111-4111-8111-111111111111")
    assert text_of(second) == "Yes, for damaged items too."
    router_prompt = next(p for k, p in llm.prompts if "Classify the user" in p)
    rewrite_prompt = next(p for k, p in llm.prompts if "Rewrite the newest question" in p)
    answer_prompt_ = next(p for k, p in llm.prompts if k == "stream")
    assert "What is the refund policy?" in router_prompt and "What is the refund policy?" in rewrite_prompt
    assert "Conversation so far" in answer_prompt_ and "Refunds take 30 days." in answer_prompt_
    assert len(http.saved) == 2 and http.saved[1]["conv_id"] == "11111111-1111-4111-8111-111111111111"


def test_http_chat_reports_a_graph_failure_exactly_like_before_and_saves_nothing(http, monkeypatch):
    setup_world(monkeypatch, {}, ())

    async def boom(*a, **k):
        raise RuntimeError("vector search exploded")
    monkeypatch.setattr(P, "retrieve", boom)
    events = http.chat("What is the refund policy?")
    assert events[-2] == {"type": "replace", "text": "Something went wrong while answering. Please try again."}
    assert events[-1]["type"] == "done" and events[-1]["sources"] == [] and http.saved == []


# ================================================================== the real-integration smoke script: its OWN logic, run against fakes
class SmartLLM(ScriptedLLM):
    """Routes and answers by keyword, so one fake can serve every smoke-test scenario."""
    async def acomplete(self, prompt):
        if "Classify the user" in prompt:
            self.json_calls += 1
            q = prompt.split("Query: ", 1)[-1].split("\n", 1)[0].lower()  # the query line only: later lines list the tools
            route = ("direct" if "hello" in q else "sql" if "how many documents" in q else "database" if "business database" in q
                     else "python" if "python" in q else "web" if "weather" in q else "vector")
            return Reply(json.dumps({"route": route, "reason": "smart fake"}))
        return await super().acomplete(prompt)

    async def astream(self, prompt):
        self.stream_calls += 1
        text = ("Paris is the capital." if "capital of France" in prompt else "The result is 83,810,205." if "12345 * 6789" in prompt
                else "Hi, I am an assistant." if "who are you" in prompt else "Refunds take 30 days.")
        for piece in text.split(" "):
            await asyncio.sleep(0)
            yield ("token", piece + " ")


def load_smoke_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("real_smoke_test", BACKEND / "scripts" / "real_smoke_test.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def smoke_args(**kw):
    return types.SimpleNamespace(**{**dict(user_id="u1", doc_question="What is the refund policy?", sql_question="Query my business database please",
                                           only=None, http=None, token=None), **kw})


def test_smoke_script_reports_pass_and_skips_off_tools_when_run_against_fakes(monkeypatch, capsys):
    smoke = load_smoke_script()
    llm, _ = setup_world(monkeypatch, {}, ())
    for mod in (P, router_mod):
        monkeypatch.setattr(mod, "llm", SmartLLM())
    assert run(smoke.main(smoke_args())) == 0
    out = capsys.readouterr().out
    for name in ("chitchat", "docs", "general", "metadata", "multiturn"):
        assert f"[{name}]" in out
    import re
    assert set(re.findall(r"SKIPPED\s+(\w+)\n", out)) == {"sql", "python", "web"} and "FAIL" not in out  # sql / python / web are off


def test_smoke_script_with_every_tool_on_runs_the_tool_scenarios(monkeypatch, capsys):
    smoke = load_smoke_script()
    setup_world(monkeypatch, {}, ("SQL_ENABLED", "PYTHON_ENABLED", "WEB_SEARCH_ENABLED"), allowed=True)
    for mod in (P, router_mod):
        monkeypatch.setattr(mod, "llm", SmartLLM())
    assert run(smoke.main(smoke_args())) == 0
    out = capsys.readouterr().out
    assert "SKIPPED" not in out and "FAIL" not in out and out.count("PASS") >= 8 and "tool_python" in out and "tool_web" in out


def test_smoke_script_fails_loudly_when_a_scenario_goes_the_wrong_way(monkeypatch, capsys):
    """A smoke test that cannot fail is worthless: make the router send 'docs' to the metadata route and expect FAIL + exit code 1."""
    smoke = load_smoke_script()
    setup_world(monkeypatch, {}, ())

    class Broken(SmartLLM):
        async def acomplete(self, prompt):
            if "Classify the user" in prompt:
                self.json_calls += 1
                return Reply(json.dumps({"route": "sql", "reason": "broken"}))
            return await ScriptedLLM.acomplete(self, prompt)
    for mod in (P, router_mod):
        monkeypatch.setattr(mod, "llm", Broken())
    assert run(smoke.main(smoke_args(only="docs"))) == 1
    assert "FAIL" in capsys.readouterr().out