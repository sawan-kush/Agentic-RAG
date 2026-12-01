"""HTTP endpoints for the optional tools. Every one needs the same login token as the rest of the API, is rate-limited per user,
and answers 404 when its tool is switched off (so a disabled tool is invisible, not just broken).

  GET  /tools                    which tools are on (the frontend uses it to show or hide the "import a web page" box)
  POST /web/search               {query, max_results}                     -> results (title, url, snippet)
  POST /web/scrape               {url, index}                             -> clean text; index=true adds it to the knowledge base
  POST /web/crawl                {url, max_pages, max_depth, index}       -> pages read; index=true adds them as ONE document
  GET  /artifacts/{id}           a chart / file made by the Python tool (only the owner can fetch it)
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from app.tools import artifacts, settings as S
from app.tools.common import clip, enforce_rate_limit
from app.tools.safe_http import FetchError, new_session

PREVIEW_CHARS = 6000


class SearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    max_results: int = Field(default=5, ge=1, le=10)


class ScrapeIn(BaseModel):
    url: str = Field(min_length=4, max_length=2000)
    index: bool = False


class CrawlIn(BaseModel):
    url: str = Field(min_length=4, max_length=2000)
    max_pages: int = Field(default=S.CRAWL_MAX_PAGES, ge=1, le=30)
    max_depth: int = Field(default=S.CRAWL_MAX_DEPTH, ge=0, le=3)
    index: bool = False


def build_router(current_user) -> APIRouter:
    router = APIRouter()

    def need(flag: bool):
        if not flag:
            raise HTTPException(404, "Not found")

    @router.get("/tools")
    async def tools_status(user_id: str = Depends(current_user)):
        return S.status()

    @router.post("/web/search")
    async def web_search(body: SearchIn, user_id: str = Depends(current_user)):
        need(S.WEB_SEARCH_ENABLED)
        enforce_rate_limit(user_id, "web")
        from app.tools import web_tool
        return {"results": await web_tool.search(body.query, body.max_results)}

    @router.post("/web/scrape")
    async def web_scrape(body: ScrapeIn, user_id: str = Depends(current_user)):
        need(S.WEB_SCRAPE_ENABLED)
        enforce_rate_limit(user_id, "web")
        from app.tools import web_tool
        try:
            async with new_session() as session:
                page = await web_tool.read_url(session, body.url)
        except FetchError as e:
            raise HTTPException(422, str(e))
        indexed = await web_tool.index_pages(user_id, [page], page.url) if body.index else None  # HTTPException (e.g. 20-doc limit) passes through
        return {"url": page.url, "title": page.title, "chars": len(page.text), "text": clip(page.text, PREVIEW_CHARS), "indexed": indexed}

    @router.post("/web/crawl")
    async def web_crawl(body: CrawlIn, user_id: str = Depends(current_user)):
        need(S.WEB_SCRAPE_ENABLED)
        enforce_rate_limit(user_id, "crawl")
        from app.tools import web_tool
        try:
            pages, notes = await web_tool.crawl(body.url, body.max_pages, body.max_depth)
        except FetchError as e:
            raise HTTPException(422, str(e))
        if not pages:
            raise HTTPException(422, "No readable pages were found. " + " ".join(notes[:2]))
        indexed = await web_tool.index_pages(user_id, pages, body.url) if body.index else None
        return {"pages": [{"url": p.url, "title": p.title, "chars": len(p.text)} for p in pages], "skipped": notes, "indexed": indexed}

    @router.get("/artifacts/{artifact_id}")
    async def get_artifact(artifact_id: str, name: str = "", user_id: str = Depends(current_user)):
        found = await artifacts.load(user_id, artifact_id)
        if not found:
            raise HTTPException(404, "File not found")
        data, mime, inline = found
        filename = artifacts.safe_filename(name, artifact_id)
        return Response(data, media_type=mime, headers={
            "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{filename}"',
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; sandbox"})

    return router