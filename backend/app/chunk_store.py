"""The `chunks` table: chunk text, its pgvector embedding and the full-text index live in ONE row (supabase/schema.sql).

Used by ingestion (write / delete). Reading (search) is in agents/retriever.py.

The embedded text is LlamaIndex's EMBED view of each chunk, i.e. "file_name: <name>" + blank line + chunk text (user_id / doc_id are
excluded from it), exactly what the app embedded before the move to pgvector. `embedding_text()` builds that string.
"""
from __future__ import annotations

import os

from llama_index.core.schema import MetadataMode, TextNode

from app.config import EMBED_DIM, supabase

UPSERT_BATCH = max(1, int(os.getenv("CHUNK_UPSERT_BATCH", "50")))   # 1536 floats per row: keep each request small


def embedding_text(file_name: str, content: str) -> str:
    """The exact text that is sent to the embedding model for one chunk."""
    node = TextNode(
        text=content,
        metadata={"user_id": "-", "doc_id": "-", "file_name": file_name},
        excluded_embed_metadata_keys=["user_id", "doc_id"],
        excluded_llm_metadata_keys=["user_id", "doc_id"],
    )
    return node.get_content(metadata_mode=MetadataMode.EMBED)


def check_vector(vector: list[float]) -> list[float]:
    """Refuse to store a vector of the wrong size: it would be unsearchable (and Postgres would reject it anyway)."""
    if len(vector) != EMBED_DIM:
        raise ValueError(f"embedding has {len(vector)} dimensions, the chunks table expects {EMBED_DIM}")
    return [float(x) for x in vector]


def chunk_row(doc_id: str, user_id: str, file_name: str, index: int, content: str, vector: list[float]) -> dict:
    return {
        "id": f"{doc_id}#{index}",           # same id shape as before: how RRF recognises a dense and a keyword hit as one chunk
        "doc_id": doc_id,
        "user_id": user_id,
        "file_name": file_name,
        "chunk_index": index,
        "content": content,
        "embedding": check_vector(vector),
    }


def upsert_chunks(rows: list[dict], client=None) -> None:
    """Idempotent (the id is deterministic), so a retry after a failure simply overwrites."""
    client = client or supabase
    for start in range(0, len(rows), UPSERT_BATCH):
        client.table("chunks").upsert(rows[start:start + UPSERT_BATCH], on_conflict="id").execute()


def delete_chunks(doc_id: str, client=None) -> None:
    (client or supabase).table("chunks").delete().eq("doc_id", doc_id).execute()