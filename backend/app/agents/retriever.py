"""Agent 2: Retrieval & Query Engine -- HYBRID search.

Two searches run side by side and their ranked lists are merged:
  1. Dense / semantic search: Pinecone (finds chunks that MEAN the same thing)
  2. Keyword search: Supabase Postgres full-text search (finds chunks with the same WORDS,
     e.g. product codes, names, rare terms that embeddings often miss)
The merge uses Reciprocal Rank Fusion (RRF): a chunk's score is the sum of 1/(60 + rank)
over every list it appears in, so chunks that rank well in BOTH lists float to the top.
"""
import asyncio, json, re
from dataclasses import dataclass, replace
from llama_index.core import VectorStoreIndex
from llama_index.core.vector_stores import MetadataFilters, MetadataFilter, FilterOperator
from app import cache
from app.config import vector_store, supabase
from app.config import vector_store, supabase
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


async def dense_search(retriever, q: str, completed_doc_ids: set[str]) -> Ranked:
    out: Ranked = []
    for n in await retriever.aretrieve(q):
        doc_id = n.node.metadata.get("doc_id")
        # Pinecone may contain vectors left behind by an interrupted upload or failed cleanup.
        # Only documents whose database state is completed are eligible for retrieval.
        if not doc_id or doc_id not in completed_doc_ids:
            continue
        key = f"{doc_id}#{n.node.node_id}"
        out.append((key, Chunk(n.node.get_content(), doc_id, n.node.metadata.get("file_name"), n.score or 0)))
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


async def completed_document_ids(user_id: str) -> set[str]:
    """Cached in Redis under the user's library version: an upload or delete changes the version, so the next question
    reads the database again. With Redis off or down this is simply the database read. Errors still propagate (fail closed)."""
    version = await cache.docs_version(user_id)  # None when Redis can't be used
    k = cache.key("docids", user_id, version) if version else None
    if k:
        hit = await cache.aget_json(k)
        if isinstance(hit, list):
            return set(hit)
    ids = await asyncio.to_thread(_completed_document_ids, user_id)
    if k:
        await cache.aset_json(k, sorted(ids), DOC_IDS_TTL)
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

    index = VectorStoreIndex.from_vector_store(vector_store)
    # Per-user isolation: Pinecone only returns chunks tagged with this user's id
    filters = MetadataFilters(filters=[MetadataFilter(key="user_id", value=user_id, operator=FilterOperator.EQ)])
    retriever = index.as_retriever(similarity_top_k=top_k, filters=filters)

    # For every sub-query run BOTH searches at the same time, then fuse all the lists together.
    jobs = []
    for q in queries:
        jobs.append(dense_search(retriever, q, completed_doc_ids))
        jobs.append(keyword_search(q, user_id, top_k, completed_doc_ids))
    ranked_lists = await asyncio.gather(*jobs)

    chunks = rrf(list(ranked_lists))[:top_k]
    return chunks, queries