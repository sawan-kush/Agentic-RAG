"""Redis-cached, quota-aware Gemini embeddings.

Document embeddings are fetched in small batches, paced against a conservative rolling
per-minute token budget, retried on transient Google errors, and cached immediately after
each successful batch. A later 429 therefore does not discard the cache work already done.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from array import array
from collections import deque
from typing import Awaitable, Callable

from dotenv import load_dotenv
from llama_index.core.base.embeddings.base import BaseEmbedding
from llama_index.core.bridge.pydantic import PrivateAttr

from app import cache
from app.quota_retry import (
    fallback_backoff,
    is_transient_google_error,
    retry_after_seconds,
)

load_dotenv()


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float, minimum: float = 0.1) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


# The user's observed Gemini free-tier embedding quota was 30,000 tokens/minute.
# Keep a 1/3 safety margin for estimation differences and other project usage.
EMBED_TOKENS_PER_MINUTE = _int_env("EMBED_TOKENS_PER_MINUTE", 20_000)
EMBED_BATCH_SIZE = _int_env("EMBED_BATCH_SIZE", 10)
EMBED_BATCH_TOKEN_LIMIT = _int_env("EMBED_BATCH_TOKEN_LIMIT", 6_000)
EMBED_TOKEN_ESTIMATE_BYTES_PER_TOKEN = _float_env(
    "EMBED_TOKEN_ESTIMATE_BYTES_PER_TOKEN", 2.5
)
EMBED_MAX_ATTEMPTS = _int_env("EMBED_MAX_ATTEMPTS", 6)
EMBED_MAX_RETRY_DELAY_SECONDS = _int_env("EMBED_MAX_RETRY_DELAY_SECONDS", 300)
EMBED_RETRY_BASE_SECONDS = _float_env("EMBED_RETRY_BASE_SECONDS", 2.0)

# Shared by sync + async calls in this Python process. The current Compose deployment runs
# one backend process. If you add multiple backend replicas/workers, move this limiter to Redis.
_rate_lock = threading.Lock()
_rate_events: deque[tuple[float, int]] = deque()


class EmbeddingRetryDeferred(RuntimeError):
    """The API requested a wait longer than this worker is configured to hold an upload."""
    status_code = 429
    code = 429


def _estimate_tokens(text: str) -> int:
    byte_count = len(text.encode("utf-8", errors="ignore"))
    return max(1, int((byte_count + EMBED_TOKEN_ESTIMATE_BYTES_PER_TOKEN - 1)
                      // EMBED_TOKEN_ESTIMATE_BYTES_PER_TOKEN))


def _reserve_token_budget(tokens: int) -> None:
    """Reserve estimated tokens in a strict rolling 60-second process-wide window."""
    if tokens > EMBED_TOKENS_PER_MINUTE:
        raise ValueError(
            f"One embedding batch is estimated at {tokens} tokens, above the configured "
            f"per-minute budget of {EMBED_TOKENS_PER_MINUTE}. Reduce chunk size or raise "
            "EMBED_TOKENS_PER_MINUTE only if your Google quota allows it."
        )

    while True:
        wait_seconds = 0.0
        now = time.monotonic()
        with _rate_lock:
            while _rate_events and now - _rate_events[0][0] >= 60.0:
                _rate_events.popleft()
            used = sum(cost for _, cost in _rate_events)
            if used + tokens <= EMBED_TOKENS_PER_MINUTE:
                _rate_events.append((now, tokens))
                return
            oldest = _rate_events[0][0]
            wait_seconds = max(0.25, 60.0 - (now - oldest) + 0.05)
        print(f"[embed] rate limiter waiting {wait_seconds:.1f}s before the next batch")
        time.sleep(wait_seconds)


def _encode(vector: list[float]) -> bytes:
    values = array("f", vector)
    return values.tobytes()


def _decode(raw: bytes) -> list[float] | None:
    try:
        values = array("f")
        values.frombytes(raw)
        return values.tolist()
    except (ValueError, TypeError):
        return None


class CachedEmbedding(BaseEmbedding):
    _inner: BaseEmbedding = PrivateAttr()
    _ns: str = PrivateAttr()

    def __init__(self, inner: BaseEmbedding, namespace: str, **kwargs):
        """`namespace` must change whenever the embedding model or dimensions change."""
        super().__init__(
            model_name=inner.model_name,
            embed_batch_size=EMBED_BATCH_SIZE,
            **kwargs,
        )
        self._inner = inner
        self._ns = namespace

    def _key(self, kind: str, text: str) -> str:
        return cache.key("emb", self._ns, kind, cache.digest(text))

    @staticmethod
    def _split(texts: list[str], raws: list[bytes | None]):
        found = [_decode(raw) if raw is not None else None for raw in raws]
        missing = list(dict.fromkeys(text for text, vector in zip(texts, found)
                                     if vector is None))
        return found, missing

    @staticmethod
    def _batches(texts: list[str]) -> list[list[str]]:
        batches: list[list[str]] = []
        current: list[str] = []
        current_tokens = 0
        for text in texts:
            tokens = _estimate_tokens(text)
            if current and (
                len(current) >= EMBED_BATCH_SIZE
                or current_tokens + tokens > EMBED_BATCH_TOKEN_LIMIT
            ):
                batches.append(current)
                current = []
                current_tokens = 0
            current.append(text)
            current_tokens += tokens
        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _call_sync_with_retry(compute, batch: list[str]) -> list[list[float]]:
        tokens = sum(_estimate_tokens(text) for text in batch)
        for attempt in range(EMBED_MAX_ATTEMPTS):
            _reserve_token_budget(tokens)
            try:
                vectors = compute(batch)
                if len(vectors) != len(batch):
                    raise RuntimeError(
                        f"Embedding API returned {len(vectors)} vectors for {len(batch)} texts"
                    )
                return vectors
            except Exception as exc:
                if not is_transient_google_error(exc) or attempt + 1 >= EMBED_MAX_ATTEMPTS:
                    raise
                server_delay = retry_after_seconds(exc)
                delay = server_delay if server_delay is not None else fallback_backoff(
                    attempt, EMBED_RETRY_BASE_SECONDS
                )
                if delay > EMBED_MAX_RETRY_DELAY_SECONDS:
                    raise EmbeddingRetryDeferred(
                        f"Google requested a {delay:.1f}s retry delay, exceeding the configured "
                        f"maximum wait of {EMBED_MAX_RETRY_DELAY_SECONDS}s. Successfully embedded "
                        "batches have been cached; upload the exact same file again later to resume."
                    ) from exc
                print(
                    f"[embed] transient Gemini error ({type(exc).__name__}); "
                    f"retry {attempt + 1}/{EMBED_MAX_ATTEMPTS - 1} in {delay:.1f}s"
                )
                time.sleep(delay)
        raise RuntimeError("Embedding retry loop ended unexpectedly")

    async def _call_async_with_retry(self, compute, batch: list[str]) -> list[list[float]]:
        tokens = sum(_estimate_tokens(text) for text in batch)
        for attempt in range(EMBED_MAX_ATTEMPTS):
            await asyncio.to_thread(_reserve_token_budget, tokens)
            try:
                vectors = await compute(batch)
                if len(vectors) != len(batch):
                    raise RuntimeError(
                        f"Embedding API returned {len(vectors)} vectors for {len(batch)} texts"
                    )
                return vectors
            except Exception as exc:
                if not is_transient_google_error(exc) or attempt + 1 >= EMBED_MAX_ATTEMPTS:
                    raise
                server_delay = retry_after_seconds(exc)
                delay = server_delay if server_delay is not None else fallback_backoff(
                    attempt, EMBED_RETRY_BASE_SECONDS
                )
                if delay > EMBED_MAX_RETRY_DELAY_SECONDS:
                    raise EmbeddingRetryDeferred(
                        f"Google requested a {delay:.1f}s retry delay, exceeding the configured "
                        f"maximum wait of {EMBED_MAX_RETRY_DELAY_SECONDS}s. Successfully embedded "
                        "batches have been cached; upload the exact same file again later to resume."
                    ) from exc
                print(
                    f"[embed] transient Gemini error ({type(exc).__name__}); "
                    f"retry {attempt + 1}/{EMBED_MAX_ATTEMPTS - 1} in {delay:.1f}s"
                )
                await asyncio.sleep(delay)
        raise RuntimeError("Embedding retry loop ended unexpectedly")

    def _embed(self, kind: str, texts: list[str], compute: Callable[[list[str]], list[list[float]]]):
        keys = [self._key(kind, text) for text in texts]
        found = [_decode(raw) if raw is not None else None for raw in cache.mget(keys)]
        hits = sum(vector is not None for vector in found)
        if hits and kind == "d":
            print(f"[embed] {hits}/{len(texts)} chunk embeddings came from Redis")

        missing = list(dict.fromkeys(text for text, vector in zip(texts, found)
                                     if vector is None))
        by_text: dict[str, list[float]] = {}
        batches = self._batches(missing)

        for index, batch in enumerate(batches, start=1):
            estimated = sum(_estimate_tokens(text) for text in batch)
            print(
                f"[embed] batch {index}/{len(batches)}: {len(batch)} chunks, "
                f"~{estimated} estimated tokens"
            )
            vectors = self._call_sync_with_retry(compute, batch)
            # Cache each successful batch immediately. If a later batch hits quota, this work survives.
            items = {}
            for text, vector in zip(batch, vectors):
                by_text[text] = vector
                items[self._key(kind, text)] = _encode(vector)
            cache.mset(items, cache.EMBED_TTL)

        return [vector if vector is not None else by_text[text]
                for text, vector in zip(texts, found)]

    async def _aembed(self, kind: str, texts: list[str], compute: Callable[[list[str]], Awaitable[list[list[float]]]]):
        keys = [self._key(kind, text) for text in texts]
        raws = await cache.amget(keys)
        found = [_decode(raw) if raw is not None else None for raw in raws]
        hits = sum(vector is not None for vector in found)
        if hits and kind == "d":
            print(f"[embed] {hits}/{len(texts)} chunk embeddings came from Redis")

        missing = list(dict.fromkeys(text for text, vector in zip(texts, found)
                                     if vector is None))
        by_text: dict[str, list[float]] = {}
        batches = self._batches(missing)

        for index, batch in enumerate(batches, start=1):
            estimated = sum(_estimate_tokens(text) for text in batch)
            print(
                f"[embed] async batch {index}/{len(batches)}: {len(batch)} chunks, "
                f"~{estimated} estimated tokens"
            )
            vectors = await self._call_async_with_retry(compute, batch)
            items = {}
            for text, vector in zip(batch, vectors):
                by_text[text] = vector
                items[self._key(kind, text)] = _encode(vector)
            await cache.amset(items, cache.EMBED_TTL)

        return [vector if vector is not None else by_text[text]
                for text, vector in zip(texts, found)]

    def _get_query_embedding(self, query: str) -> list[float]:
        return self._embed("q", [query], lambda texts: [self._inner.get_query_embedding(texts[0])])[0]

    async def _aget_query_embedding(self, query: str) -> list[float]:
        async def compute(texts):
            return [await self._inner.aget_query_embedding(texts[0])]
        return (await self._aembed("q", [query], compute))[0]

    def _get_text_embedding(self, text: str) -> list[float]:
        return self._embed("d", [text], lambda texts: [self._inner.get_text_embedding(texts[0])])[0]

    async def _aget_text_embedding(self, text: str) -> list[float]:
        async def compute(texts):
            return [await self._inner.aget_text_embedding(texts[0])]
        return (await self._aembed("d", [text], compute))[0]

    def _get_text_embeddings(self, texts: list[str]) -> list[list[float]]:
        return self._embed("d", texts, self._inner.get_text_embedding_batch)

    async def _aget_text_embeddings(self, texts: list[str]) -> list[list[float]]:
        return await self._aembed("d", texts, self._inner.aget_text_embedding_batch)
