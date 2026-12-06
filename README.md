<div align="center">

# Cognix

### An Agentic RAG system orchestrated by LangGraph

Ask questions about your own documents and photos. Cognix routes each query to the right path (documents, database, Python sandbox, web), verifies answers against their sources, and streams the result with citations.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-1.x-1C3C3C)
![LlamaIndex](https://img.shields.io/badge/LlamaIndex-core-8A2BE2)
![Gemini](https://img.shields.io/badge/Google%20Gemini-4285F4?logo=googlegemini&logoColor=white)
![Groq](https://img.shields.io/badge/Groq-fallback-F55036)
![Pinecone](https://img.shields.io/badge/Pinecone-vector%20DB-000000)
![Supabase](https://img.shields.io/badge/Supabase-Postgres%20%2B%20Auth-3FCF8E?logo=supabase&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7.4-DC382D?logo=redis&logoColor=white)
![Next.js](https://img.shields.io/badge/Next.js-15-000000?logo=nextdotjs&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?logo=typescript&logoColor=white)
![Tailwind CSS](https://img.shields.io/badge/Tailwind%20CSS-3-06B6D4?logo=tailwindcss&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)

</div>

---

## Table of Contents

1. [Overview](#overview)
2. [Key Features](#key-features)
3. [Technology Stack](#technology-stack)
4. [Agentic Architecture](#agentic-architecture)
5. [Python Sandbox](#python-sandbox)
6. [Other Tools](#other-tools)
7. [System Architecture Diagram](#system-architecture-diagram)
8. [Project Structure](#project-structure)
9. [Installation and Setup](#installation-and-setup)
10. [Configuration Reference](#configuration-reference)
11. [API Endpoints](#api-endpoints)
12. [Example Queries](#example-queries)
13. [Testing](#testing)
14. [Known Limitations](#known-limitations)
15. [Future Improvements](#future-improvements)
16. [Contributing](#contributing)
17. [License](#license)

---

## Overview

Cognix is a full-stack Agentic RAG application. Users sign in, upload documents and photos into a private knowledge base, and chat with it. Every message passes through a LangGraph state machine that decides which steps run: a cached answer, a direct reply, document retrieval with verification, or one or more optional tools (SQL, Python sandbox, web search, web scraping).

Design principles taken from the implementation:

- **Documents first.** For anything that is not chit-chat, the user's own documents are searched before general knowledge is used.
- **Grounded answers.** A verifier agent checks each document-based answer against the retrieved text and triggers one wider retry if it is not supported.
- **Opt-in tools.** SQL, Python, web search and web scraping are all off by default and independently switchable. With every tool off, the router prompt is identical to the document-only prompt.
- **Fail-open infrastructure.** Redis is optional. If it is off or down, the app keeps working without caching.
- **Per-user isolation.** Every query is filtered by the user id taken from the verified Supabase JWT, and files and charts are only served to their owner.

---

## Key Features

### Retrieval and answering

| Feature | Description |
|---|---|
| Document-based RAG | Upload PDF, DOCX, TXT, MD, CSV and images. Files are chunked (512 tokens, 64 overlap), embedded and indexed. |
| Hybrid retrieval | Pinecone dense search plus Postgres full-text search, merged with Reciprocal Rank Fusion (`k = 60`). |
| Query rewriting | The question is rewritten into up to 3 standalone search queries, using recent chat history for follow-ups. |
| Verification | A verifier agent checks every factual claim against the retrieved context. An ungrounded first attempt triggers one retry with a wider search (top-k 12). |
| Streaming | Answers stream as newline-delimited JSON events (trace, token, replace, verified, done). |
| LLM fallback | Gemini is the primary model. If it fails, the request falls back to Groq (streaming and non-streaming). |
| Citations | Sources are returned with each answer; web and SQL results carry numbered citations. |

### Agentic orchestration

| Feature | Description |
|---|---|
| LangGraph orchestration | 19 nodes with conditional edges decide the path for each message. |
| Intelligent query routing | One cached LLM routing call, a regex backstop for obvious tool needs, and a documents-first override. |
| Dynamic tool selection | The router only offers tools that are enabled, and picks one only when the question needs it. |
| Parallel tool execution | Vector, database, web and scrape tools run in parallel (stage 1). |
| Multi-step execution | Python runs after stage 1 so it can use SQL rows (as `data.csv`) and web facts; one streamed answer is written from all results. |
| Self-repair | A failed SQL query or Python script is shown to the model once with the error so it can repair it. |
| Conversation history | Chats are saved in Supabase, listed in a sidebar, and the last 6 messages feed follow-up resolution. |

### Multimodal and voice

| Feature | Description |
|---|---|
| Photo understanding | A Gemini vision model writes a searchable description of each photo, which is indexed like any document. |
| OCR | Scanned PDFs (no text layer) are read with a Gemini OCR model. |
| Speech to text | Microphone recording or audio-file upload via `POST /stt`. |
| Text to speech | A Listen button on answers via `POST /tts`. |
| Voice mode | Live speech-to-speech through the Gemini Live API over `WS /voice`; questions about files run through the normal RAG pipeline. |

### Platform

| Feature | Description |
|---|---|
| Redis caching | Embeddings, answers, router/rewrite/verifier results, OCR text, speech and token checks. Optional and fail-open. |
| Authentication | Supabase Auth (Google and email); the backend verifies the JWT on every request. |
| Web page import | Import a URL or crawl a site into the knowledge base from the upload dialog (when web scraping is enabled). |
| Artifacts | Charts and files produced by the Python tool are stored per user and shown under the answer. |
| LangGraph Studio | A development-only entry point to inspect graph runs, state and per-node timings. |
| Containerised | One `docker compose` file runs frontend, backend, Redis, and the optional sandbox and SearXNG services. |

---

## Technology Stack

| Layer | Technology |
|---|---|
| Language | Python 3.12 (backend, sandbox), TypeScript (frontend) |
| Orchestration | LangGraph (`langgraph>=1.0,<2`), used in-process with no checkpointer |
| Retrieval framework | LlamaIndex (`llama-index-core`, Google GenAI embeddings, Pinecone vector store). LangChain is **not** used. |
| Chat LLM | Google Gemini via `google-genai`, with Groq (`groq`) as fallback |
| Embeddings | `gemini-embedding-001` at 1536 dimensions (Gemini only, no fallback) |
| Vector database | Pinecone (serverless index, cosine, dimension 1536) |
| Relational database and auth | Supabase (Postgres, Auth, private Storage bucket, row-level security) |
| Cache | Redis 7.4 (`redis>=5.0.1`) |
| API | FastAPI, Uvicorn, WebSocket for voice |
| Document parsing | `pypdf`, `python-docx` |
| SQL safety | `sqlglot` |
| Web tools | `aiohttp`, `trafilatura`, `lxml`, `ddgs`, optional SearXNG |
| Sandbox libraries | NumPy, SciPy, SymPy, pandas, Matplotlib |
| Frontend | Next.js 15, React 19, Tailwind CSS 3, Framer Motion, Lucide, `@supabase/ssr` |
| Infrastructure | Docker, Docker Compose |
| Testing | pytest, fakeredis, httpx |

**Model defaults (from `backend/app/config.py`):**

| Purpose | Variable | Default in code |
|---|---|---|
| Chat | `GEMINI_MODEL` | `gemini-3.5-flash-lite` |
| Fallback chat | `GROQ_MODEL` | `openai/gpt-oss-120b` |
| Embeddings | `EMBED_MODEL` | `gemini-embedding-001` |
| Vision | `GEMINI_VISION_MODEL` | `gemini-3.5-flash-lite` |
| OCR | `GEMINI_OCR_MODEL` | `gemini-3.5-flash-lite` |
| Speech to text | `GEMINI_STT_MODEL` | `gemini-3.5-transcribe` |
| Text to speech | `GEMINI_TTS_MODEL`, `GEMINI_TTS_VOICE` | `gemini-3.8-flash-lite-tts`, `Kore` |
| Voice mode | `GEMINI_LIVE_MODEL`, `GEMINI_LIVE_VOICE` | `gemini-3.8-live`, `Kore` |

> `backend/.env.example` and the root `.env.example` list different example values for `GEMINI_MODEL` and `GROQ_MODEL` than the code defaults above. Set them explicitly in your `.env` to the models your keys can access.

---

## Agentic Architecture

Cognix compiles a LangGraph `StateGraph` named `cognix` (`backend/app/graph/builder.py`). It runs in-process inside the FastAPI container. There is no extra server and no checkpointer, because conversation history already lives in Supabase and is passed in on each call.

### Orchestration

`main.py` and the voice bridge call `run_pipeline()`, which streams events produced by the graph. The graph's shared state (`CognixState`) holds the query, user id, history, router plan, selected tools, rewritten sub-queries, retrieved chunks, tool results, verification result, errors and per-node timings.

### Nodes

| Node | Responsibility |
|---|---|
| `prepare_input` | Normalises history |
| `cache_lookup` | Redis answer cache lookup |
| `route_query` | Router agent: LLM decision, regex backstop, documents-first override |
| `sql_denied` | Fails closed if business SQL is not authorised for the user |
| `direct_answer` | Chit-chat and questions about the assistant; can escalate to web with a `[[NEED_WEB]]` marker |
| `metadata_sql` | Questions about document metadata (counts, names, dates, sizes) |
| `rewrite_query` | Produces up to 3 standalone search queries |
| `retrieve_docs` | Hybrid search: Pinecone plus Postgres full-text, merged with RRF |
| `generate_answer` | Streams the draft answer from retrieved context |
| `verify_answer` | Verifier agent: grounding check |
| `widen_search` | One retry with a wider search when the answer is ungrounded |
| `tool_vector`, `tool_database`, `tool_web`, `tool_scrape` | Stage 1 tools, run in parallel |
| `join_tools` | Barrier before the Python stage |
| `tool_python` | Stage 2: writes and runs a script in the sandbox |
| `tool_generate` | One streamed answer written from all tool results |
| `finalize` | Stores cacheable answers in Redis, then sends `done` |

### Routing and dynamic tool selection

The router (`app/agents/router.py`) is a single cached LLM call that returns a route:

| Route | Meaning |
|---|---|
| `direct` | Greetings, thanks, questions about the assistant |
| `sql` | Questions about document metadata |
| `vector` | Everything else (documents are searched first, even for general knowledge) |
| `database`, `python`, `web`, `scrape` | Offered only when the matching tool is enabled |

Additional rules (`app/tools/routing.py`):

- The router can return `"tools": [...]` when several sources are needed together (for example `["database", "vector"]`).
- A regex backstop (`hint()`) adds an enabled tool when a question clearly needs it (for example arithmetic or "plot" for Python, business words plus a time reference for SQL).
- URLs in the message (up to 3) are extracted for the scrape tool.
- With all tools disabled, the router prompt is the original three-route prompt.

### Execution paths

1. **Cache hit:** `cache_lookup` goes straight to `finalize`.
2. **Chit-chat:** `direct_answer` streams immediately; if the model emits `[[NEED_WEB]]` and web search is on, `tool_web` runs.
3. **Documents:** `rewrite_query`, `retrieve_docs`, `generate_answer`, `verify_answer`. An ungrounded first attempt loops through `widen_search` back to `retrieve_docs` once.
4. **Tools:** stage 1 tools run in parallel, then `join_tools`, then `tool_python` if needed, then `tool_generate`.

### Observability

`errors` and `timings` (`{node, ms}`) are part of the graph output. The LangGraph Studio entry point (`backend/studio/`) lets you inspect the graph, state after every step and the slowest node. LangSmith tracing is off unless `LANGSMITH_TRACING=true` is set; traces contain document text, so keep it off for private data.

---

## Python Sandbox

The Python tool handles exact mathematics (derivatives, integrals, ODEs), statistics, data analysis and charts. The model writes a script, a static screen runs in the backend, and the script executes in a separate hardened container. The answer is written from the real printed output.

```mermaid
sequenceDiagram
    participant G as tool_python node
    participant L as LLM
    participant B as Backend (AST screen)
    participant S as Sandbox container
    G->>L: Write a script for the question (plus data.csv if SQL rows exist)
    L-->>G: Python code
    G->>B: check_code (advisory static screen)
    B->>S: POST /run (Bearer token, code, files, timeout)
    S-->>B: stdout, stderr, files (png, csv, ...)
    alt run failed
        B->>L: Repair once with the error (PYTHON_MAX_REPAIRS)
        L-->>B: Fixed code
        B->>S: POST /run
    end
    B-->>G: Real output and artifacts
```

**Pre-installed libraries:** NumPy, SciPy, SymPy, pandas, Matplotlib. They are imported once at container start and every run is a fork, so a run starts in milliseconds.

**Isolation layers:**

| Layer | Controls |
|---|---|
| Container (`docker-compose.yml`) | Internal-only Docker network (no internet, no route to Redis or databases), read-only root filesystem, tmpfs work areas, all capabilities dropped except SETUID/SETGID/CHOWN, `no-new-privileges`, memory, CPU and PID limits, no swap, no published port, shared-secret token |
| Per run (`sandbox/runner.py`) | Fresh forked process, random unprivileged uid owning only its empty work folder, privileges dropped permanently, CPU/memory/file-size/open-files/process limits, wall-clock timeout with process-group SIGKILL, scrubbed environment, inherited file descriptors closed |
| Audit hook | Cannot be removed once installed. Refuses sockets and DNS, process spawning, `ctypes` loading, `setrlimit`, reading `/proc/*/environ`, and writes outside the run's folder |
| Results | Returned through a pipe. File types are restricted (png, jpg, svg, csv, txt, json, md, pdf), with count and size caps; images are validated |
| Serving files | `GET /artifacts/{id}` only for the owner, strict id format, `nosniff`, restrictive CSP, non-image types sent as downloads |

Limits enforced by the runner include a default 20 s timeout (maximum 60 s), 100,000 characters of code, up to 6 input files and 8 output files.

> This is container-grade isolation, not a virtual machine. For shared or public deployments, consider a stronger runtime such as gVisor or Firecracker.

---

## Other Tools

All tools are disabled by default and independent of each other. Details and the security model are in [`docs/TOOLS.md`](docs/TOOLS.md).

| Tool | Switch | What it does | Requirements |
|---|---|---|---|
| Document retrieval | always on | Hybrid Pinecone and Postgres search with RRF, over the user's completed documents | Pinecone index, Supabase tables |
| SQL | `ENABLE_SQL_TOOL` + `SQL_ALLOWED_TABLES` | Text-to-SQL over allow-listed Supabase tables | Run `supabase/tools.sql`; set `SQL_TOOL_ALLOWED_USER_IDS` |
| Python | `ENABLE_PYTHON_TOOL` + `SANDBOX_TOKEN` | Maths, data analysis, charts | Sandbox container (`--profile sandbox`) |
| Web search | `ENABLE_WEB_SEARCH` | Current information with numbered citations | None (DuckDuckGo via `ddgs`); SearXNG optional |
| Web scrape | `ENABLE_WEB_SCRAPE` | Read a URL, crawl a site, index pages into the knowledge base | None |

### SQL tool

- The model sees only tables in `SQL_ALLOWED_TABLES` that the read-only role is granted, with only granted columns (schema from the `rag_get_schema` database function). Tables without row-level security are hidden unless `SQL_ALLOW_TABLES_WITHOUT_RLS=true`.
- **Parser validation** (`sql_guard.py`, sqlglot): one statement, SELECT only, allow-listed `public` tables, unknown functions rejected, enforced `LIMIT`. The SQL that runs is regenerated from the parsed tree, not the model's raw text.
- **Database role:** `rag_run_select` runs the query as the `rag_reader` role in a read-only transaction with the caller's id set, so existing "own rows" row-level security policies apply. These functions are callable only with the service-role key.
- **Authorisation:** business SQL requires the user id to be in `SQL_TOOL_ALLOWED_USER_IDS`. An empty list means nobody is authorised, and the check happens before any tool runs.
- A rejected or failing query is shown to the model once for repair.

### Web search

`ddgs` (DuckDuckGo) by default, with optional self-hosted SearXNG (`WEB_SEARCH_PROVIDERS=searxng,ddgs`). The top `WEB_FETCH_TOP` (3) results are fetched in parallel, falling back to the snippet on failure. Answers cite sources as `[1]`, `[2]`, and so on.

### Web scraping and crawling

- Clean main-text extraction with `trafilatura`; PDFs by URL are read with the upload reader.
- Crawling is breadth-first, same host only, respects `robots.txt` and its crawl-delay, with hard caps (`CRAWL_MAX_PAGES` up to 30, depth up to 3).
- Pages can be indexed through the normal `ingest()` path. A crawl becomes one document, with a `[Source: <url>]` line roughly every 1200 characters.
- **SSRF protection** (`safe_http.py`): every URL and redirect hop is validated (http/https only, restricted ports, no private, loopback, link-local or multicast addresses, validated DNS resolution). Page text is passed to the model as untrusted data.

### Document retrieval and ingestion

`app/ingestion.py` validates uploads (10 MB per file, 20 active documents per account, file type checked from bytes for images, DOCX zip-bomb check), extracts text, chunks it, embeds it, and writes to Pinecone and Postgres. Only documents with `ingestion_status = completed` are eligible for retrieval.

---

## System Architecture Diagram

```mermaid
flowchart TD
    subgraph Client["Frontend - Next.js 15 / React 19"]
        UI["Chat UI, Knowledge Base,<br/>Upload dialog, Voice mode"]
    end

    subgraph API["Backend - FastAPI"]
        AUTH["JWT verification<br/>(Supabase Auth)"]
        CHAT["POST /chat<br/>(NDJSON stream)"]
        OTHER["/ingest, /conversations,<br/>/stt, /tts, WS /voice,<br/>/tools, /web/*, /artifacts/*"]
    end

    subgraph Graph["LangGraph: cognix"]
        PREP["prepare_input"] --> CACHE{"cache_lookup"}
        CACHE -- hit --> FIN["finalize"]
        CACHE -- miss --> ROUTE{"route_query<br/>(LLM + regex backstop)"}

        ROUTE -- direct --> DIRECT["direct_answer"]
        DIRECT -- "[[NEED_WEB]]" --> TWEB
        DIRECT --> FIN
        ROUTE -- sql metadata --> META["metadata_sql"] --> FIN
        ROUTE -- SQL not authorised --> DENY["sql_denied"] --> FIN

        ROUTE -- vector --> RW["rewrite_query"] --> RET["retrieve_docs<br/>Pinecone + Postgres FTS + RRF"]
        RET --> GEN["generate_answer"]
        GEN --> VER{"verify_answer"}
        VER -- ungrounded, first try --> WIDE["widen_search"] --> RET
        VER -- grounded / final --> FIN

        ROUTE -- tools chosen --> TV["tool_vector"]
        ROUTE -- tools chosen --> TD["tool_database"]
        ROUTE -- tools chosen --> TWEB["tool_web"]
        ROUTE -- tools chosen --> TSC["tool_scrape"]
        TV & TD & TWEB & TSC --> JOIN["join_tools"]
        ROUTE -- python only --> TPY
        JOIN -- python needed --> TPY["tool_python"]
        JOIN -- no python --> TGEN["tool_generate"]
        TPY --> TGEN --> FIN
    end

    subgraph Stores["Data and services"]
        PIN[("Pinecone<br/>vectors")]
        PG[("Supabase Postgres<br/>documents, chunks,<br/>conversations, messages")]
        STO[("Supabase Storage<br/>private files")]
        RED[("Redis<br/>optional cache")]
        GEM["Gemini<br/>chat, embeddings, vision,<br/>OCR, STT, TTS, Live"]
        GRQ["Groq<br/>fallback chat"]
    end

    subgraph Isolated["Isolated services (optional)"]
        SBX["Python sandbox<br/>no network, read-only FS"]
        SRX["SearXNG"]
    end

    WEB(["Public web<br/>DuckDuckGo / pages"])

    UI <--> CHAT
    UI <--> OTHER
    CHAT --> AUTH --> PREP
    FIN --> CHAT

    CACHE <-.-> RED
    FIN -.-> RED
    RET --> PIN
    RET --> PG
    TD --> PG
    TPY --> SBX
    TWEB --> WEB
    TWEB -.-> SRX
    TSC --> WEB
    GEN --> GEM
    GEN -.fallback.-> GRQ
    ROUTE --> GEM
    OTHER --> STO
    OTHER --> PG
    OTHER --> PIN
```

---

## Project Structure

```text
.
├── backend/
│   ├── app/
│   │   ├── main.py               FastAPI app, auth, /chat, /ingest, /conversations, /stt, /tts, /voice
│   │   ├── pipeline.py           run_pipeline(): drives the graph and yields stream events
│   │   ├── config.py             Clients, model names, FallbackLLM (Gemini then Groq)
│   │   ├── ingestion.py          Upload validation, text extraction, chunking, embedding, indexing
│   │   ├── multimodal.py         Photo understanding, OCR, speech-to-text, text-to-speech
│   │   ├── voice.py              Gemini Live API bridge for voice mode
│   │   ├── conversations.py      Saved chats (conversations and messages tables)
│   │   ├── cache.py              Redis helpers (optional, fail-open)
│   │   ├── cached_embedding.py   Embedding wrapper so identical text is never embedded twice
│   │   ├── quota_retry.py        Retry handling for provider quota errors
│   │   ├── graph/                LangGraph: state.py, nodes.py, builder.py, runner.py
│   │   ├── agents/               router.py, retriever.py, verifier.py
│   │   └── tools/                Optional tools: settings, routing, orchestrator, sql_guard,
│   │                             sql_tool, python_tool, web_tool, safe_http, artifacts, routes
│   ├── studio/                   LangGraph Studio entry point (development only)
│   ├── tests/                    pytest suite (graph, tools, Redis cache, latency benchmark)
│   ├── scripts/                  real_smoke_test.py (runs against real services)
│   ├── create_index.py           One-time Pinecone index creation
│   ├── requirements.txt
│   ├── requirements-dev.txt
│   └── Dockerfile
├── frontend/
│   ├── app/                      Routes: landing, /auth, /app, /app/knowledge-base, /docs, /status, /privacy
│   ├── components/               Chat input, message list, sidebar, upload dialog, voice mode,
│   │                             artifact view, knowledge base, agent status
│   ├── lib/                      api.ts, files.ts, audio.ts, speech.ts, voice.ts, supabase client
│   ├── middleware.ts
│   └── Dockerfile
├── sandbox/                      Python sandbox service (runner.py, Dockerfile, requirements)
├── searxng/settings.yml          Optional self-hosted search engine config
├── supabase/                     schema.sql, chat_history.sql, tools.sql
├── docs/                         LANGGRAPH.md, TOOLS.md
├── docker-compose.yml
└── .env.example
```

---

## Installation and Setup

### Prerequisites

- Docker and Docker Compose (recommended), or Python 3.12 and Node.js 22
- A [Supabase](https://supabase.com) project
- A [Pinecone](https://www.pinecone.io) account
- A [Google Gemini](https://ai.google.dev) API key and a [Groq](https://console.groq.com) API key

### 1. One-time dashboard setup

1. **Supabase SQL editor:** run `supabase/schema.sql`, then `supabase/chat_history.sql` (safe to re-run). If you plan to use the SQL tool, also run `supabase/tools.sql`.
2. **Supabase Authentication > Providers:** enable Google and Email.
3. **Supabase Authentication > URL Configuration:** set Site URL to `http://localhost:3000` and add `http://localhost:3000/auth/reset` and `http://localhost:3000/app` as redirect URLs.

> **Schema note:** the backend also reads `chunks`, the `search_chunks` SQL function, and the `content_hash` and `ingestion_status` columns on `documents`. The existing README refers to a file `supabase/schema_v2_additions.sql` for these, but that file is not present in the repository snapshot. Add it (or equivalent SQL) before first use; without `search_chunks` the retriever falls back to dense search only, and ingestion will not work without the `chunks` table and the `documents` status columns.

### 2. Run with Docker (recommended)

```bash
cp .env.example .env            # Windows PowerShell: Copy-Item .env.example .env
# fill in the keys in .env

docker compose up -d --build    # redis + backend + frontend

# once: create the Pinecone index (dimension 1536, cosine)
docker compose run --rm --no-deps backend python create_index.py
```

- App: http://localhost:3000
- API docs (FastAPI): http://localhost:8000/docs

Enable the optional services with Compose profiles:

```bash
docker compose --profile sandbox up -d --build            # Python sandbox
docker compose --profile search up -d                     # self-hosted SearXNG
# or set COMPOSE_PROFILES=sandbox,search in .env
```

Common commands:

```bash
docker compose ps
docker compose logs -f backend                 # look for "[cache] Redis: up" and "[tools] {...}"
docker compose restart backend                 # after editing backend values in .env
docker compose build frontend && docker compose up -d   # after editing NEXT_PUBLIC_* values
docker compose down                            # stop (Redis volume kept)
docker compose exec redis redis-cli FLUSHALL   # empty the cache only
```

### 3. Run without Docker

Backend:

```bash
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env             # fill in the keys
python create_index.py           # once
uvicorn app.main:app --reload    # http://localhost:8000/docs
```

Frontend:

```bash
cd frontend
npm install
cp .env.example .env.local       # fill in the keys
npm run dev                      # http://localhost:3000
```

To use Redis with a non-Docker backend, run `docker compose up -d redis` and set `REDIS_URL=redis://127.0.0.1:6379/0` in `backend/.env`. Leave `REDIS_URL` empty to run without a cache.

The Python sandbox is designed to run through Docker Compose (the backend reaches it by service name on an internal network), so keep the backend in Compose if you enable it.

---

## Configuration Reference

Variables below are taken from `.env.example`, `backend/.env.example`, `docker-compose.yml` and the code. Defaults are shown where defined.

### Required

| Variable | Used by | Description |
|---|---|---|
| `SUPABASE_URL` | Backend | Supabase project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | Backend | Service-role key (bypasses RLS; the backend filters by verified user id) |
| `GEMINI_API_KEY` | Backend | Chat, embeddings, vision, OCR, speech, Live API |
| `GROQ_API_KEY` | Backend | Fallback chat model |
| `PINECONE_API_KEY` | Backend | Pinecone access |
| `PINECONE_INDEX` | Backend | Index name (dimension 1536, cosine) |
| `FRONTEND_URL` | Backend | Allowed origin for CORS and the voice WebSocket (default `http://localhost:3000`) |
| `NEXT_PUBLIC_SUPABASE_URL` | Frontend (build time) | Supabase URL for the browser |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` | Frontend (build time) | Supabase anon key |
| `NEXT_PUBLIC_API_URL` | Frontend (build time) | Backend address as seen by the browser (default `http://localhost:8000`) |

### Models and multimodal (optional)

`GEMINI_MODEL`, `GROQ_MODEL`, `EMBED_MODEL`, `GEMINI_VISION_MODEL`, `GEMINI_OCR_MODEL`, `GEMINI_STT_MODEL`, `GEMINI_TTS_MODEL`, `GEMINI_TTS_VOICE`, `GEMINI_LIVE_MODEL`, `GEMINI_LIVE_VOICE` (defaults in the table above).

Further options: `VOICE_USE_DOCUMENTS` (default `true`), `VOICE_MAX_SECONDS` (600), `GEMINI_STT_MODE` (`smart` or `verbatim`), `TTS_MAX_CHARS` (3000).

### Redis (optional)

| Variable | Default | Description |
|---|---|---|
| `REDIS_URL` | empty | Empty disables caching. Set automatically to `redis://redis:6379/0` inside Compose |
| `REDIS_MAXMEMORY` | `256mb` | Container memory cap (LRU eviction) |
| `EMBED_CACHE_TTL` | 2592000 (30 days) | Embeddings |
| `ANSWER_CACHE_TTL` | 3600 | Verified chat answers |
| `LLM_CACHE_TTL` | 3600 | Router, rewrite and verifier results |
| `AUTH_CACHE_TTL` | 60 | Verified-token cache (`0` disables) |
| `OCR_CACHE_TTL` | 604800 | OCR and photo descriptions |
| `TTS_CACHE_TTL` | 86400 | Generated speech |

### Optional tools

| Variable | Default | Description |
|---|---|---|
| `ENABLE_SQL_TOOL` | `false` | Requires `SQL_ALLOWED_TABLES` to be non-empty |
| `SQL_ALLOWED_TABLES` | empty | Comma-separated table allow-list, for example `documents,conversations` |
| `SQL_TOOL_ALLOWED_USER_IDS` | empty | Comma-separated Supabase user ids allowed to use business SQL (empty means nobody) |
| `SQL_MAX_ROWS`, `SQL_TIMEOUT_SECONDS`, `SQL_SCHEMA_CACHE_TTL` | 200, 10, 600 | SQL limits |
| `SQL_ALLOW_TABLES_WITHOUT_RLS` | `false` | Only for shared, non-sensitive tables |
| `ENABLE_PYTHON_TOOL` | `false` | Requires `SANDBOX_URL` |
| `SANDBOX_URL` | `http://sandbox:8765` (Compose) | Sandbox address |
| `SANDBOX_TOKEN` | empty | Shared secret between backend and sandbox |
| `PYTHON_TIMEOUT_SECONDS`, `PYTHON_MAX_REPAIRS` | 20, 1 | Python limits |
| `SANDBOX_MEM_LIMIT`, `SANDBOX_CPUS`, `SANDBOX_MAX_PARALLEL`, `SANDBOX_TMPFS_SIZE` | 1g, 1.5, 2, 256m | Compose sandbox limits |
| `ENABLE_WEB_SEARCH` | `false` | Web search |
| `ENABLE_WEB_SCRAPE` | `false` | Scrape, crawl and import |
| `WEB_SEARCH_PROVIDERS`, `SEARXNG_URL`, `SEARXNG_SECRET` | `ddgs`, empty, `change-me-please` | Search providers |
| `WEB_SEARCH_RESULTS`, `WEB_FETCH_TOP`, `WEB_FETCH_TIMEOUT_SECONDS`, `WEB_PAGE_CHARS` | 5, 3, 6, 3500 | Web limits |
| `WEB_RESPECT_ROBOTS`, `WEB_USER_AGENT`, `WEB_CACHE_TTL` | `true`, `AgenticRAG-Bot/1.0 ...`, 600 | Crawler behaviour |
| `CRAWL_MAX_PAGES`, `CRAWL_MAX_DEPTH`, `CRAWL_DELAY_SECONDS`, `CRAWL_TIMEOUT_SECONDS`, `CHAT_CRAWL_PAGES` | 10, 2, 0.5, 60, 5 | Crawl limits |
| `TOOL_RATE_PER_MINUTE` | 20 | Per user and tool family |
| `WEB_ALLOW_PRIVATE_NETWORKS` | `false` | Tests only; never enable in production |

---

## API Endpoints

All endpoints except `/health` require `Authorization: Bearer <Supabase access token>`. Interactive documentation is served by FastAPI at `/docs`.

### Core

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Liveness and Redis state (`up`, `down` or `disabled`). No auth |
| `POST` | `/chat` | Body `{query (1-2000 chars), conversation_id?}`. Streams NDJSON events: `trace`, `token`, `replace`, `verified`, `artifacts`, `done` (with sources and `conversation_id`). Saves the exchange on success |
| `POST` | `/ingest` | Multipart file upload (10 MB max). Indexes the document |
| `DELETE` | `/documents/{doc_id}` | Deletes a document from Pinecone, Postgres and storage |
| `GET` | `/conversations` | Lists the user's chats |
| `GET` | `/conversations/{conv_id}` | Returns one chat with its messages |
| `DELETE` | `/conversations/{conv_id}` | Deletes a chat |

### Voice and speech

| Method | Path | Description |
|---|---|---|
| `POST` | `/stt` | Audio file in, `{text}` out (10 MB max; WAV, MP3, M4A, AAC, OGG, FLAC, WebM) |
| `POST` | `/tts` | Body `{text}`; returns `audio/wav`. Header `X-TTS-Shortened` indicates truncation |
| `WS` | `/voice` | Live speech-to-speech session (origin must match `FRONTEND_URL`; sessions limited by `VOICE_MAX_SECONDS`) |

### Tools (each returns 404 when its tool is disabled)

| Method | Path | Description |
|---|---|---|
| `GET` | `/tools` | Which tools are enabled: `sql`, `python`, `web_search`, `web_scrape`, `crawl_max_pages` |
| `POST` | `/web/search` | `{query, max_results (1-10)}` returns title, URL and snippet |
| `POST` | `/web/scrape` | `{url, index}` returns clean text; `index: true` adds it to the knowledge base |
| `POST` | `/web/crawl` | `{url, max_pages (1-30), max_depth (0-3), index}` reads pages; `index: true` stores them as one document |
| `GET` | `/artifacts/{id}` | A chart or file created by the Python tool (owner only) |

Example:

```bash
curl -N -X POST http://localhost:8000/chat \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query": "Summarise the refund policy in my contract"}'
```

---

## Example Queries

Examples marked with a tool name require that tool to be enabled.

| Query | Expected path |
|---|---|
| "hi" / "who are you" | `direct_answer` |
| "What does my report say about Q3 revenue?" | Rewrite, hybrid retrieval, answer, verification |
| "Where was this photo taken?" (after uploading a photo) | Retrieval over the photo's generated description |
| "How many files did I upload, and which is the largest?" | `metadata_sql` |
| "How many documents did I upload in each month?" (SQL tool) | `tool_database`, then `tool_generate` |
| "Differentiate x^2 * sin(x)" (Python tool) | `tool_python`, then `tool_generate` |
| "Plot sin(x) and cos(x)" (Python tool) | Script runs in the sandbox; chart appears under the answer |
| "Integrate e^(-x^2) from -infinity to infinity" (Python tool) | Symbolic or numeric result from the sandbox |
| "What is the latest news about ...?" (web search) | `tool_web`, answer with `[1]`, `[2]` citations |
| "Summarise https://example.com/article" (web scrape) | `tool_scrape` |
| "Add https://example.com/docs to my knowledge base" (web scrape) | Page indexed through `ingest()` |
| "Analyse my monthly uploads and chart the trend" (SQL + Python) | `tool_database` in stage 1, rows passed to `tool_python` as `data.csv` |
| "Compare my contract's pricing with current market prices" (web search) | `tool_vector` and `tool_web` in parallel, one combined answer |

---

## Testing

All backend tests run without API keys; Gemini, Supabase, Pinecone, web and the sandbox are faked, and Redis is `fakeredis`.

```bash
cd backend
pip install -r requirements-dev.txt
python -m pytest -v

# same Redis tests against a real Redis container
TEST_REDIS_URL=redis://127.0.0.1:6379/15 python -m pytest -v
```

- `tests/test_graph.py` includes a differential test that runs the original pipeline (`tests/legacy_pipeline.py`) and the graph side by side across scenarios.
- `tests/test_tools.py` covers the optional tools, including a real sandbox process and a local crawl.
- `scripts/real_smoke_test.py` runs against real services and prints the node path, per-node timings and time to first token.
- `docs/LANGGRAPH.md` notes that 8 tests in `tests/test_tools.py` were already failing before the LangGraph migration because of stale expectations.

LangGraph Studio (development only):

```bash
cd backend
pip install -r requirements-dev.txt
cp studio/.env.example studio/.env
cd studio && langgraph dev
```

---

## Known Limitations

- `ddgs` scrapes DuckDuckGo, which is free but unofficial and can be rate-limited; SearXNG is more robust.
- There is no headless browser, so JavaScript-rendered pages may yield little text.
- Pictures inside DOCX files are not analysed, and a very long scanned PDF may be only partly read.
- Photo answers are limited to what the generated description captured.
- The sandbox provides container-grade isolation, not VM-level isolation.
- Google changes its model lineup often; if a feature reports an unavailable model, change the matching `GEMINI_*_MODEL` variable.
- Per-account limits: 10 MB per file and 20 active documents.

---

## Future Improvements

The items below are **not implemented** in the current codebase.

- Add the missing `supabase/schema_v2_additions.sql` (or a single consolidated migration) so a fresh setup is fully reproducible.
- Optional graph checkpointing for resumable runs.
- Stronger sandbox runtime options (gVisor or Firecracker) for multi-tenant deployments.
- Headless-browser scraping for JavaScript-rendered pages.
- Additional embedding or vector store backends (embeddings are currently Gemini-only, storage Pinecone-only).
- Automated evaluation of retrieval and grounding quality.
- CI pipeline running the mocked test suite.

---

## Contributing

Contributions are welcome.

1. Fork the repository and create a feature branch.
2. Install the dev dependencies and run the test suite (`python -m pytest`) before and after your change.
3. Keep optional tools off by default and independent of each other.
4. Never commit `.env` files or API keys.
5. Open a pull request describing the change and how it was tested.

---

## License

No license file is present in the repository. Add a `LICENSE` file (for example MIT or Apache-2.0) and update this section accordingly before publishing.
