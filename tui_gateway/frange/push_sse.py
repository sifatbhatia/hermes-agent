"""Multiplexed SSE push hub (``GET /api/frange/events``) subscribed directly to Hermes
``tui_gateway.server._live_transports`` broadcasts.

When Hermes's ``change_watcher`` emits ``sessions.changed``, ``groups.changed``,
``cron.changed``, or ``platforms.changed``, every connected Windows/iOS/Android client
gets an instant SSE frame so they no longer need aggressive 15s polling loops.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, AsyncIterator

_EVENT_TO_KIND = {
    "sessions.changed": "sessions",
    "groups.changed": "rooms",
    "cron.changed": "automation",
    "platforms.changed": "machines",
    "skills.changed": "bots",
    "profiles.changed": "bots",
    "bot_presence.changed": "presence",
}


class FrangePushHub:
    """Thread-safe fan-out from synchronous ``tui_gateway.server`` broadcasts to async SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()
        self._registered = False
        self._transport: Any = None
        self._on_invalidate: list[Any] = []

    def on_invalidate(self, cb) -> None:
        self._on_invalidate.append(cb)

    def ensure_hooked(self) -> None:
        if self._registered:
            return
        try:
            from tui_gateway import server as gw_server

            hub = self

            class _BroadcastSink:
                """Minimal Transport duck-type receiving ``_broadcast_global_event`` frames."""

                def write(self, frame: dict[str, Any] | str | bytes) -> bool:
                    hub._handle_frame(frame)
                    return True

                def close(self) -> None:
                    pass

            sink = _BroadcastSink()
            register_fn = getattr(gw_server, "register_live_transport", None) or getattr(gw_server, "_register_transport", None)
            if callable(register_fn):
                register_fn(sink)
            else:
                with gw_server._live_transports_lock:
                    gw_server._live_transports.add(sink)
            self._transport = sink
            self._registered = True
        except Exception:
            pass

    def close(self) -> None:
        if not self._registered or self._transport is None:
            return
        try:
            from tui_gateway import server as gw_server
            unregister_fn = getattr(gw_server, "unregister_live_transport", None) or getattr(gw_server, "_unregister_transport", None)
            if callable(unregister_fn):
                unregister_fn(self._transport)
            else:
                with gw_server._live_transports_lock:
                    gw_server._live_transports.discard(self._transport)
        except Exception:
            pass
        self._registered = False
        self._transport = None

    def _handle_frame(self, frame: dict[str, Any] | str | bytes) -> None:
        if isinstance(frame, dict):
            data = frame
        else:
            try:
                text = frame.decode("utf-8", errors="ignore") if isinstance(frame, (bytes, bytearray)) else str(frame)
                data = json.loads(text)
            except Exception:
                return
        if not isinstance(data, dict):
            return
        if data.get("method") == "event" and isinstance(data.get("params"), dict):
            data = data["params"]
        ev = str(data.get("event") or data.get("type") or "")
        kind = _EVENT_TO_KIND.get(ev)
        if not kind:
            return
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        self.publish(kind, event=ev, payload=payload)

    def publish(self, kind: str, *, event: str | None = None, payload: dict[str, Any] | None = None) -> None:
        for cb in list(self._on_invalidate):
            try:
                cb(kind)
            except Exception:
                pass
        msg = {
            "kind": kind,
            "event": event or f"{kind}.changed",
            "payload": payload or {},
            "ts": int(time.time() * 1000),
        }
        with self._lock:
            subs = list(self._subscribers)
        for loop, q in subs:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(self._offer, q, msg)
            except RuntimeError:
                pass

    @staticmethod
    def _offer(q: asyncio.Queue[dict[str, Any]], msg: dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            pass

    async def stream(self, request: Any) -> AsyncIterator[str]:
        self.ensure_hooked()
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        entry = (loop, q)
        with self._lock:
            self._subscribers.add(entry)
        try:
            yield f"event: ready\ndata: {json.dumps({'ok': True, 'native': True})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: change\ndata: {json.dumps(msg, separators=(',', ':'))}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            with self._lock:
                self._subscribers.discard(entry)
