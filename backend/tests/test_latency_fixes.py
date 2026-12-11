"""Tests for the latency fixes. Run:  python -m pytest tests/test_latency_fixes.py -v   (all mocked, no API keys)"""
import asyncio, threading, time, types

from app import cache
from app.agents import retriever as R, verifier as V
from app.agents.retriever import Chunk
from app.config import FallbackLLM

_real_prewarm = R.prewarm_pinecone  # captured before the conftest fixture replaces it with a no-op


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- Pinecone queries really run side by side
def _slow_store(active):
    class SlowStore:  # a blocking, synchronous client: exactly what the real Pinecone client is
        def query(self, q):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            time.sleep(0.2)
            active["now"] -= 1
            node = types.SimpleNamespace(metadata={"doc_id": "d1", "file_name": "a.pdf"}, node_id="n1",
                                         get_content=lambda: "text")
            return types.SimpleNamespace(nodes=[node], similarities=[0.9])
    return SlowStore()


class _FakeEmbed:
    async def aget_query_embedding(self, q):
        await asyncio.sleep(0.05)
        return [0.1, 0.2]


def test_pinecone_calls_use_one_connection_at_a_time_but_never_block_the_event_loop(monkeypatch):
    active = {"now": 0, "max": 0}
    monkeypatch.setattr(R, "vector_store", _slow_store(active))
    monkeypatch.setattr(R, "Settings", types.SimpleNamespace(embed_model=_FakeEmbed()))
    monkeypatch.setattr(R, "_pinecone_slots", threading.Semaphore(1))
    dq = R.DenseQuery(filters=None, top_k=5)

    async def go():
        ticks = []

        async def heartbeat():  # would stall for 0.2 s at a time if a Pinecone call blocked the event loop
            while True:
                ticks.append(time.perf_counter())
                await asyncio.sleep(0.02)

        hb = asyncio.create_task(heartbeat())
        res = await asyncio.gather(*(R.dense_search(dq, f"q{i}", {"d1"}) for i in range(3)))
        hb.cancel()
        return res, max(b - a for a, b in zip(ticks, ticks[1:]))

    res, longest_gap = run(go())
    assert active["max"] == 1                       # one Pinecone call at a time
    assert longest_gap < 0.1                        # ...and the event loop kept running meanwhile
    assert all(r and r[0][1].doc_id == "d1" for r in res)


def test_pinecone_parallelism_can_be_raised(monkeypatch):
    active = {"now": 0, "max": 0}
    monkeypatch.setattr(R, "vector_store", _slow_store(active))
    monkeypatch.setattr(R, "Settings", types.SimpleNamespace(embed_model=_FakeEmbed()))
    monkeypatch.setattr(R, "_pinecone_slots", threading.Semaphore(3))  # what PINECONE_PARALLEL=3 does
    dq = R.DenseQuery(filters=None, top_k=5)

    async def go():
        t = time.perf_counter()
        await asyncio.gather(*(R.dense_search(dq, f"q{i}", {"d1"}) for i in range(3)))
        return time.perf_counter() - t

    assert run(go()) < 0.45 and active["max"] == 3


def test_dense_search_drops_documents_that_are_not_completed(monkeypatch):
    node = types.SimpleNamespace(metadata={"doc_id": "half-uploaded"}, node_id="n", get_content=lambda: "x")
    monkeypatch.setattr(R, "vector_store", types.SimpleNamespace(query=lambda q: types.SimpleNamespace(nodes=[node], similarities=[1])))
    monkeypatch.setattr(R, "Settings", types.SimpleNamespace(embed_model=types.SimpleNamespace(aget_query_embedding=lambda q: asyncio.sleep(0, [0.1]))))
    assert run(R.dense_search(R.DenseQuery(None, 5), "q", {"d1"})) == []


# ---------------------------------------------------------------- completed-document ids: one database read, then local
def test_completed_ids_are_read_once_then_served_locally(monkeypatch):
    calls = []
    monkeypatch.setattr(R, "_completed_document_ids", lambda uid: calls.append(uid) or {"d1"})
    R._local_ids.clear()

    async def go():
        a = await R.completed_document_ids("u1")
        b = await R.completed_document_ids("u1")
        R.invalidate_doc_ids("u1")  # an upload / delete
        c = await R.completed_document_ids("u1")
        return a, b, c

    a, b, c = run(go())
    assert a == b == c == {"d1"} and len(calls) == 2  # first read + the read after the invalidation


# ---------------------------------------------------------------- verifier reads at most 5 chunks
def test_verifier_context_is_limited_and_keeps_the_chunks_the_answer_uses():
    chunks = [Chunk(f"filler text number {i} about nothing", "d", "f.pdf", 0) for i in range(11)]
    chunks[8] = Chunk("Sawan built a face recognition attendance system with OpenCV", "d", "f.pdf", 0)
    picked = V.pick_chunks("He built a face recognition attendance system using OpenCV", chunks)
    assert len(picked) == 5 and chunks[8] in picked
    assert picked == [c for c in chunks if c in picked]  # retrieval order is kept
    assert V.pick_chunks("anything", chunks[:4]) == chunks[:4]  # small lists are untouched


def test_verify_prompt_has_at_most_5_chunks(monkeypatch):
    seen = {}

    async def fake_ask_json(prompt):
        seen["p"] = prompt
        return {"grounded": True, "unsupported": []}

    monkeypatch.setattr(V, "ask_json", fake_ask_json)
    run(V.verify("answer", [Chunk(f"c{i}", "d", "f", 0) for i in range(11)]))
    assert seen["p"].count("\n[") <= 5 and "[5]" not in seen["p"]


# ---------------------------------------------------------------- Gemini circuit breaker
def test_gemini_is_skipped_after_a_quota_error(monkeypatch):
    llm = FallbackLLM.__new__(FallbackLLM)
    llm._gemini_down_until = 0.0
    gemini_calls = []

    async def gemini_generate(**kw):
        gemini_calls.append(1)
        raise RuntimeError("429 RESOURCE_EXHAUSTED retryDelay: 30s")

    async def groq_create(**kw):
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="from groq"))])

    llm.gemini = types.SimpleNamespace(aio=types.SimpleNamespace(models=types.SimpleNamespace(generate_content=gemini_generate)))
    llm.groq = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=groq_create)))

    async def go():
        return [(await llm.acomplete("p")).text for _ in range(3)]

    assert run(go()) == ["from groq"] * 3
    assert len(gemini_calls) == 1  # only the first call paid for a failed Gemini request


def test_other_gemini_errors_do_not_open_the_breaker():
    llm = FallbackLLM.__new__(FallbackLLM)
    llm._gemini_down_until = 0.0
    llm._gemini_failed(ValueError("empty Gemini response"))
    assert llm._gemini_available()


# ---------------------------------------------------------------- graph level: one retrieval for the whole question, parallel rewrite
def test_retry_reuses_the_first_retrieval_and_rewrite_starts_with_the_router(monkeypatch):
    import test_graph as T
    from app import pipeline as P

    s = T.SCENARIOS["vector_ungrounded_then_retry_grounded"]
    llm, _ = T.setup_world(monkeypatch, s["scen"], s.get("on", ()), s.get("allowed", False))
    retrieve_calls = []

    async def counting_retrieve(query, user_id, top_k=5, history=None, queries=None):
        retrieve_calls.append(top_k)
        return await T.fake_retrieve(query, user_id, top_k, history, queries)

    monkeypatch.setattr(P, "retrieve", counting_retrieve)
    events = run(T.collect(P._run_pipeline, "how long do refunds take for damaged items", "u1", None))
    assert retrieve_calls == [P.RETRY_TOP_K]  # fetched once (wide); the retry only widened the slice
    kinds = [kind for kind, _ in llm.prompts]
    first_two = [p for _, p in llm.prompts[:2]]
    assert any("Classify the user" in p for p in first_two) and any("Rewrite the newest question" in p for p in first_two)
    assert any(e["type"] == "trace" and "reused from the first search" in e["detail"] for e in events)
    assert events[-1]["type"] == "done"


# ---------------------------------------------------------------- Pinecone keep-warm
def test_warm_up_opens_three_connections_and_never_raises(monkeypatch):
    calls = []
    monkeypatch.setattr(R, "_ping_pinecone", lambda: calls.append(1))
    run(R.warm_pinecone())
    assert len(calls) == R.WARM_CONNECTIONS

    def boom():
        raise RuntimeError("pinecone down")
    monkeypatch.setattr(R, "_ping_pinecone", boom)
    run(R.warm_pinecone())  # must not raise


def test_keepalive_only_pings_while_the_app_is_in_use(monkeypatch):
    pings = []

    async def fake_warm():
        pings.append(1)

    monkeypatch.setattr(R, "warm_pinecone", fake_warm)
    monkeypatch.setattr(R, "KEEPALIVE_SECONDS", 0.02)

    async def go(last_search):
        monkeypatch.setattr(R, "_last_search", last_search)
        pings.clear()
        task = asyncio.create_task(R.keep_pinecone_warm())
        await asyncio.sleep(0.15)
        task.cancel()
        return len(pings)

    assert run(go(time.monotonic())) > 2          # in use: keeps pinging
    assert run(go(time.monotonic() - 10_000)) == 1  # idle for a long time: only the start-up warm-up


def test_prewarm_runs_in_the_background_and_only_when_pinecone_was_idle(monkeypatch):
    calls = []

    async def fake_warm():
        calls.append(1)

    monkeypatch.setattr(R, "warm_pinecone", fake_warm)
    monkeypatch.setenv("PINECONE_PREWARM", "1")  # it is off by default

    async def go(touched):
        monkeypatch.setattr(R, "_conn_touched", touched)
        calls.clear()
        _real_prewarm()
        await asyncio.sleep(0.05)
        return len(calls)

    assert run(go(time.monotonic() - 60)) == 1   # idle for a minute: warm up
    assert run(go(time.monotonic())) == 0        # used a moment ago: nothing to do