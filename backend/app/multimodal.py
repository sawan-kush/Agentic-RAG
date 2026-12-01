"""Gemini-powered OCR (images + scanned PDFs), speech-to-text and text-to-speech.

Everything here uses the SAME `google-genai` client and GEMINI_API_KEY as the chat LLM (config.llm.gemini).
No other AI provider is involved, and each model name is configurable in .env (see config.py):

  VISION GEMINI_VISION_MODEL generate_content with an image part: a detailed description of what a photo SHOWS
  OCR  GEMINI_OCR_MODEL  generate_content with a PDF part (scanned PDFs): the text on the pages
  STT  GEMINI_STT_MODEL  gemini-3.5-transcribe -> Interactions API; any other model -> generate_content + audio part
  TTS  GEMINI_TTS_MODEL  gemini-3.* TTS models -> Interactions API; older preview TTS models -> generate_content

Redis (when enabled) caches OCR text by file content and synthesized speech by text, so retries are free.
"""
import base64, hashlib, io, os, re, wave, asyncio
from fastapi import HTTPException
from google.genai import types
from pypdf import PdfReader, PdfWriter
from app import cache
from app.config import llm, GEMINI_OCR_MODEL, GEMINI_VISION_MODEL, GEMINI_STT_MODEL, GEMINI_TTS_MODEL, GEMINI_TTS_VOICE
from app.quota_retry import fallback_backoff, is_transient_google_error, retry_after_seconds, status_code

client = llm.gemini  # the one Gemini client the whole backend shares


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


MAX_AUDIO_BYTES = 10 * 1024 * 1024                 # same 10 MB ceiling as document uploads
OCR_MAX_TOKENS = _int_env("OCR_MAX_OUTPUT_TOKENS", 65536)
OCR_TIMEOUT_MS = 180_000                           # a big scanned PDF can take a while
OCR_TTL = _int_env("OCR_CACHE_TTL", 7 * 24 * 3600)
OCR_PDF_BATCH_PAGES = max(1, _int_env("OCR_PDF_BATCH_PAGES", 5))
OCR_MAX_ATTEMPTS = max(1, _int_env("OCR_MAX_ATTEMPTS", 6))
OCR_MAX_RETRY_DELAY_SECONDS = max(1, _int_env("OCR_MAX_RETRY_DELAY_SECONDS", 300))
VISION_TIMEOUT_MS = 120_000
VISION_MAX_TOKENS = _int_env("VISION_MAX_OUTPUT_TOKENS", 8192)
TTS_MAX_CHARS = _int_env("TTS_MAX_CHARS", 3000)    # ~3 minutes of speech; longer answers are read up to this point
TTS_TTL = _int_env("TTS_CACHE_TTL", 24 * 3600)
MAX_CACHED_AUDIO = 3 * 1024 * 1024                 # don't let one long answer crowd everything else out of Redis
STT_MODE = (os.getenv("GEMINI_STT_MODE") or "smart").lower()  # "smart" drops fillers ("um") and fixes self-corrections


def gemini_error(e: Exception, what: str) -> HTTPException:
    """Turns a Gemini failure into a short message for the user. The details stay in the server log."""
    code = status_code(e)
    print(f"[{what}] Gemini call failed: {type(e).__name__}: {str(e)[:300]}")
    if code == 429:
        return HTTPException(429, f"The {what} service is busy right now (rate limit). Please try again in a minute.")
    if code in (401, 403):
        return HTTPException(502, f"Gemini refused the {what} request. Check GEMINI_API_KEY and that it may use this model.")
    if code == 404:
        return HTTPException(502, f"The {what} model isn't available. Check its model name in .env.")
    if code == 400:
        return HTTPException(422, f"Gemini couldn't process that input for {what} (unsupported or corrupted).")
    return HTTPException(502, f"The {what} service failed. Please try again.")


# ------------------------------------------------------------------ OCR (images and scanned PDFs)
def sniff_image(data: bytes) -> str | None:
    """The real type of an image, from its first bytes (not from its file name)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":  # HEIC / HEIF: the default photo format of iPhones
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
    return None


OCR_PROMPT = """You are an OCR engine. Transcribe ALL the text in this {kind} exactly as written, in natural reading order.
- Keep the original language and wording. Do not translate, summarise, correct or explain anything.
- Keep line breaks between lines and paragraphs. Write tables row by row, with cells separated by " | ".
- For charts and diagrams, transcribe their titles, labels, legends and numbers.
- Ignore anything that is not text (photos, logos, decoration).
- Output ONLY the transcribed text. If there is no readable text at all, output exactly: [NO_TEXT]"""


class OCRBatchTooLarge(RuntimeError):
    """Gemini hit its output-token ceiling; split this PDF page range into smaller batches."""


async def _ocr_request(data: bytes, mime: str, kind: str, label: str) -> str:
    """OCR one image or one small PDF page batch, with RetryInfo-aware retries."""
    for attempt in range(OCR_MAX_ATTEMPTS):
        try:
            response = await client.aio.models.generate_content(
                model=GEMINI_OCR_MODEL,
                contents=[
                    types.Part.from_bytes(data=data, mime_type=mime),
                    OCR_PROMPT.format(kind=kind),
                ],
                config=types.GenerateContentConfig(
                    temperature=0,
                    max_output_tokens=OCR_MAX_TOKENS,
                    http_options=types.HttpOptions(timeout=OCR_TIMEOUT_MS),
                ),
            )
            if response.candidates and "MAX_TOKENS" in str(
                getattr(response.candidates[0], "finish_reason", "")
            ):
                raise OCRBatchTooLarge(f"OCR output for {label} reached the token limit")
            text = (response.text or "").strip()
            return "" if text == "[NO_TEXT]" else text
        except OCRBatchTooLarge:
            raise
        except Exception as exc:
            if not is_transient_google_error(exc) or attempt + 1 >= OCR_MAX_ATTEMPTS:
                raise gemini_error(exc, "text recognition (OCR)") from exc
            server_delay = retry_after_seconds(exc)
            delay = server_delay if server_delay is not None else fallback_backoff(attempt, 2.0)
            if delay > OCR_MAX_RETRY_DELAY_SECONDS:
                raise HTTPException(
                    429,
                    f"OCR quota is temporarily exhausted. Google requested a {delay:.0f}s wait. "
                    "Please retry the upload later; successfully OCR'd page batches are cached.",
                ) from exc
            print(
                f"[ocr] transient Gemini error for {label} ({type(exc).__name__}); "
                f"retry {attempt + 1}/{OCR_MAX_ATTEMPTS - 1} in {delay:.1f}s"
            )
            await asyncio.sleep(delay)
    return ""


async def ocr(data: bytes, mime: str) -> str:
    """OCR an image or scanned PDF.

    PDFs are sent in small page batches. Each completed page batch is cached independently,
    so if a 500-page scan hits quota, a retry skips page batches already transcribed.
    """
    file_hash = hashlib.sha256(data).hexdigest()
    whole_key = cache.key("ocr", cache.digest(GEMINI_OCR_MODEL, file_hash))
    whole_hit = await cache.aget_json(whole_key)
    if isinstance(whole_hit, dict) and isinstance(whole_hit.get("text"), str):
        return whole_hit["text"]

    if mime != "application/pdf":
        text = await _ocr_request(data, mime, "image", "image")
        if text:
            await cache.aset_json(whole_key, {"text": text}, OCR_TTL)
        return text

    try:
        reader = PdfReader(io.BytesIO(data))
        page_count = len(reader.pages)
    except Exception as exc:
        raise HTTPException(422, "The scanned PDF could not be opened for OCR.") from exc
    if page_count == 0:
        return ""

    async def process_page_range(start: int, end: int) -> str:
        """OCR a range, recursively halving it if the model output limit is reached."""
        batch_key = cache.key(
            "ocrpage",
            cache.digest(GEMINI_OCR_MODEL, file_hash, f"{start}:{end}", OCR_PROMPT),
        )
        cached = await cache.aget_json(batch_key)
        if isinstance(cached, dict) and cached.get("split") is True:
            middle = start + (end - start) // 2
            return await process_page_range(start, middle) + "\n\n" + await process_page_range(middle, end)
        if isinstance(cached, dict) and isinstance(cached.get("text"), str):
            print(f"[ocr] pages {start + 1}-{end} of {page_count}: reused cached OCR")
            return cached["text"]

        writer = PdfWriter()
        for page_index in range(start, end):
            writer.add_page(reader.pages[page_index])
        output = io.BytesIO()
        writer.write(output)
        page_pdf = output.getvalue()
        batch_label = f"pages {start + 1}-{end} of {page_count}"

        try:
            page_text = await _ocr_request(
                page_pdf,
                "application/pdf",
                "document",
                batch_label,
            )
        except OCRBatchTooLarge:
            if end - start <= 1:
                raise HTTPException(
                    422,
                    f"Gemini could not transcribe page {start + 1} within its output limit. "
                    "Try a clearer or lower-resolution scan for that page.",
                )
            # Remember that the range needs splitting, then cache each successful half independently.
            await cache.aset_json(batch_key, {"split": True}, OCR_TTL)
            middle = start + (end - start) // 2
            print(f"[ocr] splitting {batch_label} into smaller page batches")
            return await process_page_range(start, middle) + "\n\n" + await process_page_range(middle, end)

        # Cache immediately after each successful batch, not after the whole book.
        await cache.aset_json(batch_key, {"text": page_text}, OCR_TTL)
        print(f"[ocr] {batch_label}: extracted {len(page_text)} characters")
        return page_text

    extracted: list[str] = []
    for start in range(0, page_count, OCR_PDF_BATCH_PAGES):
        end = min(page_count, start + OCR_PDF_BATCH_PAGES)
        page_text = await process_page_range(start, end)
        if page_text:
            extracted.append(f"\n\n[Pages {start + 1}-{end}]\n{page_text}")

    text = "".join(extracted).strip()
    if text:
        await cache.aset_json(whole_key, {"text": text}, OCR_TTL)
    return text


# ------------------------------------------------------------------ image understanding (vision)
VISION_PROMPT = """You are the vision system of a personal document-search assistant. The user uploaded this image to their
knowledge base. Later they will ask questions about it, and those questions will be answered from YOUR TEXT ALONE, so
describe it thoroughly and accurately. It may contain no text at all (a photo, a scene, a landmark, a person, food, art).

Write plain text with exactly these labelled sections (write "None" for a section that truly has nothing):

Summary: 2-3 sentences on what the image is and what is happening.
Scene and setting: indoors or outdoors, type of place, time of day, weather, lighting, season, atmosphere.
Landmarks and places: name every recognizable landmark, building, monument, city, region or country, with the visible
  evidence, for example "Hawa Mahal (Palace of Winds) in Jaipur, Rajasthan, India: a pink sandstone facade with hundreds of
  small latticed windows". If you are not sure, say "possibly" and why. Never invent a place.
Objects: every notable object, vehicle, animal, food, plant, device or artwork, with colors, counts and positions.
People: how many people; for each one the apparent age group, pose or action, clothing and accessories, expression and
  position in the frame (for example "left foreground"). Describe people only. Do NOT name or identify anyone from their
  face or body, even a famous person. If a name tag or caption states a name, report it under "Text in the image".
Text in the image: transcribe all readable text exactly (signs, labels, documents, screens), or "None".
Composition and quality: camera angle, framing, focus, whether it is a selfie, panorama, screenshot, chart, diagram or
  scanned page.
Other details: colors, mood, activity, and anything else someone might ask about.

Rules: describe only what is visible and never guess beyond it. Write full sentences that name their subject (for example
"The photo shows ...", "The person on the left wears ..."), so every paragraph makes sense on its own. If the image is a
document, screenshot, chart or diagram, describe its structure and transcribe its content."""


async def describe_image(data: bytes, mime: str) -> str:
    """What an image SHOWS, as searchable text: scene, landmarks, objects, people and any text in it.
    A vision model does this once at upload; the text then goes through the same chunking, embedding and retrieval as
    any document. Cached by file content (and model and prompt), so a retried upload doesn't pay twice."""
    key = cache.key("vision", cache.digest(GEMINI_VISION_MODEL, VISION_PROMPT, hashlib.sha256(data).hexdigest()))
    hit = await cache.aget_json(key)
    if isinstance(hit, dict) and isinstance(hit.get("text"), str):
        return hit["text"]
    try:
        r = await client.aio.models.generate_content(
            model=GEMINI_VISION_MODEL,
            contents=[types.Part.from_bytes(data=data, mime_type=mime), VISION_PROMPT],
            config=types.GenerateContentConfig(temperature=0, max_output_tokens=VISION_MAX_TOKENS,
                                               http_options=types.HttpOptions(timeout=VISION_TIMEOUT_MS)))
    except Exception as e:
        raise gemini_error(e, "image analysis") from e
    text = (r.text or "").strip()
    if text:
        await cache.aset_json(key, {"text": text}, OCR_TTL)
    return text


# ------------------------------------------------------------------ speech to text
AUDIO_EXTENSIONS = {".wav": "audio/wav", ".mp3": "audio/mp3", ".m4a": "audio/m4a", ".aac": "audio/aac", ".ogg": "audio/ogg",
                    ".opus": "audio/opus", ".flac": "audio/flac", ".webm": "audio/webm", ".aiff": "audio/aiff", ".aif": "audio/aiff"}
AUDIO_CONTENT_TYPES = {"audio/wav": "audio/wav", "audio/x-wav": "audio/wav", "audio/wave": "audio/wav",
                       "audio/mpeg": "audio/mpeg", "audio/mp3": "audio/mp3", "audio/mp4": "audio/m4a", "audio/x-m4a": "audio/m4a",
                       "audio/m4a": "audio/m4a", "audio/aac": "audio/aac", "audio/ogg": "audio/ogg", "audio/opus": "audio/opus",
                       "audio/flac": "audio/flac", "audio/x-flac": "audio/flac", "audio/webm": "audio/webm",
                       "video/webm": "audio/webm",  # browsers label audio-only WebM recordings like this
                       "audio/aiff": "audio/aiff", "audio/x-aiff": "audio/aiff"}


def audio_mime(filename: str, content_type: str | None) -> str | None:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in AUDIO_EXTENSIONS:
        return AUDIO_EXTENSIONS[ext]
    return AUDIO_CONTENT_TYPES.get((content_type or "").split(";")[0].strip().lower())


STT_PROMPT = ("Transcribe the speech in this audio exactly as spoken, in its original language. "
              "Output ONLY the transcript, with natural punctuation. If there is no speech, output exactly: [NO_SPEECH]")


async def transcribe(data: bytes, mime: str) -> str:
    try:
        if GEMINI_STT_MODEL.startswith("gemini-3.5-transcribe"):
            extra = {"generation_config": {"transcription_config": {"mode": "smart"}}} if STT_MODE == "smart" else {}
            it = await client.aio.interactions.create(
                model=GEMINI_STT_MODEL,
                input=[{"type": "audio", "data": base64.b64encode(data).decode(), "mime_type": mime}], **extra)
            text = it.output_text
        else:  # any other multimodal Gemini model can transcribe too
            r = await client.aio.models.generate_content(
                model=GEMINI_STT_MODEL,
                contents=[types.Part.from_bytes(data=data, mime_type=mime), STT_PROMPT],
                config=types.GenerateContentConfig(temperature=0))
            text = r.text
    except Exception as e:
        raise gemini_error(e, "speech recognition") from e
    text = (text or "").strip()
    return "" if text == "[NO_SPEECH]" else text


async def speech_to_text(filename: str, content_type: str | None, data: bytes) -> str:
    """Checks the upload (these are the real limits) and returns what was said."""
    mime = audio_mime(filename, content_type)
    if mime is None:
        raise HTTPException(415, "Unsupported audio format. Use WAV, MP3, M4A, AAC, OGG, FLAC or WebM.")
    if not data:
        raise HTTPException(400, "That recording is empty.")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(413, "That audio is larger than 10 MB.")
    text = await transcribe(data, mime)
    if not text:
        raise HTTPException(422, "No speech was detected in that audio.")
    return text[:2000]  # the chat box's own length limit


# ------------------------------------------------------------------ text to speech
def speakable(text: str, limit: int | None = None) -> tuple[str, bool]:
    """Chat answers are markdown. Strip it so the voice doesn't read 'asterisk asterisk', and cut very long
    answers at a sentence end. Returns (text to speak, was it shortened)."""
    limit = limit or TTS_MAX_CHARS
    t = re.sub(r"```.*?```", " ", text, flags=re.S)                  # code blocks are not read aloud
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)                       # images
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)                   # [link text](url) -> link text
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)              # headings
    t = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", t, flags=re.M)       # list bullets / numbers
    t = re.sub(r"^\s*\|?[\s:|-]+\|?\s*$", "", t, flags=re.M)         # table separator rows
    t = re.sub(r"^\s*\||\|\s*$", "", t, flags=re.M)                  # table edges, then the cell separators
    t = t.replace("|", ", ")
    t = re.sub(r"[*~]+", "", t)                                      # bold / italic / strikethrough marks
    t = re.sub(r"(?<!\w)_+|_+(?!\w)", "", t)                         # _italic_ marks, but keep snake_case
    t = re.sub(r"</?[A-Za-z][^<>]{0,40}>", " ", t)                   # HTML-like tags (TTS models treat <...> as vocal tags)
    t = re.sub(r"\s*\[\d+(?:\s*,\s*\d+)*\]", "", t)                 # citation markers like [0] or [1, 2]
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    if len(t) <= limit:
        return t, False
    window = t[:limit]
    end = max(window.rfind(c) for c in ".!?。")
    if end >= limit // 2:              # a sentence ends in the second half of the window: stop right after it
        return window[:end + 1].strip(), True
    space = window.rfind(" ")          # otherwise stop at a word boundary
    return (window[:space] if space > 0 else window).strip(), True


def _pcm_rate(mime: str | None, default: int = 24000) -> int:
    m = re.search(r"rate=(\d+)", mime or "")
    return int(m.group(1)) if m else default


def as_wav(audio: bytes, rate: int = 24000) -> bytes:
    """Gemini 3.8 TTS already returns a WAV file. Older models return raw 16-bit PCM, which we wrap."""
    if audio[:4] == b"RIFF":
        return audio
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(audio)
    return buf.getvalue()


async def synthesize(text: str) -> bytes:
    try:
        if GEMINI_TTS_MODEL.startswith("gemini-3."):
            it = await client.aio.interactions.create(
                model=GEMINI_TTS_MODEL,
                input=[{"type": "user_input", "content": [{"type": "text", "text": text}]}],
                response_format={"type": "audio"},
                generation_config={"speech_config": [{"voice": GEMINI_TTS_VOICE}]})
            out = it.output_audio
            audio, rate = (base64.b64decode(out.data), _pcm_rate(out.mime_type)) if out and out.data else (b"", 24000)
        else:  # e.g. gemini-2.5-flash-preview-tts
            r = await client.aio.models.generate_content(
                model=GEMINI_TTS_MODEL, contents=text,
                config=types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=GEMINI_TTS_VOICE)))))
            blob = r.candidates[0].content.parts[0].inline_data
            audio, rate = blob.data, _pcm_rate(blob.mime_type)
    except Exception as e:
        raise gemini_error(e, "speech generation") from e
    if not audio:
        raise HTTPException(502, "The speech service returned no audio. Please try again.")
    return as_wav(audio, rate)


async def text_to_speech(user_id: str, text: str) -> tuple[bytes, bool]:
    """WAV audio for a chat answer, plus whether the text had to be shortened."""
    spoken, shortened = speakable(text)
    if not spoken:
        raise HTTPException(422, "There is nothing to read aloud.")
    key = cache.key("tts", cache.digest(GEMINI_TTS_MODEL, GEMINI_TTS_VOICE, user_id, spoken))
    hit = await cache.aget(key)
    if hit:
        return hit, shortened
    audio = await synthesize(spoken)
    if len(audio) <= MAX_CACHED_AUDIO:
        await cache.aset(key, audio, TTS_TTL)
    return audio, shortened