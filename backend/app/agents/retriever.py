"""Agent 2: Retrieval & Query Engine -- HYBRID search, entirely inside one Supabase (Postgres) database.

Two searches run side by side and their ranked lists are merged:
  1. Dense / semantic search: pgvector (`match_chunks` SQL function; finds chunks that MEAN the same thing)
  2. Keyword search: Postgres full-text search (`search_chunks` SQL function; finds chunks with the same WORDS,
     e.g. product codes, names, rare terms that embeddings often miss)
The merge uses Reciprocal Rank Fusion (RRF): a chunk's score is the sum of 1/(60 + rank)
over every list it appears in, so chunks that rank well in BOTH lists float to the top.
(The SQL function `hybrid_search_chunks` does the same fusion for a single query; the app fuses in Python because it merges
the lists of ALL rewritten sub-queries at once.)
"""
import asyncio, re, time
from dataclasses import dataclass, replace
from llama_index.core import Settings
from app import cache
from app.config import supabase
from app.agents.router import ask_json, format_history

RRF_K = 60  # standard RRF constant; larger = flatter weighting between ranks


@dataclass
class Chunk:
    text: str
    doc_id: str
    file_name: str
    score: float


# A ranked list is a list of (chunk_key, Chunk). The key '{doc_id}#{chunk_number}' is the id of the row in the Postgres
# `chunks` table, which is how RRF knows a dense hit and a keyword hit are the same chunk.
Ranked = list[tuple[str, Chunk]]


@dataclass
class DenseQuery:
    """What one dense search needs besides the question: whose chunks to search and how many hits to ask for."""
    user_id: str
    top_k: int


def _match_chunks(user_id: str, embedding: list[float], top_k: int) -> list[dict]:
    """One round trip: the nearest chunks of this user's COMPLETED documents (user + status filters run inside Postgres)."""
    return supabase.rpc("match_chunks", {"p_user_id": user_id, "p_embedding": embedding, "p_limit": top_k}).execute().data or []


async def dense_search(retriever: DenseQuery, q: str, completed_doc_ids: set[str]) -> Ranked:
    # 1) embed the question (async HTTP, Redis-cached). 2) ask Postgres in a WORKER THREAD: the supabase client is
    # synchronous, and calling it on the event loop would freeze every other sub-query (and every other user) while it runs.
    embedding = await Settings.embed_model.aget_query_embedding(q)
    rows = await asyncio.to_thread(_match_chunks, retriever.user_id, embedding, retriever.top_k)
    out: Ranked = []
    for r in rows:
        doc_id = r.get("doc_id")
        # Belt and braces: Postgres already returns completed documents only, but retrieval stays fail-closed here too.
        if not doc_id or doc_id not in completed_doc_ids:
            continue
        out.append((r["id"], Chunk(r["content"], doc_id, r.get("file_name"), r.get("similarity") or 0)))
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
        # search_chunks is a SQL function (see supabase/schema.sql). It filters by user_id and document status.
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

    # Per-user isolation: the SQL functions only look at chunks whose user_id (and whose document's user_id) is this user's.
    retriever = DenseQuery(user_id=user_id, top_k=top_k)

    # For every sub-query run BOTH searches at the same time, then fuse all the lists together.
    jobs = []
    for q in queries:
        jobs.append(dense_search(retriever, q, completed_doc_ids))
        jobs.append(keyword_search(q, user_id, top_k, completed_doc_ids))
    ranked_lists = await asyncio.gather(*jobs)

    chunks = rrf(list(ranked_lists))[:top_k]
    return chunks, queries