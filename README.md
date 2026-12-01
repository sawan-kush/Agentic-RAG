# Agentic RAG (Python backend + Next.js UI)

Ask questions about your own documents. A router, a hybrid retriever and a verifier answer from your files and cite
them. You can also type, speak, listen to answers, or talk to it hands-free.

**What is included**
- **3-agent RAG pipeline**: router (direct / metadata / search), hybrid retriever (Pinecone vectors + Postgres full-text,
  merged with RRF), and a verifier that checks every answer against its sources. Streaming answers, Gemini with a
  Groq fallback.
- **Redis caching** (new): embeddings, full verified answers, router/rewrite/verifier results, OCR text, generated
  speech and login-token checks. Optional: if Redis is off or down, everything still works, just slower.
- **Docker** (new): one `docker compose up` runs the frontend, the backend and Redis.
- **Chat history** like ChatGPT: one sidebar entry per conversation, every message saved, open any old chat,
  New chat starts a separate one, refresh keeps you in the same chat (`/app?c=<id>`).
- **Photo understanding** (new): a vision model looks at every photo you add (PNG, JPG, WEBP, HEIC) and writes a
  detailed description of what it shows: the scene, landmarks, objects, how people look, and any text. That
  description is indexed like any document, so you can ask "where was this photo taken?" about a picture with no
  words in it (for example you in front of Hawa Mahal).
- **More file types and a "+" upload window** (new): the **+** in the search bar opens an upload window for PDF, DOCX,
  TXT, MD, CSV and photos, several at a time (pick, drag in, or paste a screenshot). Scanned PDFs are read with OCR.
- **Speech to text** (new): record or upload audio, the transcript appears in the chat box.
- **Text to speech** (new): a **Listen** button on every answer.
- **Voice mode, speech to speech** (new): a live spoken conversation (Gemini Live API) that answers from your
  documents and is saved in your chat history.
- **Optional tools** (new, all off by default, all free): a **SQL tool** (ask questions about your Supabase tables, read-only,
  row-level security), a **Python sandbox** (calculus, statistics, data analysis and charts in a hardened Docker container) and
  **web search / scraping / crawling** (no API keys; pages can be added to your knowledge base with their source URLs).
  They never run on a normal chat turn. See `docs/TOOLS.md`.

## Run with Docker (frontend + backend + Redis)
Needs Docker Desktop. One file, `.env` in the project root, configures all three containers.

    Copy-Item .env.example .env          # then fill in the keys (comments inside explain each one)
    docker compose up -d --build         # builds both images and starts redis + backend + frontend
    docker compose run --rm --no-deps backend python create_index.py    # once: creates the Pinecone index
    # app -> http://localhost:3000     API docs -> http://localhost:8000/docs

Day to day:

    docker compose ps                         # status + health of each container
    docker compose logs -f backend            # live backend log (look for "[cache] Redis: up")
    docker compose restart backend            # after editing .env (backend values only)
    docker compose build frontend; docker compose up -d   # after editing NEXT_PUBLIC_* in .env
    docker compose up -d --build backend      # after changing backend code or requirements.txt
    docker compose down                       # stop everything (the Redis cache volume is kept)
    docker compose down -v                    # stop AND delete the Redis cache
    docker compose exec redis redis-cli FLUSHALL           # empty the cache only (always safe)
    docker compose exec redis redis-cli --scan --pattern "rag:*"   # see what is cached

## Run without Docker (Windows PowerShell)
Backend:

    cd backend
    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    pip install -r requirements.txt
    Copy-Item .env.example .env          # then fill in the keys
    python create_index.py               # once: creates the Pinecone index
    uvicorn app.main:app --reload        # -> http://localhost:8000/docs   (FastAPI's own API docs)

Frontend:

    cd frontend
    npm install
    Copy-Item .env.example .env.local    # then fill in the keys
    npm run dev                          # -> http://localhost:3000

To use Redis here too: `docker compose up -d redis`, then put `REDIS_URL=redis://127.0.0.1:6379/0` in
`backend/.env` (use `127.0.0.1`, not `localhost`: on Windows `localhost` can time out) and restart uvicorn.
Leave `REDIS_URL` empty to run without a cache.

## One-time setup in the dashboards
1. Supabase -> SQL editor: run `supabase/schema.sql`, then `supabase/schema_v2_additions.sql` (keyword search), then
   `supabase/chat_history.sql` (chat tables; safe to run again, it also repairs old tables and removes empty chats).
2. Supabase -> Authentication -> Providers: enable Google (and Email).
3. Supabase -> Authentication -> URL Configuration:
   - Site URL: http://localhost:3000   (your deployed URL later)
   - Redirect URLs: add http://localhost:3000/auth/reset and http://localhost:3000/app
     (add the same two paths for your deployed domain when you deploy)

## Redis cache
Everything is keyed with `rag:v1:` and Redis is never the source of truth, so flushing it is always safe.

| What | Lives | Notes |
|---|---|---|
| Embeddings | 30 days | the same text is never embedded twice; a retried upload reuses finished chunks |
| Chat answers | 1 hour | per user + question + chat context + document library + models; only verified answers |
| Router / rewrite / verifier results | 1 hour | an identical prompt gives an identical answer at temperature 0 |
| Photo descriptions and OCR text | 7 days | keyed by file content, so re-uploading after a failure is free |
| Generated speech | 1 day | per user; audio longer than about a minute (3 MB) is not cached |
| Login-token checks | 60 s | saves a Supabase call per request; `AUTH_CACHE_TTL=0` turns it off |

Uploading or deleting a document changes the user's "documents version", so older cached answers stop matching.
The cache lives in the `redis_data` Docker volume (memory cap `REDIS_MAXMEMORY`, default 256mb, least-recently-used
entries are dropped first). If Redis is down the backend logs it once, keeps working, and reconnects by itself.
`GET /health` shows `"redis": "up" | "down" | "disabled"`.

## Optional tools (SQL, Python sandbox, web)
Off by default and independent of each other. Turn one on in `.env`, nothing else changes for normal chat (same single router call, same
streaming). Full guide, security model and settings: **`docs/TOOLS.md`**.

| Want | Set in `.env` | Also |
|---|---|---|
| Ask questions about your database | `ENABLE_SQL_TOOL=true`, `SQL_ALLOWED_TABLES=documents,conversations` | run `supabase/tools.sql` once |
| Maths, data analysis, charts | `ENABLE_PYTHON_TOOL=true`, `SANDBOX_TOKEN=<secret>` | `docker compose --profile sandbox up -d --build` |
| Current information from the web | `ENABLE_WEB_SEARCH=true` | nothing (add `--profile search` for a self-hosted SearXNG) |
| Read / crawl / import web pages | `ENABLE_WEB_SCRAPE=true` | nothing; the **+** window gets an "Import a web page" box |

After pulling this update: `pip install -U -r requirements.txt` (adds sqlglot, aiohttp, trafilatura, ddgs) or `docker compose up -d --build`.

## Voice, speech and image features
All of these use the **same `GEMINI_API_KEY`** and the existing `google-genai` SDK. No other AI provider is added.
Each model can be changed in `.env`:

| Feature | Variable | Default |
|---|---|---|
| Photo understanding (vision) | `GEMINI_VISION_MODEL` | `gemini-3.5-flash-lite` |
| OCR (scanned PDFs) | `GEMINI_OCR_MODEL` | `gemini-3.5-flash-lite` |
| Speech to text | `GEMINI_STT_MODEL` | `gemini-3.5-transcribe` |
| Text to speech | `GEMINI_TTS_MODEL`, `GEMINI_TTS_VOICE` | `gemini-3.8-flash-lite-tts`, `Kore` |
| Voice mode (Live API) | `GEMINI_LIVE_MODEL`, `GEMINI_LIVE_VOICE` | `gemini-3.8-live`, `Kore` |

Chat itself still uses `GEMINI_MODEL` with the Groq fallback, unchanged.

- **Photo understanding**: when you add a PNG, JPG, WEBP or HEIC photo, `GEMINI_VISION_MODEL` writes a structured
  description (summary, scene, landmarks and places, objects, people's appearance, any text, composition). The
  description is chunked, embedded and indexed exactly like a document, so retrieval, answering and the verifier all
  work from it, and sources cite the photo. The router treats questions about a picture as document questions, and the
  answering step is told that some context is a description of a photo. People are described but never named from
  their face. Photos with no text at all work. The original is stored privately and the knowledge base shows the
  picture next to what the AI sees (HEIC can't be previewed by most browsers, but is analyzed fine). A photo can
  only answer what the description captured; for sharper recognition of places and details use a stronger model
  (for example `GEMINI_VISION_MODEL=gemini-3.8-flash`).
- **Documents and scans**: PDF, DOCX (paragraphs and tables, in order), TXT, MD and CSV are read as text; a PDF with no
  text layer is read with OCR (`GEMINI_OCR_MODEL`). Same 10 MB limit and 20 documents per account for everything, and
  every file stays yours (stored privately, only you can open it). Image types are checked from the file's bytes, and
  DOCX files are checked against "zip bombs". Pictures inside Word files are not analyzed, and a very long scan may be
  only partly read (model output limit).
- **Speech to text**: the microphone button records in the browser as 16 kHz WAV, `POST /stt` transcribes it and the
  words appear in the chat box to edit or send. The audio-file button accepts WAV, MP3, M4A, AAC, OGG, FLAC and WebM
  (10 MB max). Models other than `gemini-3.5-transcribe` also work through a generic prompt.
- **Text to speech**: the **Listen** button calls `POST /tts`. Markdown is stripped first, answers longer than
  `TTS_MAX_CHARS` (3000) are read up to a sentence end, and one answer plays at a time. Older preview TTS models
  (for example `gemini-2.5-flash-preview-tts`) still work.
- **Voice mode**: the sound-wave button opens a full-screen call. The browser streams the microphone to
  `WS /voice`; the backend relays it to the Gemini Live API (your API key never reaches the browser) and sends the
  spoken reply back. For questions about your files Gemini calls a tool that runs the **normal RAG pipeline**
  (router, retriever, verifier, Redis cache), so spoken answers are grounded and cited. You can interrupt it, mute
  the microphone, and each turn is saved to your chat history. Sessions are limited to `VOICE_MAX_SECONDS` (600).
  Set `VOICE_USE_DOCUMENTS=false` for plain conversation.

Requirements and limits:
- The browser needs microphone permission, and a secure origin (`http://localhost` or `https://`). Without it the
  voice buttons are hidden and typing works as before.
- These models run on your Gemini quota. Free tiers are small, so you may see "busy, try again in a minute".
- Google changes its model lineup often. If a feature says its model isn't available for your key, change that
  variable. Note that `GEMINI_MODEL`'s default (`gemini-2.5-flash-lite`) is access-limited for new Google accounts;
  if chat itself fails with a model error, set `GEMINI_MODEL=gemini-3.5-flash-lite`.
- `google-genai` is pinned to `>=2.25.0,<3` (the new TTS and transcription models need 2.25+, and
  `llama-index-embeddings-google-genai` needs `<3`). After pulling, run `pip install -U -r requirements.txt`.
- Behind a reverse proxy, allow WebSocket upgrades for `/voice`.

## Where things live
Backend:
- app/main.py            FastAPI routes: /chat (streams), /ingest, /documents/{id} (DELETE), /conversations (+ /{id}),
                         /stt, /tts, /voice (WebSocket), /health, and the JWT check
- app/pipeline.py        runs the 3 agents (with the Redis answer cache); yields trace / token / replace / verified / done
- app/agents/router.py   Agent 1: direct | sql | vector (sees the last few chat messages)
- app/agents/retriever.py Agent 2: sub-queries, then HYBRID search (Pinecone + Postgres full-text, merged with RRF)
- app/agents/verifier.py Agent 3: grounding check
- app/ingestion.py       upload checks -> text (DOCX/PDF/TXT/CSV; photos described by vision, scans by OCR) -> chunks ->
                         embeddings -> Pinecone + Postgres
- app/multimodal.py      Gemini photo understanding, OCR, speech-to-text and text-to-speech
- app/voice.py           voice mode: the Gemini Live API bridge
- app/conversations.py   saved chats (conversations + messages tables)
- app/cache.py           Redis helpers (optional, fail-open)
- app/cached_embedding.py wraps the embedding model so identical text is never embedded twice
- app/config.py          clients, model names, FallbackLLM (Gemini -> Groq, both streaming)
- app/tools/             the optional tools (nothing here runs unless its ENABLE_* flag is on):
    settings.py (flags, limits) · routing.py (router menu) · orchestrator.py (parallel tools + final answer) ·
    sql_guard.py + sql_tool.py (text-to-SQL) · python_tool.py (code generation + sandbox client) ·
    safe_http.py + web_tool.py (SSRF-safe fetch, search, scrape, crawl, indexing) · artifacts.py · routes.py
- sandbox/               the Python sandbox container (Dockerfile + runner.py), searxng/ optional search engine
- supabase/tools.sql     one-time SQL for the SQL tool and web-page source addresses
- docs/TOOLS.md          setup, security model and settings of the optional tools

Frontend (UI only: logs in with Supabase and calls the API through frontend/lib/api.ts):
- lib/files.ts           which file types and sizes can be added (shared by the "+" window and the knowledge base)
- components/upload-dialog.tsx the "+" window: several files at once, drag and drop, paste, per-file status
- lib/audio.ts           microphone capture, resampling, WAV encoding, speech playback
- lib/speech.ts          the Listen button's audio playback
- lib/voice.ts           voice mode client (WebSocket protocol)
- components/voice-mode.tsx the full-screen voice conversation
- components/chat-input.tsx the chat box: microphone, audio-file, voice-mode and "+" add-files buttons
- components/artifact-view.tsx charts and files from the Python tool (fetched through the authenticated API)

## Tests (no API keys needed)
    cd backend
    pip install -r requirements-dev.txt
    python -m pytest -v
    $env:TEST_REDIS_URL="redis://127.0.0.1:6379/15"; python -m pytest -v   # same tests against the real Redis container

`tests/test_tools.py` covers the optional tools, including the real sandbox process and a local crawl.
`python tests/bench_latency.py --help` compares normal-chat latency before and after the tools.
They fake Gemini, Supabase and Pinecone, so they check our logic (what we send, how we handle replies, limits,
ownership, caching), not Google's servers. Do one real run with your key to confirm your key can use the models:
upload a photo, press the microphone, press Listen, and try voice mode.

## Troubleshooting
- `[cache] Redis unavailable (TimeoutError)`: use `REDIS_URL=redis://127.0.0.1:6379/0`, make sure
  `docker compose up -d redis` is running, then restart uvicorn.
- "The ... model isn't available": change the matching `GEMINI_*_MODEL` variable (see the table above).
- Voice mode says the microphone is blocked: allow it in the browser's address bar, then press Try again.
- Voice mode closes right after opening: open the app at exactly the address in `FRONTEND_URL`
  (`http://localhost:3000`, not `127.0.0.1`). The voice WebSocket only accepts that origin, like CORS does.
- Chat history shows empty chats or "null value in column sources": run `supabase/chat_history.sql`.
- "The AI couldn't describe this image": Gemini refused it (safety filters) or the file is damaged. Try another photo,
  or a different `GEMINI_VISION_MODEL`. A photo answers only what is visible in it.
- After pulling this update run `pip install -U -r requirements.txt` (it adds `python-docx`), or rebuild with
  `docker compose up -d --build`.