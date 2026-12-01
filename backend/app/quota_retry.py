"""Helpers for retrying transient Google API quota and service errors."""
from __future__ import annotations

import random
import re
from typing import Any

_RETRY_DELAY_PATTERNS = (
    re.compile(r"retryDelay\s*[\"']?\s*:\s*[\"']?(\d+(?:\.\d+)?)s", re.I),
    re.compile(r"retry\s+in\s+(\d+(?:\.\d+)?)\s*s", re.I),
    re.compile(r"retryDelay\s*[=:]\s*(\d+(?:\.\d+)?)s", re.I),
)


def status_code(exc: BaseException) -> int | None:
    """Extract an HTTP/gRPC status code from common google-genai exceptions."""
    for attr in ("code", "status_code", "http_status"):
        value: Any = getattr(exc, attr, None)
        if callable(value):
            try:
                value = value()
            except Exception:
                value = None
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass

    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def retry_after_seconds(exc: BaseException) -> float | None:
    """Read RetryInfo.retryDelay when the Google API includes it in the error body."""
    message = str(exc)
    for pattern in _RETRY_DELAY_PATTERNS:
        match = pattern.search(message)
        if match:
            try:
                return max(0.0, float(match.group(1)))
            except ValueError:
                continue
    return None


def is_transient_google_error(exc: BaseException) -> bool:
    code = status_code(exc)
    if code in {408, 429, 500, 502, 503, 504}:
        return True
    message = str(exc).upper()
    return any(token in message for token in (
        "RESOURCE_EXHAUSTED",
        "RATE_LIMIT_EXCEEDED",
        "TOO MANY REQUESTS",
        "UNAVAILABLE",
        "DEADLINE_EXCEEDED",
        "INTERNAL SERVER ERROR",
    ))


def fallback_backoff(attempt: int, base_seconds: float = 2.0, max_seconds: float = 60.0) -> float:
    """Exponential backoff with small jitter when the API gives no RetryInfo."""
    nominal = min(max_seconds, base_seconds * (2 ** max(0, attempt)))
    return nominal + random.uniform(0.0, min(1.0, nominal * 0.15))
