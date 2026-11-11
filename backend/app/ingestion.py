"""Upload -> checks -> Supabase Storage -> extract text (a vision model describes images, OCR reads scanned PDFs) -> chunk -> embed -> Pinecone (+ Postgres chunks)."""
import asyncio, io, re, uuid, zipfile
from fastapi import HTTPException
from pypdf import PdfReader
from docx import Document as DocxDocument
from docx.text.paragraph import Paragraph
from llama_index.core import Document, VectorStoreIndex, StorageContext
from llama_index.core.node_parser import SentenceSplitter
from app.config import supabase, vector_store, pinecone_index
from app import multimodal

MAX_BYTES = 10 * 1024 * 1024  # 10 MB per file
MAX_DOCS = 20                 # documents per user
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ALLOWED = {".pdf": "application/pdf", ".docx": DOCX_MIME, ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
           ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
           ".heic": "image/heic", ".heif": "image/heif"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif"}  # understood by a Gemini vision model
SUPPORTED = "PDF, DOCX, TXT, MD, CSV and image files (PNG, JPG, WEBP, HEIC)"
MIN_TEXT_PER_PAGE = 25  # a PDF with fewer characters per page than this has no real text layer: it is a scan
MAX_UNPACKED = 100 * 1024 * 1024  # a DOCX is a zip file: refuse "zip bombs" that unpack to something enormous


def clean_text(text: str) -> str:
    # Postgres text columns reject NUL bytes, and lone surrogates break JSON, so scrub both.
    return text.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")


def looks_scanned(data: bytes, text: str) -> bool:
    """A PDF whose pages are just pictures yields (almost) no text. Page numbers alone don't count as text."""
    try:
        pages = len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        pages = 1
    return len(text.strip()) < MIN_TEXT_PER_PAGE * max(pages, 1)


def docx_text(data: bytes) -> str:
    """The text of a Word document, in order: paragraphs, and tables row by row with cells separated by " | "."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:  # raises BadZipFile if it isn't a real .docx
        if "word/document.xml" not in z.namelist() or sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
            raise ValueError("not a Word document, or far too large once unpacked")
    lines = []
    for item in DocxDocument(io.BytesIO(data)).iter_inner_content():
        if isinstance(item, Paragraph):
            lines.append(item.text)
            continue
        for row in item.rows:
            seen, cells = set(), []
            for cell in row.cells:
                if id(cell._tc) not in seen:  # a merged cell shows up once per column it spans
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
            reader.decrypt("")  # many "protected" PDFs just have an empty password
        text = "\n".join(p.extract_text() or "" for p in reader.pages)
    else:
        text = data.decode("utf-8-sig", errors="ignore")  # TXT, MD, CSV ("-sig" drops the invisible marker some editors add)
    return clean_text(text)


async def ingest(user_id: str, name: str, data: bytes) -> dict:
    # ---- 1. Checks. These are the REAL limits: the frontend checks are only for friendliness ----
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED:
        raise HTTPException(415, f"Only {SUPPORTED} are supported.")
    if len(data) == 0:
        raise HTTPException(400, "That file is empty.")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "That file is larger than 10 MB.")
    is_image, mime = ext in IMAGE_EXTS, ALLOWED[ext]
    if is_image:  # trust the file's first bytes, not its name
        mime = multimodal.sniff_image(data)
        if mime is None:
            raise HTTPException(415, "That doesn't look like a valid PNG, JPG, WEBP or HEIC image.")

    count = await asyncio.to_thread(lambda: supabase.table("documents").select("id", count="exact")
                                    .eq("user_id", user_id).execute().count)
    if (count or 0) >= MAX_DOCS:
        raise HTTPException(409, f"You have reached the limit of {MAX_DOCS} documents. Delete one to upload another.")

    text, ocr_used, vision_used = "", False, False
    try:
        if not is_image:
            text = await asyncio.to_thread(extract_text, name, data)
    except Exception as e:
        print(f"[ingest] could not read {name}: {type(e).__name__}: {e}")
        raise HTTPException(422, "We couldn't read this file. It may be corrupted or password-protected.")
    # Neither images nor PDFs that are only pictures of pages have text to extract, so Gemini reads them instead.
    # Whatever it writes then goes through exactly the same chunking, embedding and indexing as any other document.
    if is_image:
        # A vision model describes what the picture SHOWS (scene, landmarks, objects, people) plus any text in it, so
        # questions can be answered even when the image has no words at all (e.g. a photo in front of a monument).
        described = clean_text(await multimodal.describe_image(data, mime))
        if described.strip():
            text = f'AI description of the image "{name}" (what the photo shows):\n\n{described}'
        vision_used = True
    elif ext == ".pdf" and await asyncio.to_thread(looks_scanned, data, text):
        text, ocr_used = clean_text(await multimodal.ocr(data, mime)), True
    if not text.strip():
        raise HTTPException(422, "The AI couldn't describe this image. It may have been blocked by safety filters, or be damaged."
                                 if is_image else
                                 "No text could be extracted, even with text recognition (OCR). The file may be blank or unreadable."
                                 if ocr_used else "No text could be extracted from this file.")

    # ---- 2. Save everywhere. If any step fails we undo the earlier ones ----
    doc_id = str(uuid.uuid4())
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", name)  # Storage keys dislike spaces and unicode
    path = f"{user_id}/{doc_id}-{safe_name}"
    try:
        def save():
            supabase.storage.from_("documents").upload(path, data, {"content-type": mime})
            supabase.table("documents").insert({"id": doc_id, "user_id": user_id, "file_name": name,
                "storage_path": path, "mime": mime, "size_bytes": len(data), "content": text}).execute()
        await asyncio.to_thread(save)

        # The document id is ALSO the LlamaIndex Document id, so every vector id in Pinecone becomes
        # '{doc_id}#{chunk_number}'. That shared prefix is what lets us delete a document's vectors later.
        doc = Document(text=text, id_=doc_id,
                       metadata={"user_id": user_id, "doc_id": doc_id, "file_name": name},
                       excluded_embed_metadata_keys=["user_id", "doc_id"],  # ids carry no meaning, keep them out of the embedding
                       excluded_llm_metadata_keys=["user_id", "doc_id"])
        nodes = SentenceSplitter(chunk_size=512, chunk_overlap=64).get_nodes_from_documents([doc])
        for i, node in enumerate(nodes):
            node.id_ = str(i)  # LlamaIndex prefixes '{doc_id}#' for us -> vector id '{doc_id}#{i}'

        await asyncio.to_thread(VectorStoreIndex, nodes, storage_context=StorageContext.from_defaults(vector_store=vector_store))

        # Copy the chunk text into Postgres too: that is what powers the keyword half of hybrid search.
        rows = [{"id": f"{doc_id}#{i}", "doc_id": doc_id, "user_id": user_id, "file_name": name,
                 "content": n.get_content()} for i, n in enumerate(nodes)]
        def save_chunks():
            for start in range(0, len(rows), 200):  # insert in batches so one request isn't huge
                supabase.table("chunks").insert(rows[start:start + 200]).execute()
            supabase.table("documents").update({"chunk_count": len(nodes)}).eq("id", doc_id).execute()
        await asyncio.to_thread(save_chunks)
    except Exception as e:
        print(f"[ingest] failed for {name}: {type(e).__name__}: {e}")
        await asyncio.to_thread(remove_everything, doc_id, path)  # best-effort cleanup, no half-indexed files
        raise HTTPException(502, "Indexing failed (the AI service may be rate-limited). Please try again in a minute.")
    return {"id": doc_id, "chunks": len(nodes), "ocr": ocr_used, "vision": vision_used}


def delete_vectors(doc_id: str):
    """Pinecone: serverless/starter indexes can't delete by metadata filter, but they CAN list ids by prefix.
    So: list every id starting with '{doc_id}#', then delete those ids (max 1000 per request)."""
    namespace = getattr(vector_store, "namespace", None) or ""
    ids = []
    for page in pinecone_index.list(prefix=f"{doc_id}#", namespace=namespace):
        items = getattr(page, "vectors", page)  # newer SDKs: page.vectors (objects). older: a list of id strings
        ids += [x if isinstance(x, str) else x.id for x in items]
    for start in range(0, len(ids), 1000):
        pinecone_index.delete(ids=ids[start:start + 1000], namespace=namespace)


def remove_everything(doc_id: str, storage_path: str):
    """Best-effort cleanup used when an upload fails halfway. Each step is allowed to fail on its own."""
    for step in (lambda: delete_vectors(doc_id),
                 lambda: supabase.storage.from_("documents").remove([storage_path]),
                 lambda: supabase.table("documents").delete().eq("id", doc_id).execute()):  # also deletes its chunks (CASCADE)
        try:
            step()
        except Exception as e:
            print(f"[cleanup] step failed: {type(e).__name__}: {e}")


async def delete_document(user_id: str, doc_id: str):
    # Ownership check: the row must belong to THIS user, otherwise we pretend it doesn't exist.
    rows = await asyncio.to_thread(lambda: supabase.table("documents").select("storage_path")
                                   .eq("id", doc_id).eq("user_id", user_id).execute().data)
    if not rows:
        raise HTTPException(404, "Document not found.")

    # Order matters: vectors first. If Pinecone fails we stop with the DB row still there,
    # so you can simply retry. (The other way round would leave vectors nobody can find.)
    try:
        await asyncio.to_thread(delete_vectors, doc_id)
    except Exception as e:
        print(f"[delete] pinecone failed: {type(e).__name__}: {e}")
        raise HTTPException(502, "Couldn't remove the document from the search index. Please try again.")
    try:
        await asyncio.to_thread(lambda: supabase.storage.from_("documents").remove([rows[0]["storage_path"]]))
    except Exception as e:  # file already gone? not worth blocking the delete
        print(f"[delete] storage remove failed: {type(e).__name__}: {e}")
    await asyncio.to_thread(lambda: supabase.table("documents").delete().eq("id", doc_id).eq("user_id", user_id).execute())