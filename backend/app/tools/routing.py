"""Router additions. The router is still ONE LLM call (cached in Redis like before): when tools are enabled its prompt just
offers a few more routes. With every tool off, `menu()` returns None and the router prompt is byte-for-byte the old one."""
import re
from datetime import date
from app.tools import settings as S

URL_RE = re.compile(r"""(?:https?://|www\.)[^\s<>"'`)\]]+""", re.I)
STAGE_ONE = ("vector", "database", "web", "scrape")   # independent of each other, so they run in parallel
ALL_TOOLS = STAGE_ONE + ("python",)


def extract_urls(text: str) -> list[str]:
    urls = []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(".,;:!?")
        urls.append(u if u.lower().startswith("http") else "https://" + u)
    return list(dict.fromkeys(urls))[:3]


def menu() -> dict | None:
    """{"routes": "database|python", "lines": "...", "format": "..."} for the enabled tools, or None when none is on."""
    routes = S.enabled_routes()
    if not routes:
        return None
    lines, keys = [], []
    if "database" in routes:
        lines.append(f'- "database": needs figures or records computed from the user\'s own database tables ({", ".join(S.SQL_ALLOWED_TABLES)}): '
                     f'counts, totals, rankings, trends (not the content of uploaded documents)')
    if "python" in routes:
        lines.append('- "python": needs exact calculation, symbolic maths (derivatives, integrals, equations, differential equations), '
                     'statistics, data analysis, or a chart / plot / graph')
    if "web" in routes:
        lines.append('- "web": needs CURRENT or live information (news, prices, weather, scores, latest versions, events after 2024, '
                     '"today", "latest", "now") or the user asks to search the web')
        keys.append('"search_query":"<3-8 word web search>" (for web)')
    if "scrape" in routes:
        lines.append('- "scrape": the query contains a URL to read, summarise, crawl or save')
        keys.append('"index":true only if the user asks to save/add/index the page, "crawl":true only if they ask to crawl a whole site')
    rules = ('Pick a tool route ONLY when the question truly needs it. Calculations, maths problems, plots and data analysis ALWAYS go to "python"; live or current information goes to "web". Only topic or knowledge questions that fit no tool go to "vector" (the user\'s documents are searched first); "direct" is only for greetings, thanks and questions about the assistant. '
             'If several sources are needed together, also add "tools":[every route to use] ("vector" counts as a source and the list must include "route").')
    today = f"Today is {date.today().isoformat()}.\n" if "web" in routes else ""
    fmt = '{"route":"direct|sql|vector|' + "|".join(routes) + '","reason":"<one sentence>"}'
    if keys:
        fmt += " Optional extra keys: " + "; ".join(keys) + "."
    return {"lines": "\n".join(lines), "rules": rules, "today": today, "format": fmt}


def plan(r: dict) -> list[str] | None:
    """The router's answer -> the list of tools to run, or None when the normal (pre-existing) pipeline should handle it."""
    on = set(S.enabled_routes())
    route = r.get("route")
    listed = [t for t in dict.fromkeys(r.get("tools") or []) if isinstance(t, str) and (t in on or t == "vector")]
    if route in on:
        return [route] + [t for t in listed if t != route]
    extra = [t for t in listed if t != "vector"]
    if route == "vector" and extra:
        return ["vector"] + extra
    return None


def ordered(tools: list[str]) -> list[str]:
    return [t for t in ALL_TOOLS if t in tools]