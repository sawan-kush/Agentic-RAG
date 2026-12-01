"""Upload, extract, chunk, embed and index documents with retryable/idempotent ingestion.

A failed indexing attempt keeps its document row, source file, extracted text and content hash.
Successful embedding batches remain in Redis. Re-uploading the exact same file reuses the
same document id, cleans any partial Pinecone/Postgres index state, and reuses cached vectors.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import re
import time
import uuid
import zipfile
from datetime import datetime, timezone

from fastapi import HTTPException
from pypdf import PdfReader
from docx import Document as DocxDocument
from docx.text.paragraph import Paragraph
from llama_index.core import Document, VectorStoreIndex, StorageContext
from llama_index.core.node_parser import SentenceSplitter

from app import multimodal
from app.config import pinecone_index, supabase, vector_store
from app.quota_retry import is_transient_google_error

MAX_BYTES = 10 * 1024 * 1024  # User's per-file limit remains 10 MB.
MAX_DOCS = 20
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ALLOWED = {
    ".pdf": "application/pdf", ".docx": DOCX_MIME, ".txt": "text/plain",
    ".md": "text/markdown", ".csv": "text/csv", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".heic": "image/heic", ".heif": "image/heif",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif"}
SUPPORTED = "PDF, DOCX, TXT, MD, CSV and image files (PNG, JPG, WEBP, HEIC)"
MIN_TEXT_PER_PAGE = 25
MAX_UNPACKED = 100 * 1024 * 1024
CHUNK_SIZE = 512
CHUNK_OVERLAP = 64

# Prevent two identical uploads from being indexed concurrently in the same backend process.
# Database unique index on (user_id, content_hash) provides the cross-request/database guard.
_upload_locks: dict[str, asyncio.Lock] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def clean_text(text: str) -> str:
    return text.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")


def looks_scanned(data: bytes, text: str) -> bool:
    """Treat PDFs with almost no text per page as scans that need OCR."""
    try:
        pages = len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        pages = 1
    return len(text.strip()) < MIN_TEXT_PER_PAGE * max(pages, 1)


def docx_text(data: bytes) -> str:
    """Extract paragraphs and tables from a DOCX, preserving document order."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if "word/document.xml" not in archive.namelist() or sum(
            item.file_size for item in archive.infolist()
        ) > MAX_UNPACKED:
            raise ValueError("not a Word document, or far too large once unpacked")

    lines = []
    for item in DocxDocument(io.BytesIO(data)).iter_inner_content():
        if isinstance(item, Paragraph):
            lines.append(item.text)
            continue
        for row in item.rows:
            seen, cells = set(), []
            for cell in row.cells:
                if id(cell._tc) not in seen:
                    seen.add(id(cell._tc))
                    cells.append(cell.text.strip().replace("\n", " "))
            lines.append(" | ".join(cells))
    return "\n".join(lines)


def extract_text(name: str, data: bytes) -> str:
    if name.lower().endswith(".docx"):
        text = docx_text(data)
    elif name.lower().endswith(".pdf"):
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
        # pypdf extracts searchable PDF text locally; a 500-page text PDF does not need Gemini OCR.
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    else:
        text = data.decode("utf-8-sig", errors="ignore")
    return clean_text(text)


def _get_existing_document(user_id: str, content_hash: str) -> dict | None:
    response = (
        supabase.table("documents")
        .select("id,user_id,file_name,storage_path,mime,size_bytes,chunk_count,content,content_hash,ingestion_status")
        .eq("user_id", user_id)
        .eq("content_hash", content_hash)
        .limit(1)
        .execute()
    )
    rows = response.data or []
    return rows[0] if rows else None


def _count_active_documents(user_id: str) -> int:
    response = (
        supabase.table("documents")
        .select("id", count="exact")
        .eq("user_id", user_id)
        .neq("ingestion_status", "failed")
        .execute()
    )
    return int(response.count or 0)


def _upsert_storage(path: str, data: bytes, mime: str) -> None:
    # Upsert handles a retained source file from a previous failed attempt.
    supabase.storage.from_("documents").upload(
        path,
        data,
        {"content-type": mime, "upsert": "true"},
    )


def _remove_partial_index(doc_id: str) -> list[str]:
    """Try to remove both vector and keyword-index rows; return names of failed cleanup steps."""
    failures: list[str] = []
    try:
        delete_vectors(doc_id)
    except Exception as exc:
        failures.append("Pinecone vectors")
        print(f"[cleanup] Pinecone vectors for {doc_id} failed: {type(exc).__name__}: {exc}")

    try:
        supabase.table("chunks").delete().eq("doc_id", doc_id).execute()
    except Exception as exc:
        failures.append("Postgres chunks")
        print(f"[cleanup] PostgreSQL chunks for {doc_id} failed: {type(exc).__name__}: {exc}")

    return failures


def _mark_failed(doc_id: str, error: str) -> None:
    """Keep the original file and extracted text so a same-file retry can resume."""
    supabase.table("documents").update({
        "ingestion_status": "failed",
        "ingestion_error": error[:1000],
        "ingestion_updated_at": _now(),
        "chunk_count": 0,
    }).eq("id", doc_id).execute()


async def ingest(user_id: str, name: str, data: bytes) -> dict:
    """Ingest one file. An exact same-file retry reuses its document id and cached embeddings."""
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED:
        raise HTTPException(415, f"Only {SUPPORTED} are supported.")
    if not data:
        raise HTTPException(400, "That file is empty.")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "That file is larger than 10 MB.")

    is_image = ext in IMAGE_EXTS
    mime = ALLOWED[ext]
    if is_image:
        mime = multimodal.sniff_image(data)
        if mime is None:
            raise HTTPException(415, "That doesn't look like a valid PNG, JPG, WEBP or HEIC image.")

    content_hash = hashlib.sha256(data).hexdigest()
    lock_key = f"{user_id}:{content_hash}"
    lock = _upload_locks.setdefault(lock_key, asyncio.Lock())
    async with lock:
        return await _ingest_locked(user_id, name, data, ext, mime, is_image, content_hash)


async def _ingest_locked(
    user_id: str,
    name: str,
    data: bytes,
    ext: str,
    mime: str,
    is_image: bool,
    content_hash: str,
) -> dict:
    # Check for the same file BEFORE the document-count limit. This lets a failed upload
    # be retried even when the user's document quota is otherwise full.
    existing = await asyncio.to_thread(_get_existing_document, user_id, content_hash)
    if existing and existing.get("ingestion_status") == "completed":
        return {
            "id": existing["id"],
            "chunks": int(existing.get("chunk_count") or 0),
            "ocr": False,
            "vision": False,
            "already": True,
        }

    if not existing:
        count = await asyncio.to_thread(_count_active_documents, user_id)
        if count >= MAX_DOCS:
            raise HTTPException(
                409,
                f"You have reached the limit of {MAX_DOCS} active documents. "
                "Delete one to upload another.",
            )

    text = (existing.get("content") or "") if existing else ""
    ocr_used = False
    vision_used = False

    # A failed/processing record already contains extracted text. Reuse it, and let the
    # OCR page cache / embedding cache cover the parts that were successful last time.
    if not text.strip():
        try:
            if not is_image:
                text = await asyncio.to_thread(extract_text, name, data)
        except Exception as exc:
            print(f"[ingest] could not read {name}: {type(exc).__name__}: {exc}")
            raise HTTPException(422, "We couldn't read this file. It may be corrupted or password-protected.")

        if is_image:
            described = clean_text(await multimodal.describe_image(data, mime))
            if described.strip():
                text = f'AI description of the image "{name}" (what the photo shows):\n\n{described}'
            vision_used = True
        elif ext == ".pdf" and await asyncio.to_thread(looks_scanned, data, text):
            text = clean_text(await multimodal.ocr(data, mime))
            ocr_used = True

        if not text.strip():
            raise HTTPException(
                422,
                "The AI couldn't describe this image. It may have been blocked by safety filters, or be damaged."
                if is_image else
                "No text could be extracted, even with text recognition (OCR). The file may be blank or unreadable."
                if ext == ".pdf" else
                "No text could be extracted from this file.",
            )

    # Deterministic per-user/per-file UUID: even if Storage succeeds but the metadata INSERT
    # response is lost, retrying the same file targets the same document and Storage path.
    doc_id = existing["id"] if existing else str(uuid.uuid5(uuid.UUID(user_id), content_hash))
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    path = existing.get("storage_path") if existing else f"{user_id}/{doc_id}-{safe_name}"
    display_name = existing.get("file_name") if existing else name
    record_saved = bool(existing)
    storage_attempted = False

    try:
        if existing:
            # Hide the document from retrieval immediately while it is being retried.
            await asyncio.to_thread(
                lambda: supabase.table("documents").update({
                    "ingestion_status": "processing",
                    "ingestion_error": None,
                    "ingestion_updated_at": _now(),
                    "content": text,
                    "size_bytes": len(data),
                }).eq("id", doc_id).eq("user_id", user_id).execute()
            )
            # Reuse the same path and doc UUID. Upsert the source so a prior partial cleanup
            # or interrupted Storage operation cannot block retry.
            storage_attempted = True
            await asyncio.to_thread(_upsert_storage, path, data, mime)

            # Remove stale partial index state first. Embeddings remain in Redis and are reused.
            cleanup_failures = await asyncio.to_thread(_remove_partial_index, doc_id)
            if cleanup_failures:
                raise RuntimeError(
                    "Could not clear partial indexing state: " + ", ".join(cleanup_failures)
                )
        else:
            storage_attempted = True
            await asyncio.to_thread(_upsert_storage, path, data, mime)
            await asyncio.to_thread(
                lambda: supabase.table("documents").insert({
                    "id": doc_id,
                    "user_id": user_id,
                    "file_name": display_name,
                    "storage_path": path,
                    "mime": mime,
                    "size_bytes": len(data),
                    "chunk_count": 0,
                    "content": text,
                    "content_hash": content_hash,
                    "ingestion_status": "processing",
                    "ingestion_error": None,
                    "ingestion_updated_at": _now(),
                }).execute()
            )
            record_saved = True

        # Deterministic node ids: every Pinecone id is {doc_id}#{chunk_number}.
        doc = Document(
            text=text,
            id_=doc_id,
            metadata={"user_id": user_id, "doc_id": doc_id, "file_name": display_name},
            excluded_embed_metadata_keys=["user_id", "doc_id"],
            excluded_llm_metadata_keys=["user_id", "doc_id"],
        )
        nodes = SentenceSplitter(
            chunk_size=CHUNK_SIZE,
            chunk_overlap=CHUNK_OVERLAP,
        ).get_nodes_from_documents([doc])

        for index, node in enumerate(nodes):
            node.id_ = str(index)

        if not nodes:
            raise ValueError("No chunks were produced from the extracted document text.")

        # CachedEmbedding splits this call into token-bounded batches and commits each
        # successful batch to Redis before moving to the next one.
        await asyncio.to_thread(
            VectorStoreIndex,
            nodes,
            storage_context=StorageContext.from_defaults(vector_store=vector_store),
        )

        # Save text chunks for the keyword-search half of hybrid retrieval.
        rows = [
            {
                "id": f"{doc_id}#{index}",
                "doc_id": doc_id,
                "user_id": user_id,
                "file_name": display_name,
                "content": node.get_content(),
            }
            for index, node in enumerate(nodes)
        ]

        def save_chunks_and_complete():
            for start in range(0, len(rows), 200):
                # Upsert is safe on retry because chunk IDs are deterministic.
                supabase.table("chunks").upsert(
                    rows[start:start + 200], on_conflict="id"
                ).execute()
            supabase.table("documents").update({
                "chunk_count": len(nodes),
                "ingestion_status": "completed",
                "ingestion_error": None,
                "ingestion_updated_at": _now(),
            }).eq("id", doc_id).eq("user_id", user_id).execute()

        await asyncio.to_thread(save_chunks_and_complete)

        return {
            "id": doc_id,
            "chunks": len(nodes),
            "ocr": ocr_used,
            "vision": vision_used,
            "resumed": bool(existing),
        }

    except Exception as exc:
        print(f"[ingest] failed for {display_name}: {type(exc).__name__}: {exc}")

        # If this was a new upload and the document row was not committed, remove the
        # unattached Storage object. Once a row exists, retain it for same-file retry.
        if not record_saved:
            # A network failure can happen after Postgres committed the INSERT but before
            # the client received its response. Check by deterministic doc_id before removing
            # the source file, so we don't strand a processing row without its file.
            try:
                check = await asyncio.to_thread(
                    lambda: supabase.table("documents")
                    .select("id")
                    .eq("id", doc_id)
                    .eq("user_id", user_id)
                    .limit(1)
                    .execute().data
                )
                record_saved = bool(check)
            except Exception as check_exc:
                print(
                    f"[ingest] could not verify document row after failure: "
                    f"{type(check_exc).__name__}: {check_exc}"
                )

        if not record_saved:
            if storage_attempted:
                try:
                    await asyncio.to_thread(
                        lambda: supabase.storage.from_("documents").remove([path])
                    )
                except Exception as cleanup_exc:
                    print(
                        f"[cleanup] orphan source file failed: "
                        f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                    )
        else:
            cleanup_failures = await asyncio.to_thread(_remove_partial_index, doc_id)
            try:
                await asyncio.to_thread(
                    _mark_failed,
                    doc_id,
                    f"{type(exc).__name__}: {exc}" + (
                        f"; cleanup failures: {', '.join(cleanup_failures)}"
                        if cleanup_failures else ""
                    ),
                )
            except Exception as status_exc:
                print(
                    f"[ingest] could not mark {doc_id} failed: "
                    f"{type(status_exc).__name__}: {status_exc}"
                )

        if is_transient_google_error(exc) or "RESOURCE_EXHAUSTED" in str(exc).upper():
            raise HTTPException(
                429,
                "The AI embedding quota is temporarily exhausted. Your upload and "
                "completed embedding batches have been retained. Wait for the quota "
                "window to reset, then upload the exact same file again to resume.",
            ) from exc
        raise HTTPException(
            502,
            "Indexing did not finish. Your uploaded file and completed embedding batches "
            "have been retained. Upload the exact same file again to retry safely.",
        ) from exc


def delete_vectors(doc_id: str):
    """Delete all Pinecone vector IDs with the deterministic document prefix."""
    namespace = getattr(vector_store, "namespace", None) or ""
    ids = []
    for page in pinecone_index.list(prefix=f"{doc_id}#", namespace=namespace):
        items = getattr(page, "vectors", page)
        ids.extend([item if isinstance(item, str) else item.id for item in items])
    for start in range(0, len(ids), 1000):
        pinecone_index.delete(ids=ids[start:start + 1000], namespace=namespace)


def remove_everything(doc_id: str, storage_path: str):
    """Permanent cleanup used only when a document is explicitly deleted."""
    failures = []
    for label, action in (
        ("Pinecone", lambda: delete_vectors(doc_id)),
        ("Storage", lambda: supabase.storage.from_("documents").remove([storage_path])),
        ("Postgres", lambda: supabase.table("documents").delete().eq("id", doc_id).execute()),
    ):
        try:
            action()
        except Exception as exc:
            failures.append(label)
            print(f"[delete] {label} cleanup failed: {type(exc).__name__}: {exc}")
    if failures:
        raise RuntimeError("Could not completely delete document: " + ", ".join(failures))


async def delete_document(user_id: str, doc_id: str):
    rows = await asyncio.to_thread(
        lambda: supabase.table("documents")
        .select("storage_path")
        .eq("id", doc_id)
        .eq("user_id", user_id)
        .execute().data
    )
    if not rows:
        raise HTTPException(404, "Document not found.")

    # Remove vectors first. If Pinecone is unavailable, keep the DB row so deletion can be retried.
    try:
        await asyncio.to_thread(delete_vectors, doc_id)
    except Exception as exc:
        print(f"[delete] Pinecone failed: {type(exc).__name__}: {exc}")
        raise HTTPException(502, "Couldn't remove the document from the search index. Please try again.")

    try:
        await asyncio.to_thread(
            lambda: supabase.storage.from_("documents").remove([rows[0]["storage_path"]])
        )
    except Exception as exc:
        print(f"[delete] Storage remove failed: {type(exc).__name__}: {exc}")

    await asyncio.to_thread(
        lambda: supabase.table("documents")
        .delete()
        .eq("id", doc_id)
        .eq("user_id", user_id)
        .execute()
    )
