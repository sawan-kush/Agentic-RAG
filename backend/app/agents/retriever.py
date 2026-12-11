"""Agent 2: Retrieval & Query Engine -- HYBRID search.

Two searches run side by side and their ranked lists are merged:
  1. Dense / semantic search: Pinecone (finds chunks that MEAN the same thing)
  2. Keyword search: Supabase Postgres full-text search (finds chunks with the same WORDS,
     e.g. product codes, names, rare terms that embeddings often miss)
The merge uses Reciprocal Rank Fusion (RRF): a chunk's score is the sum of 1/(60 + rank)
over every list it appears in, so chunks that rank well in BOTH lists float to the top.
"""
import asyncio, json, os, re, threading, time
from dataclasses import dataclass, replace
from llama_index.core import Settings
from llama_index.core.vector_stores import MetadataFilters, MetadataFilter, FilterOperator, VectorStoreQuery
from app import cache
from app.config import vector_store, supabase, pinecone_index, EMBED_DIM
from app.agents.router import ask_json, format_history

RRF_K = 60  # standard RRF constant; larger = flatter weighting between ranks


@dataclass
class Chunk:
    text: str
    doc_id: str
    file_name: str
    score: float


# A ranked list is a list of (chunk_key, Chunk). The key '{doc_id}#{chunk_number}' is the same
# in Pinecone and in the Postgres `chunks` table, which is how RRF knows two hits are the same chunk.
Ranked = list[tuple[str, Chunk]]


# ---- keeping the Pinecone connections warm
# EXPERIMENTAL and OFF by default: in a real run the extra background connections competed with the real queries.
# Measured: a Pinecone query takes ~0.3 s on an open connection but 1.4-1.7 s when it has to open a new one. Questions come
# tens of seconds apart and the idle connections are closed in between, so almost every question paid the connection cost on
# all 3 parallel searches. A tiny query on 3 connections at once (the number of sub-queries) keeps them open.
KEEPALIVE_SECONDS = float(os.getenv("PINECONE_KEEPALIVE_SECONDS", "0"))    # OFF by default (it made things worse in a real test); e.g. 20 to try it
KEEPALIVE_ACTIVE_WINDOW = 600.0   # only while someone used search in the last 10 minutes (each ping costs read units)
WARM_CONNECTIONS = 3
_last_search = 0.0
_conn_touched = 0.0               # last time a Pinecone call finished: the connections were certainly open then
PREWARM_IF_IDLE = 5.0             # per question: re-open connections only if Pinecone was not used in the last few seconds
_prewarm_tasks: set = set()


def _ping_pinecone() -> None:
    pinecone_index.query(vector=[0.01] * EMBED_DIM, top_k=1, filter={"user_id": {"$eq": "__keepalive__"}})


async def warm_pinecone() -> None:
    """Opens WARM_CONNECTIONS connections to Pinecone at once. Never raises: warming is only an optimisation.
    A ping that takes > 0.8 s means the connections had been closed and had to be opened again (an open one takes ~0.3 s)."""
    global _conn_touched
    t = time.perf_counter()
    try:
        await asyncio.gather(*(asyncio.to_thread(_ping_pinecone) for _ in range(WARM_CONNECTIONS)))
    except Exception as e:
        print(f"[retriever] pinecone warm-up skipped: {type(e).__name__}: {e}")
        return
    _conn_touched = time.monotonic()
    took = time.perf_counter() - t
    if took > 0.8:
        print(f"[retriever] Pinecone connections were closed: re-opened in {took:.1f}s")


def prewarm_pinecone() -> None:
    """Called at the START of every document question (see route_query). While the router / rewrite LLM calls and the
    embedding are running (about 2 s), the 3 Pinecone connections are re-opened in the background, so the real searches find
    them open. Works whatever Pinecone's idle timeout is. Fire-and-forget; skipped if Pinecone was used a moment ago."""
    if os.getenv("PINECONE_PREWARM", "0") != "1" or time.monotonic() - _conn_touched < PREWARM_IF_IDLE:
        return
    try:
        task = asyncio.get_running_loop().create_task(warm_pinecone())
    except RuntimeError:
        return
    _prewarm_tasks.add(task)  # keep a reference so the task is not garbage-collected half way
    task.add_done_callback(_prewarm_tasks.discard)




async def keep_pinecone_warm() -> None:
    """Background task started with the app (see main.py lifespan): warm up once now, then refresh every KEEPALIVE_SECONDS
    for as long as the app is being used."""
    if KEEPALIVE_SECONDS <= 0:
        return
    await warm_pinecone()
    while True:
        await asyncio.sleep(KEEPALIVE_SECONDS)
        if time.monotonic() - _last_search < KEEPALIVE_ACTIVE_WINDOW:
            await warm_pinecone()


# Pinecone calls run one after another over ONE reused connection (default). Measured on a real run: three parallel calls
# each opened a NEW connection, and on a distant network those stalled for 3-12 s, while one reused connection answers in
# ~0.3 s. The calls still run in a worker thread, so the embeddings, keyword searches and other users are never blocked.
# PINECONE_PARALLEL=3 lets them run side by side again (good when the backend runs close to Pinecone).
_pinecone_slots = threading.Semaphore(max(1, int(os.getenv("PINECONE_PARALLEL", "1"))))


def _query_pinecone(query: VectorStoreQuery):
    with _pinecone_slots:
        return vector_store.query(query)


@dataclass
class DenseQuery:
    """What one dense search needs besides the question: the per-user filter and how many hits to ask for."""
    filters: MetadataFilters
    top_k: int


async def dense_search(retriever: DenseQuery, q: str, completed_doc_ids: set[str]) -> Ranked:
    # 1) embed the question (async HTTP, Redis-cached). 2) query Pinecone in a WORKER THREAD: the Pinecone client is
    # synchronous, and calling it on the event loop froze every other sub-query (and every other user) while it ran,
    # which made the sub-queries run one after another instead of side by side.
    global _last_search
    _last_search = time.monotonic()
    embedding = await Settings.embed_model.aget_query_embedding(q)
    result = await asyncio.to_thread(
        _query_pinecone,
        VectorStoreQuery(query_embedding=embedding, similarity_top_k=retriever.top_k, filters=retriever.filters))
    global _conn_touched
    _conn_touched = time.monotonic()
    out: Ranked = []
    for node, score in zip(result.nodes or [], result.similarities or []):
        doc_id = node.metadata.get("doc_id")
        # Pinecone may contain vectors left behind by an interrupted upload or failed cleanup.
        # Only documents whose database state is completed are eligible for retrieval.
        if not doc_id or doc_id not in completed_doc_ids:
            continue
        key = f"{doc_id}#{node.node_id}"
        out.append((key, Chunk(node.get_content(), doc_id, node.metadata.get("file_name"), score or 0)))
    return out


DOC_ID_PAGE = 1000          # Supabase's API returns at most 1000 rows per request by default, so ids are read page by page
DOC_IDS_TTL = 300           # seconds; the list is ALSO replaced at once on every upload / delete (see cache.docs_version)


def _completed_document_ids(user_id: str) -> set[str]:
    """Every completed document id of this user. Read in pages of DOC_ID_PAGE: a single query would silently stop at the
    API's row limit and hide the documents after it from search."""
    ids: set[str] = set()
    start = 0
    while True:
        response = (
            supabase.table("documents")
            .select("id")
            .eq("user_id", user_id)
            .eq("ingestion_status", "completed")
            .order("id")  # a stable order, so pages never overlap or skip a row
            .range(start, start + DOC_ID_PAGE - 1)
            .execute()
        )
        rows = response.data or []
        ids.update(row["id"] for row in rows if row.get("id"))
        if len(rows) < DOC_ID_PAGE:
            return ids
        start += DOC_ID_PAGE


_LOCAL_IDS_TTL = 300.0      # seconds; the local copy is also dropped at once on every upload / delete (invalidate_doc_ids)
_local_ids: dict[str, tuple[float, object, set[str]]] = {}   # user_id -> (expires_at, docs_version, ids)


def invalidate_doc_ids(user_id: str) -> None:
    """Called after an upload / delete so the next question reads the library again."""
    _local_ids.pop(user_id, None)


async def completed_document_ids(user_id: str) -> set[str]:
    """Cached twice: in this process (so the verifier's retry, and back-to-back questions, don't repeat the Supabase read)
    and in Redis under the user's library version. An upload or delete changes the version / invalidates the local copy, so
    the next question reads the database again. Errors still propagate (fail closed)."""
    version = await cache.docs_version(user_id)  # None when Redis can't be used
    now = time.monotonic()
    local = _local_ids.get(user_id)
    if local and local[0] > now and local[1] == version:
        return set(local[2])
    k = cache.key("docids", user_id, version) if version else None
    ids: set[str] | None = None
    if k:
        hit = await cache.aget_json(k)
        if isinstance(hit, list):
            ids = set(hit)
    if ids is None:
        ids = await asyncio.to_thread(_completed_document_ids, user_id)
        if k:
            await cache.aset_json(k, sorted(ids), DOC_IDS_TTL)
    _local_ids[user_id] = (now + _LOCAL_IDS_TTL, version, set(ids))
    return ids


def to_or_query(q: str) -> str:
    """'what is the refund policy?' -> 'what | is | the | refund | policy'
    Postgres removes stop words itself. We use OR (not AND) so one missing word doesn't kill the match."""
    words = list(dict.fromkeys(w.lower() for w in re.findall(r"[^\W_]+", q) if len(w) > 1))
    return " | ".join(words[:15])


async def keyword_search(q: str, user_id: str, limit: int, completed_doc_ids: set[str]) -> Ranked:
    tsq = to_or_query(q)
    if not tsq:
        return []
    try:
        # search_chunks is a SQL function (see supabase/schema_v2_additions.sql). It filters by user_id.
        rows = await asyncio.to_thread(lambda: supabase.rpc(
            "search_chunks", {"p_user_id": user_id, "p_query": tsq, "p_limit": limit}).execute().data)
    except Exception as e:
        # If the SQL wasn't run yet (or Postgres hiccups) we still answer, with dense search only.
        print(f"[retriever] keyword search skipped: {type(e).__name__}: {e}")
        return []
    return [(r["id"], Chunk(r["content"], r["doc_id"], r["file_name"], r["rank"]))
            for r in rows if r.get("doc_id") in completed_doc_ids]


def rrf(ranked_lists: list[Ranked]) -> list[Chunk]:
    scores: dict[str, float] = {}
    chunks: dict[str, Chunk] = {}
    for ranked in ranked_lists:
        for rank, (key, chunk) in enumerate(ranked):  # rank 0 = best
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank + 1)
            chunks.setdefault(key, chunk)
    best_first = sorted(scores, key=scores.get, reverse=True)
    return [replace(chunks[k], score=scores[k]) for k in best_first]


async def make_queries(query: str, history: list[dict] | None) -> list[str]:
    """Longer questions -- or any follow-up in an ongoing chat -- are rewritten into standalone
    search queries (this is one LLM call). Short first questions are searched as they are (no call)."""
    if not history and len(query.split()) < 6:
        return [query]
    convo = format_history(history)
    context = f"Conversation so far (resolve words like 'it' or 'that one' using it):\n{convo}\n\n" if convo else ""
    try:
        subs = await ask_json(f'{context}Rewrite the newest question as up to 3 standalone search queries, '
                              f'as a JSON string array: "{query}"')
        if isinstance(subs, dict):  # some models wrap the array in an object
            subs = next((v for v in subs.values() if isinstance(v, list)), [])
        subs = [s for s in subs if isinstance(s, str) and s.strip()][:3]
        return subs or [query]
    except Exception as e:
        print(f"[retriever] query rewrite failed ({type(e).__name__}), using the raw question")
        return [query]


async def retrieve(query: str, user_id: str, top_k: int = 5, history: list[dict] | None = None,
                   queries: list[str] | None = None):
    """`queries` lets a caller that already rewrote the question (the LangGraph `rewrite_query` node) pass the
    sub-queries in, so the rewrite LLM call is not repeated (e.g. on the verifier's wider retry)."""
    queries = queries or await make_queries(query, history)

    try:
        completed_doc_ids = await completed_document_ids(user_id)
    except Exception as e:
        # Fail closed: a document in `processing` or `failed` state must never become searchable.
        print(f"[retriever] completion-state lookup failed: {type(e).__name__}: {e}")
        return [], queries

    if not completed_doc_ids:
        return [], queries

    # Per-user isolation: Pinecone only returns chunks tagged with this user's id
    filters = MetadataFilters(filters=[MetadataFilter(key="user_id", value=user_id, operator=FilterOperator.EQ)])
    retriever = DenseQuery(filters=filters, top_k=top_k)

    # For every sub-query run BOTH searches at the same time, then fuse all the lists together.
    jobs = []
    for q in queries:
        jobs.append(dense_search(retriever, q, completed_doc_ids))
        jobs.append(keyword_search(q, user_id, top_k, completed_doc_ids))
    ranked_lists = await asyncio.gather(*jobs)

    chunks = rrf(list(ranked_lists))[:top_k]
    return chunks, queries