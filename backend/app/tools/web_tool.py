"""Web search, scraping and crawling with free, key-less, open-source parts only:
  search   ddgs (DuckDuckGo, no account) and/or a self-hosted SearXNG container, tried in the order of WEB_SEARCH_PROVIDERS
  fetch    aiohttp through safe_http.py (SSRF-safe)
  clean    trafilatura (main-content extraction: drops menus, ads, footers)
  crawl    our own polite breadth-first crawler: same host only, robots.txt obeyed, delay between requests, hard page/time caps
  index    the EXISTING ingestion pipeline (app/ingestion.py), so web pages are chunked, embedded and searchable like any upload

Nothing here runs on a normal chat turn. The router picks "web" (live information) or "scrape" (a URL in the question).
"""
import asyncio, re, time
from collections import deque
from dataclasses import dataclass
from urllib.parse import urlsplit, urljoin, urldefrag
from urllib.robotparser import RobotFileParser
import aiohttp
from fastapi import HTTPException
from app import cache
from app.config import supabase
from app.tools import settings as S
from app.tools.common import ToolResult, clip, step
from app.tools.safe_http import FetchError, Page, fetch, new_session

SKIP_EXT = re.compile(r"\.(jpe?g|png|gif|svg|webp|ico|css|js|mjs|json|xml|zip|gz|tar|mp[34]|avi|mov|woff2?|ttf|eot|exe|dmg|apk|pdf|docx?|xlsx?|pptx?)$", re.I)
MIN_TEXT = 200          # a crawled page with less main text than this is skipped (login walls, empty shells)
STORED_CHARS = 30000    # most text kept per page (Redis and indexing)
SECTION_CHARS = 1200    # when indexing, every ~1200 characters get their own "[Source: url]" line


@dataclass
class Extracted:
    url: str
    title: str
    text: str


# ------------------------------------------------------------------ extraction
def extract_page(page: Page) -> Extracted:
    """Page bytes -> clean text. CPU-bound, so callers run it in a worker thread."""
    if page.content_type == "application/pdf":
        from app.ingestion import extract_text  # the same PDF reader the upload path uses
        name = urlsplit(page.final_url).path.rsplit("/", 1)[-1] or "document.pdf"
        return Extracted(page.final_url, name, extract_text("x.pdf", page.body)[:STORED_CHARS])
    import trafilatura
    from trafilatura.utils import decode_file
    html = decode_file(page.body)
    if page.content_type.startswith("text/plain") or page.content_type == "text/markdown":
        return Extracted(page.final_url, urlsplit(page.final_url).path.rsplit("/", 1)[-1] or page.final_url, html[:STORED_CHARS])
    text = trafilatura.extract(html, url=page.final_url, output_format="markdown", include_tables=True, include_comments=False,
                               favor_precision=True) or ""
    meta = None
    try:
        meta = trafilatura.extract_metadata(html, default_url=page.final_url)
    except Exception:
        pass
    title = ((meta.title if meta else None) or "").strip() or urlsplit(page.final_url).netloc
    return Extracted(page.final_url, title, text.replace("\x00", "").strip()[:STORED_CHARS])


def extract_links(page: Page) -> list[str]:
    """Same-document links as absolute URLs (fragments removed). Used only by the crawler."""
    if not page.content_type.startswith(("text/html", "application/xhtml")):
        return []
    try:
        from lxml import html as lhtml
        from trafilatura.utils import decode_file
        tree = lhtml.fromstring(decode_file(page.body))
    except Exception:
        return []
    out = []
    for a in tree.iterfind(".//a[@href]"):
        if "nofollow" in (a.get("rel") or "").lower():
            continue
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "javascript:", "tel:", "#")):
            continue
        absolute = urldefrag(urljoin(page.final_url, href))[0]
        if absolute.startswith(("http://", "https://")) and not SKIP_EXT.search(urlsplit(absolute).path):
            out.append(absolute)
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ robots.txt
_robots: dict[str, tuple[float, RobotFileParser | None]] = {}   # origin -> (fetched at, rules; None = everything allowed)
ROBOTS_TTL = 3600
ROBOT_TOKEN = S.WEB_USER_AGENT.split("/")[0].split()[0]


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


async def robots_for(session: aiohttp.ClientSession, url: str) -> RobotFileParser | None:
    origin = _origin(url)
    hit = _robots.get(origin)
    if hit and time.monotonic() - hit[0] < ROBOTS_TTL:
        return hit[1]
    rules: RobotFileParser | None = None
    try:
        page = await fetch(session, f"{origin}/robots.txt", max_bytes=200_000, allow_any_type=True)
        rules = RobotFileParser()
        rules.parse(page.body.decode("utf-8", "ignore").splitlines())
    except FetchError as e:
        if e.status is not None and e.status >= 500:          # RFC 9309: a server error means "do not crawl for now"
            rules = RobotFileParser()
            rules.parse(["User-agent: *", "Disallow: /"])
        # 4xx (no robots.txt) or unreachable: no restrictions to apply (the page fetch reports real problems itself)
    _robots[origin] = (time.monotonic(), rules)
    if len(_robots) > 500:
        _robots.pop(next(iter(_robots)))
    return rules


async def allowed_by_robots(session: aiohttp.ClientSession, url: str) -> tuple[bool, float]:
    """(may we fetch it, the crawl delay the site asks for)"""
    if not S.WEB_RESPECT_ROBOTS:
        return True, 0.0
    rules = await robots_for(session, url)
    if rules is None:
        return True, 0.0
    return rules.can_fetch(ROBOT_TOKEN, url), float(rules.crawl_delay(ROBOT_TOKEN) or 0)


# ------------------------------------------------------------------ reading one page (cached)
async def read_url(session: aiohttp.ClientSession, url: str) -> Extracted:
    """Fetch + clean one page. Raises FetchError. Cached in Redis, so the same page is never downloaded twice in a while."""
    k = cache.key("webpage", cache.digest(url))
    hit = await cache.aget_json(k) if S.WEB_CACHE_TTL else None
    if isinstance(hit, dict) and hit.get("text"):
        return Extracted(hit["url"], hit["title"], hit["text"])
    ok, _delay = await allowed_by_robots(session, url)
    if not ok:
        raise FetchError("The site's robots.txt does not allow reading that page.")
    page = await fetch(session, url)
    ex = await asyncio.to_thread(extract_page, page)
    if not ex.text.strip():
        raise FetchError("No readable text was found on that page.")
    if S.WEB_CACHE_TTL:
        await cache.aset_json(k, {"url": ex.url, "title": ex.title, "text": ex.text}, S.WEB_CACHE_TTL)
    return ex


# ------------------------------------------------------------------ search
async def _search_ddgs(query: str, n: int) -> list[dict]:
    def work():
        from ddgs import DDGS
        return DDGS(timeout=8).text(query, max_results=n, safesearch="moderate") or []
    rows = await asyncio.to_thread(work)
    return [{"title": r.get("title") or "", "url": r.get("href") or "", "snippet": r.get("body") or ""} for r in rows]


async def _search_searxng(query: str, n: int) -> list[dict]:
    if not S.SEARXNG_URL:
        return []
    # SearXNG is OUR container on the internal network, so this uses a plain session (the SSRF guard is for the open web).
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), trust_env=False) as http:
        async with http.get(f"{S.SEARXNG_URL}/search", params={"q": query, "format": "json", "safesearch": 1},
                            headers={"User-Agent": S.WEB_USER_AGENT}) as r:
            if r.status != 200:
                raise RuntimeError(f"SearXNG answered HTTP {r.status}")
            data = await r.json()
    return [{"title": x.get("title") or "", "url": x.get("url") or "", "snippet": x.get("content") or ""} for x in (data.get("results") or [])[:n]]


PROVIDERS = {"ddgs": _search_ddgs, "searxng": _search_searxng}


async def search(query: str, n: int | None = None) -> list[dict]:
    """[{title, url, snippet}] from the first provider that answers. Cached briefly in Redis."""
    n = n or S.WEB_RESULTS
    q = " ".join(query.split())[:300]
    k = cache.key("websearch", cache.digest(",".join(S.WEB_SEARCH_PROVIDERS), q.lower(), str(n)))
    hit = await cache.aget_json(k) if S.WEB_CACHE_TTL else None
    if isinstance(hit, list):
        return hit
    results: list[dict] = []
    for name in S.WEB_SEARCH_PROVIDERS:
        fn = PROVIDERS.get(name)
        if not fn:
            continue
        try:
            results = await fn(q, n)
        except Exception as e:
            print(f"[web] search provider {name} failed: {type(e).__name__}: {e}")
            continue
        if results:
            break
    seen, clean = set(), []
    for r in results:
        u = (r.get("url") or "").strip()
        key = (urlsplit(u).netloc, urlsplit(u).path.rstrip("/"))
        if u.startswith(("http://", "https://")) and key not in seen:
            seen.add(key)
            clean.append({"title": clip(r["title"], 160) or u, "url": u, "snippet": clip(r["snippet"], 400)})
    if clean and S.WEB_CACHE_TTL:
        await cache.aset_json(k, clean, S.WEB_CACHE_TTL)
    return clean


# ------------------------------------------------------------------ crawling
async def crawl(start_url: str, max_pages: int | None = None, max_depth: int | None = None) -> tuple[list[Extracted], list[str]]:
    """Breadth-first, same host only. Returns (pages, notes about what was skipped). Polite: robots.txt + a delay."""
    max_pages = min(max_pages or S.CRAWL_MAX_PAGES, S.CRAWL_MAX_PAGES)
    max_depth = min(S.CRAWL_MAX_DEPTH if max_depth is None else max_depth, S.CRAWL_MAX_DEPTH)
    from app.tools.safe_http import check_url
    start = check_url(start_url)
    host = (urlsplit(start).hostname or "").lower().removeprefix("www.")
    queue, seen, pages, notes = deque([(start, 0)]), {start}, [], []
    deadline = time.monotonic() + S.CRAWL_TIMEOUT_S
    async with new_session() as session:
        while queue and len(pages) < max_pages and time.monotonic() < deadline:
            url, depth = queue.popleft()
            delay = 0.0
            try:
                ok, delay = await allowed_by_robots(session, url)
                if not ok:
                    notes.append(f"blocked by robots.txt: {url}")
                    continue
                page = await fetch(session, url)
                ex = await asyncio.to_thread(extract_page, page)
                if len(ex.text) >= MIN_TEXT:
                    pages.append(ex)
                if depth < max_depth:
                    for link in extract_links(page):
                        h = (urlsplit(link).hostname or "").lower().removeprefix("www.")
                        if h == host and link not in seen and len(seen) < 300:
                            seen.add(link)
                            queue.append((link, depth + 1))
            except FetchError as e:
                notes.append(f"{url}: {e}")
            except Exception as e:
                notes.append(f"{url}: {type(e).__name__}")
            await asyncio.sleep(max(S.CRAWL_DELAY_S, min(delay, 5.0)))
    return pages, notes[:10]


# ------------------------------------------------------------------ indexing through the existing ingestion pipeline
def sectioned(pages: list[Extracted]) -> str:
    """One markdown text for ingestion. Every ~1200 characters start with a '[Source: url]' line, so whichever chunk the
    retriever returns, it still says which page it came from."""
    out = []
    for p in pages:
        paragraphs, buf = [x for x in re.split(r"\n{2,}", p.text) if x.strip()], ""
        label = f"[Source: {p.url}] {p.title}"
        out.append(f"# {p.title}\nSource URL: {p.url}")
        for para in paragraphs:
            if buf and len(buf) + len(para) > SECTION_CHARS:
                out.append(f"{label}\n{buf}")
                buf = ""
            buf = f"{buf}\n\n{para}".strip()
        if buf:
            out.append(f"{label}\n{buf}")
    return "\n\n".join(out)


def doc_name(pages: list[Extracted], start_url: str) -> str:
    host = urlsplit(start_url).netloc.removeprefix("www.")
    if len(pages) == 1:
        raw = f"{host} - {pages[0].title}"
    else:
        raw = f"{host} ({len(pages)} pages) - {pages[0].title}"
    return re.sub(r"\s+", " ", re.sub(r"[^\w .,'()&-]+", " ", raw)).strip()[:90] + ".md"


async def already_indexed(user_id: str, url: str) -> dict | None:
    """The same URL is never embedded twice. (Needs the documents.source_url column from supabase/tools.sql; without it, no dedupe.)"""
    try:
        rows = await asyncio.to_thread(lambda: supabase.table("documents").select("id,file_name")
                                       .eq("user_id", user_id).eq("source_url", url).limit(1).execute().data)
        return rows[0] if rows else None
    except Exception:
        return None


async def index_pages(user_id: str, pages: list[Extracted], start_url: str) -> dict:
    """Runs the pages through app.ingestion.ingest (chunk -> embed -> Pinecone + Postgres). Raises HTTPException from ingest
    (for example the 20-document limit); the callers decide how to show it."""
    from app.ingestion import ingest  # imported here: ingestion pulls in the PDF/Word readers, only needed when indexing
    dup = await already_indexed(user_id, start_url)
    if dup:
        return {"id": dup["id"], "name": dup["file_name"], "chunks": None, "already": True}
    name = doc_name(pages, start_url)
    try:
        res = await ingest(user_id, name, sectioned(pages).encode("utf-8"))
    finally:
        await cache.bump_docs_version(user_id)  # the library changed: cached answers must not be reused
    try:
        await asyncio.to_thread(lambda: supabase.table("documents").update({"source_url": start_url}).eq("id", res["id"]).eq("user_id", user_id).execute())
    except Exception:
        pass  # column not created yet: the "[Source: url]" lines inside the text still carry the address
    return {"id": res["id"], "name": name, "chunks": res["chunks"], "already": False}


# ------------------------------------------------------------------ what the chat pipeline calls
def web_context(items: list[tuple[str, str, str]], per_item: int) -> str:
    """Numbered, clearly-marked UNTRUSTED text. The numbers match the source chips, so the answer can cite [1], [2] ..."""
    blocks = [f"[{i}] {title}\nURL: {url}\n{clip(text, per_item)}" for i, (title, url, text) in enumerate(items, 1)]
    return "\n\n".join(blocks)


async def gather_web(query: str, search_query: str | None) -> ToolResult:
    t = time.perf_counter()
    try:
        results = await search(search_query or query)
    except Exception as e:
        print(f"[web] search failed: {type(e).__name__}: {e}")
        results = []
    if not results:
        return ToolResult("web", error="The web search returned no results (the search service may be unavailable).",
                          traces=[step("Web search", "no results", t)])
    t_search = step("Web search", f"{len(results)} results", t)

    # Read the top pages IN PARALLEL, each with its own time limit. A slow or blocked page falls back to its snippet.
    texts: dict[str, str] = {}
    t2 = time.perf_counter()
    if S.WEB_FETCH_TOP > 0:
        async with new_session() as session:
            async def one(r):
                try:
                    texts[r["url"]] = (await asyncio.wait_for(read_url(session, r["url"]), S.WEB_FETCH_TIMEOUT_S + 1)).text
                except Exception:
                    pass
            _done, pending = await asyncio.wait([asyncio.ensure_future(one(r)) for r in results[:S.WEB_FETCH_TOP]],
                                                timeout=S.WEB_FETCH_TIMEOUT_S + 2)
            for task in pending:  # out of time: drop the slow pages, their snippets are used instead
                task.cancel()
    items = [(r["title"], r["url"], texts.get(r["url"]) or r["snippet"]) for r in results]
    traces = [t_search]
    if S.WEB_FETCH_TOP > 0:
        traces.append(step("Web pages", f"read {len(texts)} of {min(S.WEB_FETCH_TOP, len(results))} pages", t2))
    return ToolResult("web", context=web_context(items, S.WEB_PAGE_CHARS), ttl=S.TTL_WEB, traces=traces,
                      sources=[{"kind": "web", "url": u, "fileName": title} for title, u, _ in items])


async def gather_scrape(urls: list[str], user_id: str, index: bool = False, crawl_site: bool = False) -> ToolResult:
    t = time.perf_counter()
    notes, pages = [], []
    try:
        if crawl_site:
            pages, notes = await crawl(urls[0], S.CHAT_CRAWL_PAGES, 1)
        else:
            async with new_session() as session:
                async def one(u):
                    try:
                        return await read_url(session, u)
                    except FetchError as e:
                        notes.append(f"{u}: {e}")
                    except Exception as e:
                        notes.append(f"{u}: {type(e).__name__}")
                pages = [p for p in await asyncio.gather(*(one(u) for u in urls[:3])) if p]
    except FetchError as e:
        return ToolResult("scrape", error=str(e), traces=[step("Web scrape", str(e), t)])
    if not pages:
        return ToolResult("scrape", error="I couldn't read that page. " + " ".join(notes[:2]), traces=[step("Web scrape", "nothing readable", t)])

    traces = [step("Web crawl" if crawl_site else "Web scrape", f"{len(pages)} page(s)" + (f", {len(notes)} skipped" if notes else ""), t)]
    context = web_context([(p.title, p.url, p.text) for p in pages], S.WEB_PAGE_CHARS * 2)
    if notes:
        context += "\n\nNot read: " + "; ".join(notes[:5])
    sources = [{"kind": "web", "url": p.url, "fileName": p.title} for p in pages]
    if index:
        t3 = time.perf_counter()
        try:
            info = await index_pages(user_id, pages, urls[0])
            msg = "already in your knowledge base" if info["already"] else f"{info['chunks']} chunks added to your knowledge base"
            context += f"\n\nIndexing: {msg} as \"{info['name']}\"."
            traces.append(step("Indexing", msg, t3))
        except HTTPException as e:
            context += f"\n\nIndexing failed: {e.detail}"
            traces.append(step("Indexing", f"failed: {e.detail}", t3))
        except Exception as e:
            print(f"[web] indexing failed: {type(e).__name__}: {e}")
            context += "\n\nIndexing failed."
            traces.append(step("Indexing", "failed", t3))
    return ToolResult("scrape", context=context, sources=sources, traces=traces, ttl=0 if index else S.TTL_SCRAPE)