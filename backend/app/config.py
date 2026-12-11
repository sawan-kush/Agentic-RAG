import os, time
from dataclasses import dataclass
from dotenv import load_dotenv
from supabase import create_client
from pinecone import Pinecone
from google import genai
from google.genai import types
from groq import AsyncGroq
from llama_index.core import Settings
from llama_index.embeddings.google_genai import GoogleGenAIEmbedding
from llama_index.vector_stores.pinecone import PineconeVectorStore
from app.cached_embedding import CachedEmbedding
from app.quota_retry import is_transient_google_error, retry_after_seconds

load_dotenv()  # must run before the clients below read the environment

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GROQ_MODEL = (
    os.getenv("GROQ_MODEL", "").strip()
    or "openai/gpt-oss-120b"
)

print(f"[llm-config] Gemini model: {GEMINI_MODEL}")
print(f"[llm-config] Groq fallback model: {GROQ_MODEL}")
EMBED_MODEL = os.getenv("EMBED_MODEL", "gemini-embedding-001")
EMBED_DIM = 1536  # must match the Pinecone index dimension
# Part of every Redis cache key, so changing a model in .env can never serve answers made by the old one.
MODEL_SALT = f"{GEMINI_MODEL}|{GROQ_MODEL}|{EMBED_MODEL}|{EMBED_DIM}"

# ---- Multimodal models. All use the same GEMINI_API_KEY; each can be changed in .env. ----
# (`or` instead of a getenv default, so an empty `GEMINI_OCR_MODEL=` line falls back to the default too.)
GEMINI_OCR_MODEL = os.getenv("GEMINI_OCR_MODEL") or "gemini-3.5-flash-lite"       # scanned PDFs -> text
GEMINI_VISION_MODEL = os.getenv("GEMINI_VISION_MODEL") or "gemini-3.5-flash-lite"  # photos / images -> a searchable description
GEMINI_STT_MODEL = os.getenv("GEMINI_STT_MODEL") or "gemini-3.5-transcribe"       # speech -> text
GEMINI_TTS_MODEL = os.getenv("GEMINI_TTS_MODEL") or "gemini-3.8-flash-lite-tts"   # text -> speech ("Listen" button)
GEMINI_TTS_VOICE = os.getenv("GEMINI_TTS_VOICE") or "Kore"
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL") or "gemini-3.8-live"           # voice mode (speech <-> speech)
GEMINI_LIVE_VOICE = os.getenv("GEMINI_LIVE_VOICE") or "Kore"

# ---- Embeddings: Gemini only (Groq has no embedding models, and vectors from
# different models can't be mixed in one index, so there is no fallback here) ----
# CachedEmbedding keeps vectors in Redis (a no-op when REDIS_URL is empty), so no text is embedded twice.
Settings.embed_model = CachedEmbedding(
    GoogleGenAIEmbedding(
        model_name=EMBED_MODEL,
        api_key=os.environ["GEMINI_API_KEY"],
        embedding_config=types.EmbedContentConfig(output_dimensionality=EMBED_DIM),
    ),
    namespace=f"{EMBED_MODEL}:{EMBED_DIM}",
)
Settings.llm = None  # we call our own LLM below; stops LlamaIndex defaulting to OpenAI


# ---- Chat LLM: Gemini first, Groq if Gemini fails (rate limit, outage, etc.) ----
@dataclass
class Reply:
    text: str


GEMINI_COOLDOWN_DEFAULT = 60.0   # seconds to skip Gemini after a quota / outage error that gave no retry delay
GEMINI_COOLDOWN_MAX = 300.0


class FallbackLLM:
    def __init__(self):
        self.gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        self.groq = AsyncGroq(api_key=os.environ["GROQ_API_KEY"])
        self._gemini_down_until = 0.0  # monotonic time; Gemini is not even tried before this (circuit breaker)

    def _gemini_available(self) -> bool:
        return time.monotonic() >= self._gemini_down_until

    def _gemini_failed(self, e: Exception) -> None:
        """Quota / outage errors open the breaker: the next calls go straight to Groq instead of each paying for a
        doomed Gemini request first (~150-300 ms per call). Other errors (bad request, empty reply) do not."""
        if is_transient_google_error(e):
            wait = retry_after_seconds(e)
            wait = GEMINI_COOLDOWN_DEFAULT if wait is None else min(max(wait, 5.0), GEMINI_COOLDOWN_MAX)
            if self._gemini_available():
                print(f"[llm] Gemini is rate limited / unavailable: using Groq directly for the next {wait:.0f}s")
            self._gemini_down_until = time.monotonic() + wait

    async def acomplete(self, prompt: str) -> Reply:
        """Non-streaming call. Used for the router, rewriter and verifier (we need the whole JSON)."""
        try:
            if not self._gemini_available():
                raise RuntimeError("Gemini skipped (cooling down after a quota error)")
            r = await self.gemini.aio.models.generate_content(
                model=GEMINI_MODEL, contents=prompt,
                config=types.GenerateContentConfig(temperature=0))
            if not r.text:
                raise ValueError("empty Gemini response")
            return Reply(r.text)
        except Exception as e:
            if self._gemini_available():  # a real Gemini failure (not the skip above)
                print(f"[llm] Gemini failed ({type(e).__name__}: {str(e)[:300]}), falling back to Groq")
                self._gemini_failed(e)
            r = await self.groq.chat.completions.create(
                model=GROQ_MODEL, temperature=0,
                messages=[{"role": "user", "content": prompt}])
            return Reply(r.choices[0].message.content)

    async def astream(self, prompt: str):
        """Streaming call. An async generator that yields pairs:
             ("token", "some text")  -> a piece of the answer
             ("reset", "")           -> Gemini died halfway, so the text shown so far must be
                                        thrown away because Groq is starting the answer again
        """
        sent_any = False  # did Gemini already give the user some text?
        try:
            if not self._gemini_available():
                raise RuntimeError("Gemini skipped (cooling down after a quota error)")
            # generate_content_stream is a coroutine that returns an async iterator,
            # so we `await` it first and then loop with `async for`.
            stream = await self.gemini.aio.models.generate_content_stream(
                model=GEMINI_MODEL, contents=prompt,
                config=types.GenerateContentConfig(temperature=0))
            async for chunk in stream:
                if chunk.text:  # some chunks carry no text (e.g. only metadata)
                    sent_any = True
                    yield ("token", chunk.text)
            if not sent_any:
                raise ValueError("empty Gemini response")
            return  # Gemini finished normally
        except Exception as e:
            if self._gemini_available():  # a real Gemini failure (not the skip above)
                print(f"[llm] Gemini stream failed ({type(e).__name__}: {str(e)[:300]}), falling back to Groq")
                self._gemini_failed(e)
            if sent_any:
                yield ("reset", "")  # tell the caller to clear the partial answer

        # ---- Fallback: stream from Groq instead ----
        stream = await self.groq.chat.completions.create(
            model=GROQ_MODEL, temperature=0, stream=True,
            messages=[{"role": "user", "content": prompt}])
        async for chunk in stream:
            delta = chunk.choices[0].delta.content if chunk.choices else None
            if delta:
                yield ("token", delta)


llm = FallbackLLM()

# Service-role client: bypasses RLS, so we ALWAYS filter by the verified user id ourselves.
supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])

pinecone_index = Pinecone(api_key=os.environ["PINECONE_API_KEY"]).Index(os.environ["PINECONE_INDEX"])
vector_store = PineconeVectorStore(pinecone_index=pinecone_index)