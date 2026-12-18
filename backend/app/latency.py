"""Latency monitor: prints a timestamped line for every pipeline step and a breakdown table for every question.

HOW IT WORKS (so nothing in your RAG code had to change)
  install() wraps the existing functions from the OUTSIDE (graph nodes, retriever helpers, the query-embedding method, the
  Gemini/Groq wrapper, conversation saving). Each wrapper only starts a stopwatch, calls the original function with the same
  arguments, returns exactly what it returned (or re-raises exactly what it raised) and writes one log line. If a hook can't
  be attached (e.g. a function was renamed) that hook is skipped with a one-line warning; the app keeps working.

SWITCHES (all optional, set in backend/.env or the shell)
  LATENCY_LOG=0        turn the whole monitor off (the wrappers are never installed, zero overhead)
  LATENCY_VERBOSE=0    print only the summary table per question, not every step as it finishes
  LATENCY_COLOR=0      no ANSI colours  (default: colours when the terminal supports them; also honours NO_COLOR)
  LATENCY_JSONL=path   also append one JSON summary per question to this file (for averaging many questions later)

THE SIX STAGES YOU ASKED FOR, and where they are measured in THIS codebase
  query processing     graph nodes prepare_input, route_query (router LLM call), rewrite_query (rewrite LLM call), widen_search
  embedding generation CachedEmbedding query embedding (Redis lookup, or the Gemini embedding API on a miss)
  vector search        the pgvector query (Postgres RPC), i.e. the dense search minus the embedding time inside it
  reranking            RRF fusion of the dense + keyword result lists. NOTE: this project has no cross-encoder reranker;
                       Reciprocal Rank Fusion (retriever.rrf) is its only re-ordering step, so that is what is timed here
  LLM generation       the answer-writing node (time-to-first-token and total), plus direct / tool answer writers
  response formatting  the finalize node (cache write + `done` event) and saving the conversation after the answer
Extra stages shown because they cost time too: cache lookup, keyword search (Supabase), document-id filter lookup,
verification (the verifier LLM call), tools.
"""
import contextvars, functools, json, os, sys, time, uuid
from dataclasses import dataclass, field
from datetime import datetime

ENABLED = os.getenv("LATENCY_LOG", "1").strip().lower() not in ("0", "false", "off", "no")
VERBOSE = os.getenv("LATENCY_VERBOSE", "1").strip().lower() not in ("0", "false", "off", "no")
JSONL = os.getenv("LATENCY_JSONL", "").strip()
_color_pref = os.getenv("LATENCY_COLOR", "auto").strip().lower()
COLOR = (_color_pref not in ("0", "false", "off", "no")
         and not os.getenv("NO_COLOR")
         and (_color_pref in ("1", "true", "on", "yes") or (hasattr(sys.stdout, "isatty") and sys.stdout.isatty())))

now = time.perf_counter


# ============================================================================ data
@dataclass
class Span:
    stage: str          # key of STAGES (or "step" / "llm")
    name: str
    t0: float
    t1: float
    note: str = ""
    kind: str = "detail"  # "step" = a graph node | "detail" = a finer measurement | "llm" = one LLM call
    owns: bool = True     # counted in the stage table? (False for containers like retrieve_docs, whose detail spans own the time)
    step: str = ""        # the graph node this span ran inside (used to label LLM calls)
    extra: dict = field(default_factory=dict)

    @property
    def ms(self) -> float:
        return (self.t1 - self.t0) * 1000


@dataclass
class RequestTrace:
    id: str
    query: str
    t0: float
    spans: list = field(default_factory=list)
    ttft: float | None = None        # seconds until the first answer token left the pipeline
    t_end: float | None = None
    finished: bool = False
    status: str = "ok"
    cache_hit: bool = False


_trace: contextvars.ContextVar = contextvars.ContextVar("latency_trace", default=None)
_step: contextvars.ContextVar = contextvars.ContextVar("latency_step", default="")
_embed_acc: contextvars.ContextVar = contextvars.ContextVar("latency_embed_acc", default=None)
_embed_call: contextvars.ContextVar = contextvars.ContextVar("latency_embed_call", default=None)
_llm_state: contextvars.ContextVar = contextvars.ContextVar("latency_llm_state", default=None)


def _reset(var, token):
    try:
        var.reset(token)
    except Exception:  # a token can only be reset in the context that created it; not worth failing a request over
        pass


# ============================================================================ output helpers
def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if COLOR else text


def _dur(ms: float) -> str:
    """Fixed-width duration with colour: green < 300 ms, yellow < 1 s, red >= 1 s."""
    s = f"{ms / 1000:7.2f} s " if ms >= 1000 else f"{ms:7.1f} ms"
    return _c("31;1", s) if ms >= 1000 else _c("33", s) if ms >= 300 else _c("32", s)


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def emit(text: str) -> None:
    try:
        print(text, flush=True)
    except UnicodeEncodeError:  # a legacy Windows code page: degrade instead of crashing the request
        print(text.encode("ascii", "replace").decode("ascii"), flush=True)
    except Exception:
        pass


def _short(s: str, n: int = 60) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 3] + "..."


# ============================================================================ recording
def record(tr: RequestTrace | None, stage: str, name: str, t0: float, t1: float, note: str = "", kind: str = "detail",
           owns: bool = True, extra: dict | None = None, log: bool = True) -> None:
    if tr is None:
        return
    try:
        sp = Span(stage, name, t0, t1, note, kind, owns, _step.get(), extra or {})
        tr.spans.append(sp)
        if log and VERBOSE:
            where = f"  in {sp.step}" if kind == "llm" and sp.step else ""
            emit(f"{_ts()} [{tr.id}] t+{t0 - tr.t0:7.3f}s {_dur(sp.ms)} {name:<28}{note}{where}")
    except Exception:
        pass


class span:
    """Time any block yourself:   with latency.span("vector_search", "my_step", note="..."): ...
    Does nothing (and costs nothing) when there is no active request or the monitor is off."""

    def __init__(self, stage: str, name: str, note: str = ""):
        self.stage, self.name, self.note = stage, name, note

    def __enter__(self):
        self.t0, self.tr = now(), _trace.get()
        return self

    def __exit__(self, exc_type, exc, tb):
        record(self.tr, self.stage, self.name, self.t0, now(), self.note + (f" [{exc_type.__name__}]" if exc_type else ""))
        return False


# ============================================================================ request lifecycle (called from graph/runner.py)
def begin_request(query: str) -> RequestTrace | None:
    if not ENABLED:
        return None
    tr = RequestTrace(uuid.uuid4().hex[:4], query, now())
    _trace.set(tr)
    if VERBOSE:
        emit(f"{_ts()} [{tr.id}] {_c('1', 'REQUEST START')}  \"{_short(query, 80)}\"")
    return tr


def on_event(tr: RequestTrace | None, ev: dict) -> None:
    """Called for every event the pipeline yields. Used for time-to-first-token."""
    if tr is None:
        return
    try:
        if ev.get("type") == "token" and tr.ttft is None and ev.get("text"):
            tr.ttft = now() - tr.t0
            if VERBOSE:
                emit(f"{_ts()} [{tr.id}] t+{tr.ttft:7.3f}s {_c('36;1', 'FIRST TOKEN reached the user')}")
    except Exception:
        pass


def end_request(tr: RequestTrace | None, status: str = "ok") -> None:
    if tr is None or tr.finished:
        return
    tr.t_end, tr.finished, tr.status = now(), True, status
    try:
        emit(render(tr))
        if JSONL:
            with open(JSONL, "a", encoding="utf-8") as f:
                f.write(json.dumps(summary(tr), ensure_ascii=False) + "\n")
    except Exception as e:
        emit(f"[latency] could not print the report: {type(e).__name__}: {e}")


# ============================================================================ analysis
STAGES = [  # key, label shown in the table
    ("query_processing", "1. Query processing"),
    ("embedding_generation", "2. Embedding generation"),
    ("vector_search", "3. Vector search (pgvector)"),
    ("keyword_search", "   Keyword search (Supabase)"),
    ("reranking", "4. Reranking (RRF fusion)"),
    ("llm_generation", "5. LLM generation"),
    ("verification", "   Verification (verifier LLM)"),
    ("response_formatting", "6. Response formatting"),
    ("cache", "   Cache lookup (Redis)"),
    ("doc_filter", "   Document-id filter lookup"),
    ("tools", "   Tools (web / SQL / python)"),
]
LABEL = dict(STAGES)

HINTS = {
    "llm_generation": "The answering LLM dominates. Look at time-to-first-token and whether Gemini failed over to Groq "
                      "(see LLM CALLS). Shorter context (lower top_k) or a faster model helps most here.",
    "query_processing": "Routing / query-rewrite LLM calls dominate. They are cached in Redis for repeat prompts; a "
                        "slow first call usually means a slow or rate-limited LLM provider.",
    "embedding_generation": "Embedding the question is slow: the Gemini embedding API (not Redis) is being hit each time.",
    "vector_search": "The pgvector query itself is slow (network distance between the backend and the Supabase region, a very large library, or a large top_k).",
    "keyword_search": "The Supabase keyword search (search_chunks RPC) is slow: check its index and your Supabase region.",
    "verification": "The verifier LLM call is expensive. An ungrounded first answer also triggers a second, wider "
                    "retrieve + generate + verify round (see PIPELINE STEPS).",
    "response_formatting": "Writing the answer to the Redis cache / saving the conversation is slow.",
    "cache": "The Redis lookup is slow: check REDIS_URL and the network path to Redis.",
    "doc_filter": "Loading the completed-document ids is slow: it is Redis-cached; a miss reads Supabase.",
    "reranking": "RRF fusion is pure Python and normally takes microseconds.",
    "tools": "A tool (web search, SQL, python sandbox) dominates.",
}


def _union_ms(spans: list) -> float:
    """Clock time covered by overlapping spans, each moment counted once (parallel work is not double counted)."""
    iv = sorted((s.t0, s.t1) for s in spans)
    total, cur0, cur1 = 0.0, None, None
    for a, b in iv:
        if cur1 is None or a > cur1:
            if cur1 is not None:
                total += cur1 - cur0
            cur0, cur1 = a, b
        else:
            cur1 = max(cur1, b)
    if cur1 is not None:
        total += cur1 - cur0
    return total * 1000


def stage_table(tr: RequestTrace) -> list[dict]:
    rows = []
    for key, label in STAGES:
        sp = [s for s in tr.spans if s.stage == key and s.owns and s.kind != "llm"]
        if not sp:
            continue
        rows.append({"stage": key, "label": label, "wall_ms": _union_ms(sp), "work_ms": sum(s.ms for s in sp), "calls": len(sp)})
    return rows


def summary(tr: RequestTrace) -> dict:
    total = ((tr.t_end or now()) - tr.t0) * 1000
    steps = [s for s in tr.spans if s.kind == "step"]
    return {
        "time": datetime.now().isoformat(timespec="milliseconds"), "req": tr.id, "query": tr.query, "status": tr.status,
        "cache_hit": tr.cache_hit, "total_ms": round(total, 1),
        "ttft_ms": round(tr.ttft * 1000, 1) if tr.ttft is not None else None,
        "stages": {r["stage"]: {"wall_ms": round(r["wall_ms"], 1), "work_ms": round(r["work_ms"], 1), "calls": r["calls"]}
                   for r in stage_table(tr)},
        "steps": [{"step": s.name, "start_ms": round((s.t0 - tr.t0) * 1000, 1), "ms": round(s.ms, 1)} for s in steps],
        "llm_calls": [{"name": s.name, "step": s.step, "ms": round(s.ms, 1), **s.extra} for s in tr.spans if s.kind == "llm"],
    }


def render(tr: RequestTrace) -> str:
    total = ((tr.t_end or now()) - tr.t0) * 1000
    pct = lambda ms: f"{100 * ms / total:5.1f}%" if total else "  n/a "
    bar = lambda ms: "#" * max(0, min(24, round(24 * ms / total))) if total else ""
    L = ["", _c("1", "=" * 100),
         _c("1", f" LATENCY REPORT  req={tr.id}  {_ts()}  status={tr.status}"),
         f' question : "{_short(tr.query, 90)}"',
         f" TOTAL     : {_dur(total).strip()}      first token to the user: "
         + (_dur(tr.ttft * 1000).strip() if tr.ttft is not None else "n/a")
         + ("      (answer came from the Redis answer cache)" if tr.cache_hit else ""),
         "-" * 100,
         " PIPELINE STEPS, in the order they ran (clock time; these add up to the total)",
         f"   {'step':<30}{'starts at':>10}  {'time':>10}  {'share':>6}  note"]
    steps = sorted((s for s in tr.spans if s.kind == "step"), key=lambda s: s.t0)
    for s in steps:
        L.append(f"   {s.name:<30}{'+%.3fs' % (s.t0 - tr.t0):>10}  {_dur(s.ms)}  {pct(s.ms)}  {bar(s.ms):<24} {s.note}")
    gap = total - _union_ms(steps)
    if steps:
        L.append(f"   {'(graph overhead / other)':<30}{'':>10}  {_dur(max(gap, 0))}  {pct(max(gap, 0))}")

    L += ["-" * 100, " STAGES  (wall = clock time with parallel work counted once | work = sum of every call | calls = how many)",
          f"   {'stage':<32}{'wall':>10}  {'work':>10}  {'calls':>5}  {'% of total':>10}"]
    rows = stage_table(tr)
    for r in rows:
        L.append(f"   {r['label']:<32}{_dur(r['wall_ms'])}  {_dur(r['work_ms'])}  {r['calls']:>5}  {pct(r['wall_ms']):>10}  {bar(r['wall_ms'])}")

    llm = sorted((s for s in tr.spans if s.kind == "llm"), key=lambda s: s.t0)
    if llm:
        L += ["-" * 100, " LLM CALLS"]
        for s in llm:
            L.append(f"   {s.name:<14}{_dur(s.ms)}  in {s.step or '?':<22}{s.note}")

    if rows:
        top = max((r for r in rows if r["stage"] != "cache" or not tr.cache_hit), key=lambda r: r["wall_ms"])
        L += ["-" * 100, _c("1;31", f" BOTTLENECK: {top['label'].strip()} = {_dur(top['wall_ms']).strip()} "
                                    f"({pct(top['wall_ms']).strip()} of the request)"),
              f"   {HINTS.get(top['stage'], '')}"]
    L += [_c("1", "=" * 100), ""]
    return "\n".join(L)


# ============================================================================ hooks: graph nodes
# node name -> (stage, owns). owns=False: a container; its finer spans (embedding, pgvector ...) own the time instead.
NODE_STAGE = {
    "prepare_input": ("query_processing", True), "route_query": ("query_processing", True),
    "rewrite_query": ("query_processing", True), "widen_search": ("query_processing", True),
    "cache_lookup": ("cache", True),
    "retrieve_docs": ("retrieval", False),
    "generate_answer": ("llm_generation", True), "direct_answer": ("llm_generation", True),
    "metadata_sql": ("llm_generation", True), "tool_generate": ("llm_generation", True),
    "verify_answer": ("verification", True),
    "finalize": ("response_formatting", True),
    "tool_vector": ("tools", True), "tool_database": ("tools", True), "tool_web": ("tools", True),
    "tool_scrape": ("tools", True), "tool_python": ("tools", True), "join_tools": ("tools", True),
    "sql_denied": ("response_formatting", True),
}


def _node_note(name: str, out) -> str:
    try:
        if not isinstance(out, dict):
            return ""
        if name == "cache_lookup":
            return "HIT: served from Redis" if out.get("cache_hit") else "miss"
        if name == "route_query":
            return f"route={(out.get('route') or {}).get('route')}"
        if name == "rewrite_query":
            return f"{len(out.get('subs') or [])} search queries"
        if name == "retrieve_docs":
            return f"{len(out.get('chunks') or [])} chunks"
        if name == "generate_answer":
            if out.get("need_web"):
                return "no answer in documents: going to web"
            return "general knowledge (nothing relevant in documents)" if out.get("general") else f"{len(out.get('answer') or '')} chars"
        if name == "verify_answer":
            v = out.get("verification") or {}
            return "RETRY: ungrounded, widening search" if out.get("retry") else ("check failed" if v.get("failed") else
                   ("grounded" if v.get("grounded") else "ungrounded"))
    except Exception:
        pass
    return ""


def _wrap_node(fn, name: str, stage: str, owns: bool):
    @functools.wraps(fn)
    async def wrapper(*a, **k):
        tr = _trace.get()
        if tr is None:
            return await fn(*a, **k)
        state = a[0] if a and isinstance(a[0], dict) else {}
        label = f"{name}#{state['attempt'] + 1}" if state.get("attempt") and name in ("retrieve_docs", "generate_answer", "verify_answer") else name
        tok, t0, out, err = _step.set(label), now(), None, ""
        try:
            out = await fn(*a, **k)
            return out
        except BaseException as e:
            err = f" [{type(e).__name__}]"
            raise
        finally:
            _reset(_step, tok)
            note = _node_note(name, out) + err
            if name == "cache_lookup" and isinstance(out, dict) and out.get("cache_hit"):
                tr.cache_hit = True
            sp = Span(stage, label, t0, now(), note, "step", owns, label)
            tr.spans.append(sp)
            if VERBOSE:
                emit(f"{_ts()} [{tr.id}] t+{t0 - tr.t0:7.3f}s {_dur(sp.ms)} {_c('1', 'STEP')} {label:<22}{note}")
    wrapper._latency = True
    return wrapper


def _patch_nodes():
    from app.graph import nodes as N
    for name, (stage, owns) in NODE_STAGE.items():
        fn = getattr(N, name, None)
        if fn is not None and not getattr(fn, "_latency", False):
            setattr(N, name, _wrap_node(fn, name, stage, owns))


# ============================================================================ hooks: retriever (doc filter, dense, keyword, RRF)
def _patch_retriever():
    from app.agents import retriever as R

    orig_ids, orig_dense, orig_kw, orig_rrf = R.completed_document_ids, R.dense_search, R.keyword_search, R.rrf

    async def completed_document_ids(user_id):
        t0, tr = now(), _trace.get()
        try:
            return await orig_ids(user_id)
        finally:
            record(tr, "doc_filter", "completed_doc_ids", t0, now(), "which documents are searchable")

    async def dense_search(retriever, q, completed_doc_ids):
        tr = _trace.get()
        if tr is None:
            return await orig_dense(retriever, q, completed_doc_ids)
        acc = {"ms": 0.0}
        tok, t0, out = _embed_acc.set(acc), now(), None
        try:
            out = await orig_dense(retriever, q, completed_doc_ids)
            return out
        finally:
            _reset(_embed_acc, tok)
            t1 = now()
            # embedding happens first inside the call, the pgvector query after it
            record(tr, "vector_search", "pgvector_query", min(t0 + acc["ms"] / 1000, t1), t1,
                   f'{len(out) if out is not None else "?"} hits  q="{_short(q, 40)}"')

    async def keyword_search(q, user_id, limit, completed_doc_ids):
        tr, t0, out = _trace.get(), now(), None
        try:
            out = await orig_kw(q, user_id, limit, completed_doc_ids)
            return out
        finally:
            record(tr, "keyword_search", "keyword_search", t0, now(), f'{len(out) if out is not None else "?"} hits  q="{_short(q, 40)}"')

    def rrf(ranked_lists):
        tr, t0, out = _trace.get(), now(), None
        try:
            out = orig_rrf(ranked_lists)
            return out
        finally:
            record(tr, "reranking", "rrf_fusion", t0, now(), f"{len(ranked_lists)} lists -> {len(out) if out is not None else '?'} chunks")

    R.completed_document_ids, R.dense_search, R.keyword_search, R.rrf = completed_document_ids, dense_search, keyword_search, rrf


# ============================================================================ hooks: query embedding
def _patch_embedding():
    from app.cached_embedding import CachedEmbedding as CE

    orig_async, orig_sync, orig_api = CE._aget_query_embedding, CE._get_query_embedding, CE._call_async_with_retry

    async def _aget_query_embedding(self, query):
        tr = _trace.get()
        if tr is None:
            return await orig_async(self, query)
        call = {"api": False}
        tok, t0 = _embed_call.set(call), now()
        try:
            return await orig_async(self, query)
        finally:
            _reset(_embed_call, tok)
            t1 = now()
            acc = _embed_acc.get()
            if acc is not None:
                acc["ms"] += (t1 - t0) * 1000
            record(tr, "embedding_generation", "embed_query", t0, t1,
                   ("Gemini embedding API" if call["api"] else "Redis cache hit") + f'  q="{_short(query, 40)}"')

    def _get_query_embedding(self, query):
        tr, t0 = _trace.get(), now()
        try:
            return orig_sync(self, query)
        finally:
            record(tr, "embedding_generation", "embed_query(sync)", t0, now(), f'q="{_short(query, 40)}"')

    async def _call_async_with_retry(self, compute, batch):
        call = _embed_call.get()
        if call is not None:
            call["api"] = True
        return await orig_api(self, compute, batch)

    CE._aget_query_embedding, CE._get_query_embedding, CE._call_async_with_retry = (
        _aget_query_embedding, _get_query_embedding, _call_async_with_retry)


# ============================================================================ hooks: LLM (Gemini first, Groq fallback)
def _llm_label(st: dict) -> str:
    if st.get("fallback_ms") is None:
        return "gemini"
    return f"groq (Gemini failed after {st['fallback_ms']:.0f} ms)"


def _patch_llm():
    from app.config import FallbackLLM, llm

    orig_complete, orig_stream = FallbackLLM.acomplete, FallbackLLM.astream

    async def acomplete(self, prompt):
        tr = _trace.get()
        if tr is None:
            return await orig_complete(self, prompt)
        st = {"fallback_ms": None, "t0": now()}
        tok = _llm_state.set(st)
        try:
            return await orig_complete(self, prompt)
        finally:
            _reset(_llm_state, tok)
            t1 = now()
            record(tr, "llm", "complete", st["t0"], t1, f"[{_llm_label(st)}]  prompt={len(prompt)} chars", kind="llm",
                   extra={"provider": _llm_label(st)})

    async def astream(self, prompt):
        tr = _trace.get()
        agen = orig_stream(self, prompt)
        if tr is None:
            try:
                async for item in agen:
                    yield item
            finally:
                try:
                    await agen.aclose()
                except Exception:
                    pass
            return
        st = {"fallback_ms": None, "t0": now()}
        tok, first = _llm_state.set(st), None
        try:
            async for item in agen:
                if first is None and item and item[0] == "token":
                    first = now()
                yield item
        finally:
            _reset(_llm_state, tok)
            try:
                await agen.aclose()  # exactly what the caller's own aclose() would have done to the original stream
            except Exception:
                pass
            t1 = now()
            ttft = f"first token after {(first - st['t0']) * 1000:.0f} ms, " if first else "no token, "
            record(tr, "llm", "stream", st["t0"], t1, f"[{_llm_label(st)}]  {ttft}prompt={len(prompt)} chars", kind="llm",
                   extra={"provider": _llm_label(st), "ttft_ms": round((first - st["t0"]) * 1000, 1) if first else None})

    FallbackLLM.acomplete, FallbackLLM.astream = acomplete, astream

    # Detect the Groq fallback: FallbackLLM only calls Groq after Gemini failed.
    comp = llm.groq.chat.completions
    orig_create = comp.create

    async def create(*a, **k):
        st = _llm_state.get()
        if st is not None and st.get("fallback_ms") is None:
            st["fallback_ms"] = (now() - st["t0"]) * 1000
        return await orig_create(*a, **k)

    comp.create = create


# ============================================================================ hooks: saving the conversation (runs after the pipeline)
def _patch_conversations():
    from app import conversations as C

    orig = C.save_exchange

    async def save_exchange(*a, **k):
        tr, t0 = _trace.get(), now()
        try:
            return await orig(*a, **k)
        finally:
            if tr is not None:
                t1 = now()
                tr.spans.append(Span("response_formatting", "save_conversation", t0, t1, "after the answer, before 'done'", "detail", False))
                emit(f"{_ts()} [{tr.id}] t+{t0 - tr.t0:7.3f}s {_dur((t1 - t0) * 1000)} "
                     f"{_c('1', 'AFTER ANSWER')} save_conversation  (the browser waits for this before the final 'done' event)")

    C.save_exchange = save_exchange


# ============================================================================ install
_installed = False


def install() -> None:
    """Attaches every hook once. Safe to call many times. Does nothing when LATENCY_LOG=0."""
    global _installed
    if _installed or not ENABLED:
        return
    _installed = True
    for label, fn in [("graph nodes", _patch_nodes), ("retriever", _patch_retriever), ("query embedding", _patch_embedding),
                      ("LLM calls", _patch_llm), ("conversation saving", _patch_conversations)]:
        try:
            fn()
        except Exception as e:  # a renamed function must never stop the app
            emit(f"[latency] could not hook {label}: {type(e).__name__}: {e} (that part is not timed)")
    emit("[latency] monitoring on. Each line is printed when a step FINISHES: [wall-clock time] [request id] t+<when it started> <duration> <step>."
         " (LATENCY_LOG=0 turns it off, LATENCY_VERBOSE=0 prints only the summary table)")