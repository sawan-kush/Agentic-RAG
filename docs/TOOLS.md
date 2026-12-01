# Optional tools: SQL, Python sandbox, web search & scraping

Three optional capabilities for the chat. **All are off by default**, each has its own switch, all use free open-source
parts only (no paid API, no credit card), and none of them runs on a normal chat turn.

| Tool | Switch | What it does | Needs |
|---|---|---|---|
| SQL | `ENABLE_SQL_TOOL` | Answers questions about your Supabase tables ("how many files did I upload per month?"), optionally together with your documents | run `supabase/tools.sql` once |
| Python | `ENABLE_PYTHON_TOOL` | Exact maths (derivatives, integrals, ODEs, statistics), data analysis, charts and files | the `sandbox` container |
| Web search | `ENABLE_WEB_SEARCH` | Current information, with numbered `[1]` citations | nothing (DuckDuckGo via `ddgs`); SearXNG optional |
| Web scrape | `ENABLE_WEB_SCRAPE` | Read a URL, crawl a site politely, add pages to your knowledge base | nothing |

## How a question is routed (and why normal chat is not slower)

```
question ─► router (the SAME single LLM call as before, cached in Redis)
              │
              ├─ direct  ─► Gemini answers from its own knowledge, streaming immediately
              │              └─ only if its first words are [[NEED_WEB]] ("I can't know this") ─► web search ─► answer
              ├─ vector / sql(document metadata) ─► the existing pipeline, untouched (retriever + verifier)
              └─ database | python | web | scrape ─► only the tools that are needed
                     stage 1 (parallel):  vector · database · web · scrape
                     stage 2:             python  (after stage 1, because it can use the SQL rows and the web facts)
                     ─► ONE streamed answer written from what the tools returned
```

* **No new LLM call is added to a normal turn.** The router prompt only *offers more routes*; with every tool off it is
  byte-for-byte the old prompt (a test checks this), so Redis cache keys and behaviour are unchanged.
* The router only offers the tools you switched on, and is told to pick one **only when the question truly needs it**.
* **"Gemini first, web only if needed"** is two layers: the router sends clearly-current questions (news, prices, weather,
  "latest") straight to `web`; for everything else the direct answer streams as usual and the model may reply with the marker
  `[[NEED_WEB]]` if it knows it can't answer. The marker is never shown. A first chunk is held back for a moment only if it
  could still turn into that marker.
* Extra LLM calls, only when a tool runs: SQL = 1 (writing the query, cached by prompt); Python = 1 (writing the script,
  cached); web/scrape = 0. A repair attempt (1 more call) happens only if a query or script **failed**.
* Answers that depend on live data are cached briefly (database 60 s, web 300 s) and never cached when a tool failed.
  Plain direct and document answers keep their normal 1-hour cache.
* Search results (10 min) and fetched pages (10 min) are cached in Redis; SQL schemas (10 min) in memory + Redis.
* Rate limit per user and tool family (`TOOL_RATE_PER_MINUTE`, default 20), in memory (works without Redis).

## 1) SQL tool

1. Supabase → SQL Editor → run `supabase/tools.sql` (safe to re-run).
2. `.env`: `ENABLE_SQL_TOOL=true` and `SQL_ALLOWED_TABLES=documents,conversations` (add your own tables).
3. Restart the backend. Ask: *"How many documents did I upload in each month?"*, *"Which of my files is the largest?"*

**What the model sees:** only the tables in `SQL_ALLOWED_TABLES` that the read-only role is granted, and only the granted
columns (the schema comes from the database itself via `rag_get_schema`). Tables without row-level security are hidden.

**Security, in layers** (a query must pass all of them):
1. *Parser validation* (`app/tools/sql_guard.py`, sqlglot): exactly one statement, SELECT-type only, no DML/DDL/COPY/SET/INTO/locks,
   no parameters, only allow-listed tables of schema `public`, unknown functions refused (so `pg_sleep`, `set_config`, `pg_read_file`,
   `dblink`, `lo_import` ... are all rejected), join/table limits. The SQL that runs is **re-generated from the parsed tree**,
   never the model's raw text. A `LIMIT` is always enforced (`SQL_MAX_ROWS`).
2. *Database role*: `rag_run_select` runs the query as `rag_reader` (no login, SELECT only, column-level grants), inside a
   read-only transaction.
3. *Row-level security*: before the query the function sets the caller's id, so `auth.uid()` returns the **current user**, and your
   existing "own rows" policies keep every query inside that user's rows. `rag_get_schema` / `rag_run_select` can only be called with the
   service-role key (revoked from `anon` and `authenticated`).
4. A rejected or failing query is shown to the model **once** with the reason so it can repair it; then the tool gives up politely.

Combine with documents: the router can return `"tools":["database","vector"]`; both run at the same time and one answer is written.

## 2) Python sandbox

```bash
# .env:  ENABLE_PYTHON_TOOL=true   SANDBOX_TOKEN=<python -c "import secrets; print(secrets.token_urlsafe(32))">
docker compose --profile sandbox up -d --build        # or COMPOSE_PROFILES=sandbox in .env
```
Ask: *"Differentiate x²·sin(x)"*, *"Solve y'' + y = 0"*, *"Integrate e^(−x²) from −∞ to ∞"*, *"Plot sin(x) and cos(x)"*.
Charts and files appear under the answer (and are kept in your chat history). The script that ran is offered as `script.py`.

**How it works:** the model writes a script → a quick static screen in the backend → the script runs in the separate `sandbox`
container → the answer explains the **real printed output**. SQL rows from the same question are handed to the script as `data.csv`.
Libraries (NumPy, SciPy, SymPy, Pandas, Matplotlib) are pre-imported when the container starts and every run is a *fork* of that
process, so a run starts in ~20 ms.

**Isolation, in layers:**
* *Container* (`docker-compose.yml`): internal-only network (no internet, no route to Redis or your databases), read-only root
  filesystem, tmpfs work area, **all capabilities dropped except SETUID/SETGID/CHOWN**, `no-new-privileges`, memory/CPU/PID limits,
  no swap, nothing published to the host, shared-secret token between backend and sandbox.
* *Per run* (`sandbox/runner.py`): a fresh forked process; its **own random unprivileged uid** that owns only its empty work folder
  (other runs cannot read it); privileges dropped permanently (and verified: if root can be regained the run refuses to start);
  CPU/memory/file-size/open-files/process limits; wall-clock timeout, then SIGKILL of the whole process group; scrubbed environment;
  every inherited file descriptor closed.
* *Audit hook* (cannot be removed once installed): refuses sockets, DNS, spawning programs (`subprocess`, `os.system`, `os.fork` ...),
  `ctypes` loading, `setrlimit`, reading `/proc/*/environ`, and any write/delete/rename/chmod/symlink outside the run's folder.
* *Results* leave through a pipe; the privileged supervisor never opens a file the untrusted code controls. Returned files are limited by
  type (png, jpg, svg, csv, txt, json, md, pdf), count and size, and `.png`/`.jpg` must really be images.
* *Served files* (`GET /artifacts/<id>`): only the owner, strict id format, `nosniff`, a locked-down CSP, and everything except
  PNG/JPEG is sent as a download.

**Honest limits:** this is container-grade isolation, not a VM. A kernel or container-runtime exploit is outside what it can stop. Keep
Docker updated; for shared/public deployments consider gVisor (`runtime: runsc`) or Firecracker. The backend-side AST screen is advisory only.
The sandbox is meant to run via docker compose (the backend reaches it by name on the internal network). If you run the backend *outside* Docker
you would have to publish the sandbox port, and a published port does not work on an internal network: keep the backend in compose for this tool.

## 3) Web search, scraping, crawling

`.env`: `ENABLE_WEB_SEARCH=true` and/or `ENABLE_WEB_SCRAPE=true`. No keys, no accounts.

* **Search**: `ddgs` (DuckDuckGo, no account). Optional self-hosted **SearXNG**: `docker compose --profile search up -d`, then
  `WEB_SEARCH_PROVIDERS=searxng,ddgs` (first one that answers is used). The top `WEB_FETCH_TOP` (3) results are read **in parallel**
  with a per-page time limit; any page that fails or is slow falls back to its search snippet. `WEB_FETCH_TOP=0` = snippets only (fastest).
* **Scrape**: paste a URL in the chat ("summarise https://…"), or use **+ → Import a web page**. Clean main text via `trafilatura`
  (menus, ads and footers removed); PDFs by URL are read with the same reader as uploads.
* **Crawl**: breadth-first, **same host only**, `robots.txt` obeyed (also its crawl-delay), `CRAWL_DELAY_SECONDS` between requests, hard caps
  (`CRAWL_MAX_PAGES` ≤ 30, depth ≤ 3, `CRAWL_TIMEOUT_SECONDS`). In chat, "crawl …" reads up to `CHAT_CRAWL_PAGES` (5).
* **Index into RAG** ("add this page to my knowledge base", or the Import box): the pages go through the **existing**
  `ingest()` (chunk → embed → Pinecone + Postgres). A crawl becomes **one** document (so it uses one of the 20 document slots) in
  which every ~1200 characters carry a `[Source: <url>]` line, so any retrieved chunk still names its page. `documents.source_url`
  stores the address and prevents indexing the same URL twice (no repeated embeddings).
* **Citations**: web answers cite `[1]`, `[2]`…; the chips under the answer are the same numbers and are real links
  (`rel="noopener noreferrer"`, only http/https).

**Security:** `app/tools/safe_http.py`. Every URL **and every redirect hop** is checked: http/https only, no `user:pass@`, only ports
80/443/8080/8443, no private/loopback/link-local (cloud metadata `169.254.169.254`)/multicast addresses, IPv4-mapped IPv6 and odd
spellings like `127.1` rejected. DNS answers are validated by a custom resolver and the connection goes to the validated address
(no DNS-rebinding gap). Responses are size-capped while streaming. Page text is passed to the model as **untrusted data**; the tools
never run model output as commands, so a hostile page cannot trigger another tool.

**Limits:** `ddgs` scrapes DuckDuckGo, which is free but unofficial: it can be rate-limited or change. SearXNG (own container) is the sturdier
choice. Pages that need JavaScript to render show little text; there is no headless browser (to stay light and free).

## Configuration reference

All variables are optional (defaults shown). See `backend/.env.example`.

| Variable | Default | |
|---|---|---|
| `ENABLE_SQL_TOOL` / `SQL_ALLOWED_TABLES` | false / (empty) | both needed |
| `SQL_MAX_ROWS` / `SQL_TIMEOUT_SECONDS` / `SQL_SCHEMA_CACHE_TTL` | 200 / 10 / 600 | |
| `SQL_ALLOW_TABLES_WITHOUT_RLS` | false | only for shared, non-sensitive tables |
| `ENABLE_PYTHON_TOOL` / `SANDBOX_URL` / `SANDBOX_TOKEN` | false / `http://sandbox:8765` in compose / (empty) | |
| `PYTHON_TIMEOUT_SECONDS` / `PYTHON_MAX_REPAIRS` | 20 / 1 | |
| `SANDBOX_MEM_LIMIT` / `SANDBOX_CPUS` / `SANDBOX_MAX_PARALLEL` / `SANDBOX_TMPFS_SIZE` | 1g / 1.5 / 2 / 256m | compose |
| `ENABLE_WEB_SEARCH` / `ENABLE_WEB_SCRAPE` | false / false | |
| `WEB_SEARCH_PROVIDERS` / `SEARXNG_URL` | `ddgs` / (empty) | `searxng,ddgs` |
| `WEB_SEARCH_RESULTS` / `WEB_FETCH_TOP` / `WEB_FETCH_TIMEOUT_SECONDS` / `WEB_PAGE_CHARS` | 5 / 3 / 6 / 3500 | |
| `WEB_RESPECT_ROBOTS` / `WEB_USER_AGENT` / `WEB_CACHE_TTL` | true / AgenticRAG-Bot/1.0 / 600 | |
| `CRAWL_MAX_PAGES` / `CRAWL_MAX_DEPTH` / `CRAWL_DELAY_SECONDS` / `CRAWL_TIMEOUT_SECONDS` / `CHAT_CRAWL_PAGES` | 10 / 2 / 0.5 / 60 / 5 | |
| `TOOL_RATE_PER_MINUTE` | 20 | per user and tool family |
| `WEB_ALLOW_PRIVATE_NETWORKS` | false | **tests only, never in production** |

## HTTP endpoints (all need the normal login token; each answers 404 when its tool is off)

`GET /tools` · `POST /web/search {query, max_results}` · `POST /web/scrape {url, index}` ·
`POST /web/crawl {url, max_pages, max_depth, index}` · `GET /artifacts/{id}` (chart/file of the caller only).
Chat stream events added: `artifacts {items}` (before the explanation) and source entries with `kind` = `web | sql | artifact`.

## Troubleshooting

* *"The database tool is not set up yet"*: run `supabase/tools.sql`. If its `grant ... auth` lines say permission denied, see the note inside the file.
* *SQL tool says it can't answer*: the table isn't in `SQL_ALLOWED_TABLES`, isn't granted to `rag_reader`, or has no RLS (the backend logs `[sql] hiding tables without row-level security`).
* *"The Python sandbox is not available"*: `docker compose --profile sandbox ps`; check `docker compose logs sandbox`; `SANDBOX_TOKEN` must be the same in the backend and sandbox (both read `.env`).
* *Web search returns nothing*: DuckDuckGo may be rate-limiting you; start SearXNG (`--profile search`) and set `WEB_SEARCH_PROVIDERS=searxng,ddgs`.
* *"Local and private addresses can't be read"*: intended; the web tools never fetch your own network.
* Logs show which tools are on at startup: `[tools] {...}`.