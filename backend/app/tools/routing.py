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
        lines.append(f'- "database": asks about the BUSINESS DATA stored in the database tables ({", ".join(S.SQL_ALLOWED_TABLES)}): '
                     f'how many / how much / which / top / list / average / trend questions about sales, products sold, orders, customers, '
                     f'payments, revenue, profit, stock, categories, or anything that is counted or totalled from records '
                     f'(NOT the content of uploaded documents, and NOT general knowledge)')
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
    rules = ('Examples: "how many products did we sell last month" -> database; "what is 17 * 23" or "plot y = x^2" -> python; '
             '"latest news" -> web; "tell me about the Indigo Revolt" -> vector. '
             'If several sources are needed together, also add "tools":[every route to use] ("vector" counts as a source and the list must include "route").')
    today = f"Today is {date.today().isoformat()}.\n" if "web" in routes else ""
    fmt = '{"route":"direct|sql|vector|' + "|".join(routes) + '","reason":"<one sentence>"}'
    if keys:
        fmt += " Optional extra keys: " + "; ".join(keys) + "."
    return {"lines": "\n".join(lines), "rules": rules, "today": today, "format": fmt}


_MONTHS = r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"
_DB_EXPLICIT = re.compile(r"\b(sql|database|supabase|postgres(?:ql)?|my tables?)\b", re.I)
_BIZ = re.compile(r"\b(sales?|sold|sell(?:ing)?|revenue|profit|orders?|customers?|clients?|invoices?|inventory|stock|purchases?|"
                  r"transactions?|products?|employees?|payments?|expenses?|income|salar(?:y|ies))\b", re.I)
_NOW = re.compile(r"\b(?:last|this|past|previous)\s+(?:week|month|quarter|year)\b|\b(?:today|yesterday)\b|\b(?:my|our)\b|"
                  rf"\b{_MONTHS}\b(?!\s*,?\s*1\d{{3}}\b)", re.I)
_AGG = re.compile(r"\b(how (?:many|much)|total|totals|sum|average|avg|mean|count|number of|top\s*\d*|best[- ]selling|worst|highest|lowest|"
                  r"most|least|biggest|largest|smallest|rank(?:ing|ed)?|breakdown|trend|per (?:day|week|month|category|product|city|state)|"
                  r"list|show|which|compare|growth)\b", re.I)
_PRICE = re.compile(r"\b(prices?|pricing|costs?|mrp|in stock|stock level)\b", re.I)
_DOC_WORDS = re.compile(r"\b(documents?|files?|pdfs?|uploads?|uploaded|photos?|images?|chapters?|books?)\b", re.I)
_MATH_WORDS = re.compile(
    r"\b(calculate|compute|evaluate|solve|simplify|integrate|integral|derivative|differentiate|factorial|sqrt|square root|logarithm|"
    r"sine|cosine|tangent|matrix|determinant|eigen\w*|standard deviation|variance|median|permutations?|combinations?|fibonacci|"
    r"primes?|gcd|lcm|histogram|scatter plot|bar chart|pie chart|line chart|"
    r"sum of (?:the )?first|plot(?!\s+of)\b|(?:draw|make|create|generate|show)(?: me)? (?:a |an )?(?:chart|graph|plot)|"
    r"(?:write|give|generate|create)(?: me)?(?: a| an)? (?:python|code|script|program))\b", re.I)
_MATH_EXPR = re.compile(r"\d\s*[+*/^\u00d7\u00f7]\s*\d|\b(?:what(?:'s| is)|whats|find|calc)\s*\(?\d[\d\s.+\-*/^\u00d7\u00f7()%]*\d", re.I)


def hint(query: str) -> list[str] | None:
    """Zero-latency backstop for the LLM router (a regex, no model call). Only called when the router answered \"vector\" or
    \"direct\". Returns the tool routes to use (first one = main route) when the question clearly needs an ENABLED tool, else None."""
    on = set(S.enabled_routes())
    q = query or ""
    found = []
    if "database" in on and not _DOC_WORDS.search(q):
        tables = [t for t in S.SQL_ALLOWED_TABLES if t not in ("documents", "conversations") and re.search(rf"\b{re.escape(t)}\b", q, re.I)]
        if _DB_EXPLICIT.search(q) or tables or (_BIZ.search(q) and (_NOW.search(q) or _AGG.search(q))):
            found.append("database")
        elif _PRICE.search(q):
            found += ["database", "vector"]  # a price / stock question may be in the database OR the documents: ask both, in parallel
    if "python" in on and (_MATH_WORDS.search(q) or _MATH_EXPR.search(q)):
        found.append("python")
    return found or None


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