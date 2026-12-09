"""Async stale-while-revalidate in-memory cache with in-flight deduplication."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, TypeVar

T = TypeVar("T")


class SwrCache:
    def __init__(self) -> None:
        self._entries: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    async def get(self, key: str, fresh_s: float, stale_s: float, loader: Callable[[], Awaitable[T]]) -> T:
        now = time.monotonic()
        hit = self._entries.get(key)
        if hit is not None:
            age = now - hit[0]
            if age < fresh_s:
                return hit[1]
            if age < stale_s:
                self._ensure_refresh(key, loader)
                return hit[1]
        task = self._ensure_refresh(key, loader)
        return await task

    def _ensure_refresh(self, key: str, loader: Callable[[], Awaitable[T]]) -> asyncio.Task[Any]:
        existing = self._inflight.get(key)
        if existing is not None and not existing.done():
            return existing

        async def _run() -> Any:
            try:
                value = await loader()
                self._entries[key] = (time.monotonic(), value)
                return value
            finally:
                if self._inflight.get(key) is task:
                    self._inflight.pop(key, None)

        task = asyncio.create_task(_run())
        self._inflight[key] = task
        return task

    def invalidate(self, prefix: str) -> None:
        drop = [k for k in self._entries if k == prefix or k.startswith(f"{prefix}:")]
        for k in drop:
            self._entries.pop(k, None)
