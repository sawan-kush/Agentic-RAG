"""Tests for the latency fixes. Run:  python -m pytest tests/test_latency_fixes.py -v   (all mocked, no API keys)"""
import asyncio, types

from app import cache
from app.agents import retriever as R, verifier as V
from app.agents.retriever import Chunk
from app.config import FallbackLLM


def run(coro):
    return asyncio.run(coro)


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