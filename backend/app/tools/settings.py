"""Feature flags and limits for the optional tools. Every tool is OFF unless its flag is switched on in .env,
and each one is independent: turning one on never turns another on.

With every flag off, the router prompt and the pipeline behave exactly as they did before these tools existed."""
import os, re, uuid
from dotenv import load_dotenv

load_dotenv()


def _flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    return default if not raw else raw in ("1", "true", "yes", "on")


def _int(name: str, default: int, lo: int = 0, hi: int = 10**9) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name, "").strip() or default)))
    except ValueError:
        return default


def _float(name: str, default: float, lo: float = 0.0, hi: float = 10**6) -> float:
    try:
        return max(lo, min(hi, float(os.getenv(name, "").strip() or default)))
    except ValueError:
        return default


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip().lower() for x in (os.getenv(name) or default).split(",") if x.strip()]


# ------------------------------------------------------------------
# SQL: Text-to-SQL on Supabase PostgreSQL
# ------------------------------------------------------------------

SQL_ALLOWED_TABLES = _list("SQL_ALLOWED_TABLES")
SQL_ENABLED = _flag("ENABLE_SQL_TOOL") and bool(SQL_ALLOWED_TABLES)

SQL_MAX_ROWS = _int("SQL_MAX_ROWS", 200, 1, 1000)
SQL_TIMEOUT_S = _int("SQL_TIMEOUT_SECONDS", 10, 1, 30)
SQL_ALLOW_NON_RLS = _flag("SQL_ALLOW_TABLES_WITHOUT_RLS")
SQL_SCHEMA_TTL = _int("SQL_SCHEMA_CACHE_TTL", 600, 0, 86400)


# Only explicitly approved Supabase Auth user IDs (UUIDs) can use the business Text-to-SQL tool.
#
# Configure SQL_TOOL_ALLOWED_USER_IDS in the BACKEND environment only (Render -> Environment, or backend/.env):
#   SQL_TOOL_ALLOWED_USER_IDS=3f2b8c1e-...,9a7d41b0-...      (comma, space or newline separated; upper/lower case both fine)
# Empty list = nobody is authorized (fail closed). Never expose it through NEXT_PUBLIC_* variables.
# Changing it needs a restart of the backend (Render restarts the service by itself when you save an environment variable).

# The one message every unauthorized user gets, word for word.
SQL_DENIED_MESSAGE = "You don't have permission to access this data. Please request access from the administrator."


def canonical_user_id(value) -> str:
    """The lower-case, hyphenated form of a UUID ('{ABC...}' and 'abc...' without hyphens work too); anything else, lower-cased."""
    text = str(value or "").strip().strip("{}").lower()
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _uuid_set(name: str) -> set[str]:
    out: set[str] = set()
    for raw in re.split(r"[,;\s]+", os.getenv(name) or ""):
        if not raw:
            continue
        canon = canonical_user_id(raw)
        try:
            uuid.UUID(canon)
        except ValueError:
            print(f"[sql] ignoring {name} entry that is not a UUID: {raw[:12]!r}...")
            continue
        out.add(canon)
    return out


SQL_TOOL_ALLOWED_USER_IDS = _uuid_set("SQL_TOOL_ALLOWED_USER_IDS")

if SQL_ENABLED and not SQL_TOOL_ALLOWED_USER_IDS:
    print("[sql] the SQL tool is enabled but SQL_TOOL_ALLOWED_USER_IDS is empty: nobody can use it until you add a user UUID.")


def sql_user_allowed(user_id: str) -> bool:
    """True only when this verified Supabase Auth user id is on the allow-list. Called on the server before the tool is chosen,
    again when the tool starts, and again right before a query is sent to the database."""
    return bool(user_id) and canonical_user_id(user_id) in SQL_TOOL_ALLOWED_USER_IDS


# ------------------------------------------------------------------
# Python sandbox (separate hardened container)
# ------------------------------------------------------------------

SANDBOX_URL = os.getenv("SANDBOX_URL", "").strip().rstrip("/")
SANDBOX_TOKEN = os.getenv("SANDBOX_TOKEN", "").strip()

PYTHON_ENABLED = _flag("ENABLE_PYTHON_TOOL") and bool(SANDBOX_URL)

PYTHON_TIMEOUT_S = _int("PYTHON_TIMEOUT_SECONDS", 20, 2, 60)
PYTHON_MAX_REPAIRS = _int("PYTHON_MAX_REPAIRS", 1, 0, 2)
SANDBOX_CLIENT_CONCURRENCY = _int("SANDBOX_CLIENT_CONCURRENCY", 2, 1, 8)


# ------------------------------------------------------------------
# Web search and scraping
# ------------------------------------------------------------------

WEB_SEARCH_ENABLED = _flag("ENABLE_WEB_SEARCH")
WEB_SCRAPE_ENABLED = _flag("ENABLE_WEB_SCRAPE")

WEB_SEARCH_PROVIDERS = _list("WEB_SEARCH_PROVIDERS", "ddgs")
SEARXNG_URL = os.getenv("SEARXNG_URL", "").strip().rstrip("/")

WEB_RESULTS = _int("WEB_SEARCH_RESULTS", 5, 1, 10)
WEB_FETCH_TOP = _int("WEB_FETCH_TOP", 3, 0, 5)

WEB_FETCH_TIMEOUT_S = _float(
    "WEB_FETCH_TIMEOUT_SECONDS", 6.0, 1.0, 30.0
)

WEB_PAGE_CHARS = _int("WEB_PAGE_CHARS", 3500, 500, 20000)
WEB_MAX_BYTES = _int(
    "WEB_MAX_BYTES",
    2 * 1024 * 1024,
    50_000,
    10 * 1024 * 1024
)

WEB_USER_AGENT = os.getenv(
    "WEB_USER_AGENT",
    "AgenticRAG-Bot/1.0 (+personal research assistant)"
).strip()

WEB_RESPECT_ROBOTS = _flag("WEB_RESPECT_ROBOTS", True)

WEB_ALLOWED_PORTS = {
    int(p)
    for p in _list("WEB_ALLOWED_PORTS", "80,443,8080,8443")
    if p.isdigit()
}

WEB_ALLOW_PRIVATE_NETWORKS = _flag("WEB_ALLOW_PRIVATE_NETWORKS")
WEB_CACHE_TTL = _int("WEB_CACHE_TTL", 600, 0, 86400)

CRAWL_MAX_PAGES = _int("CRAWL_MAX_PAGES", 10, 1, 30)
CRAWL_MAX_DEPTH = _int("CRAWL_MAX_DEPTH", 2, 0, 3)

CRAWL_DELAY_S = _float("CRAWL_DELAY_SECONDS", 0.5, 0.0, 10.0)
CRAWL_TIMEOUT_S = _int("CRAWL_TIMEOUT_SECONDS", 60, 5, 180)
CHAT_CRAWL_PAGES = _int("CHAT_CRAWL_PAGES", 5, 1, 10)


# ------------------------------------------------------------------
# Shared settings
# ------------------------------------------------------------------

TOOL_RATE_PER_MINUTE = _int("TOOL_RATE_PER_MINUTE", 20, 1, 1000)

ARTIFACT_MAX_BYTES = _int(
    "ARTIFACT_MAX_BYTES",
    2 * 1024 * 1024,
    10_000,
    10 * 1024 * 1024
)

TTL_DATABASE = 60
TTL_WEB = 300
TTL_SCRAPE = 300

TOOL_ROUTES = ("database", "python", "web", "scrape")


def enabled_routes() -> list[str]:
    """Return currently enabled optional tool routes."""
    return [
        route
        for route, enabled in (
            ("database", SQL_ENABLED),
            ("python", PYTHON_ENABLED),
            ("web", WEB_SEARCH_ENABLED),
            ("scrape", WEB_SCRAPE_ENABLED),
        )
        if enabled
    ]


def any_enabled() -> bool:
    return bool(enabled_routes())


def status() -> dict:
    """Return optional-tool configuration status."""
    return {
        "sql": SQL_ENABLED,
        "python": PYTHON_ENABLED,
        "web_search": WEB_SEARCH_ENABLED,
        "web_scrape": WEB_SCRAPE_ENABLED,
        "crawl_max_pages": CRAWL_MAX_PAGES,
    }