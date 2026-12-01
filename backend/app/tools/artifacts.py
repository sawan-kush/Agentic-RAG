"""Files made by the Python sandbox (charts, CSVs, the script itself). Stored in the SAME private Supabase Storage
bucket as your documents, under '<user_id>/artifacts/', so they survive a page refresh and are visible in the chat
history. The browser can only fetch them through GET /artifacts/<id>, which checks that the file belongs to the caller."""
import asyncio, re, uuid
from app.config import supabase
from app.tools import settings as S

BUCKET = "documents"
# extension -> (mime type, may it be shown inline as an <img>?)
KINDS = {"png": ("image/png", True), "jpg": ("image/jpeg", True), "jpeg": ("image/jpeg", True), "svg": ("image/svg+xml", False),
         "csv": ("text/csv", False), "txt": ("text/plain", False), "json": ("application/json", False),
         "md": ("text/markdown", False), "py": ("text/x-python", False), "pdf": ("application/pdf", False)}
ID_RE = re.compile(r"^[0-9a-f]{32}\.(" + "|".join(KINDS) + r")$")
PNG_MAGIC, JPG_MAGIC = b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"


def safe_filename(name: str, fallback: str = "file") -> str:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", (name or "").strip())[:80].strip("._")
    return name or fallback


def extension(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def looks_valid(ext: str, data: bytes) -> bool:
    """A file called .png must really be a PNG: it is shown to the user as an image."""
    if ext == "png":
        return data.startswith(PNG_MAGIC)
    if ext in ("jpg", "jpeg"):
        return data.startswith(JPG_MAGIC)
    return True


async def save(user_id: str, name: str, data: bytes) -> dict | None:
    """Stores one file and returns the entry that goes into the message's `sources` (kind='artifact'), or None if it
    is not allowed (unknown type, too big, not really an image) or the upload failed."""
    name = safe_filename(name)
    ext = extension(name)
    if ext not in KINDS or not data or len(data) > S.ARTIFACT_MAX_BYTES or not looks_valid(ext, data):
        return None
    mime, inline = KINDS[ext]
    artifact_id = f"{uuid.uuid4().hex}.{ext}"
    try:
        await asyncio.to_thread(lambda: supabase.storage.from_(BUCKET).upload(
            f"{user_id}/artifacts/{artifact_id}", data, {"content-type": mime}))
    except Exception as e:
        print(f"[artifacts] could not store {name}: {type(e).__name__}: {e}")
        return None
    return {"kind": "artifact", "artifactId": artifact_id, "fileName": name, "mime": mime, "inline": inline, "size": len(data)}


async def load(user_id: str, artifact_id: str) -> tuple[bytes, str, bool] | None:
    """(bytes, mime, inline) or None. The id is validated, and the path always starts with the CALLER's user id."""
    if not ID_RE.match(artifact_id or ""):
        return None
    mime, inline = KINDS[artifact_id.rsplit(".", 1)[1]]
    try:
        data = await asyncio.to_thread(lambda: supabase.storage.from_(BUCKET).download(f"{user_id}/artifacts/{artifact_id}"))
    except Exception:
        return None
    return data, mime, inline