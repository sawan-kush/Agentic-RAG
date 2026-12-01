"""Small pieces shared by the tools."""
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any
from fastapi import HTTPException
from app.tools import settings as S


@dataclass
class ToolResult:
    """What one tool hands back to the orchestrator. A tool never raises: a failure is returned in `error`."""
    name: str                                            # vector | database | web | scrape | python
    context: str = ""                                    # text the answer is written from
    sources: list[dict] = field(default_factory=list)    # chips shown under the answer (documents, web pages, SQL, files)
    traces: list[dict] = field(default_factory=list)     # agent-trace steps: {"agent", "detail", "ms"}
    artifacts: list[dict] = field(default_factory=list)  # files/charts, also listed in `sources` with kind="artifact"
    data: Any = None                                     # raw data for a later stage (e.g. SQL rows for the Python step)
    error: str | None = None
    ttl: int | None = None                               # longest time (seconds) an answer built on this may be cached


def step(agent: str, detail: str, started: float) -> dict:
    return {"agent": agent, "detail": detail, "ms": round((time.perf_counter() - started) * 1000)}


def clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit].rstrip() + " …[cut]"


# ------------------------------------------------------------------ per-user rate limit (in memory, per process)
_hits: dict[tuple[str, str], deque] = defaultdict(deque)


def rate_limited(user_id: str, family: str) -> bool:
    """True if this user already used `family` TOOL_RATE_PER_MINUTE times in the last minute (and counts this call).
    In memory on purpose: it needs no Redis, and it protects the free-tier LLM and search budgets."""
    now, q = time.monotonic(), _hits[(user_id, family)]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= S.TOOL_RATE_PER_MINUTE:
        return True
    q.append(now)
    return False


def enforce_rate_limit(user_id: str, family: str) -> None:
    if rate_limited(user_id, family):
        raise HTTPException(429, "You are using this tool very quickly. Please wait a minute and try again.")