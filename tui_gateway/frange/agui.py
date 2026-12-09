"""Phase 2: Native AG-UI SSE turn streaming directly inside Hermes.

Exposes ``GET /copilotkit/info`` and ``POST /copilotkit/agent/hermes/run`` (plus
``POST /copilotkit``) speaking the exact AG-UI event stream Windows, iOS, and Android
clients expect: ``RUN_STARTED``, ``TEXT_MESSAGE_*``, ``TOOL_CALL_*``,
``ACTIVITY_SNAPSHOT`` (for both `` ```ui-spec `` and Hermes ``::widget`` cards),
``CUSTOM hermes.turn.metrics``, and ``RUN_FINISHED``.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, AsyncIterator

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from .cache import SwrCache
from .push_sse import FrangePushHub
from .routes_core import dispatch_rpc
from .widgets import extract_widget_id, split_cards_and_text


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, separators=(',', ':'), ensure_ascii=False)}\n\n"


def _now_ms() -> int:
    return int(time.time() * 1000)


class _InProcessTurnSink:
    """Captures gateway streaming frames for one ``session_id`` into an async queue."""

    def __init__(self, session_id: str, loop: asyncio.AbstractEventLoop) -> None:
        self.session_id = session_id
        self._loop = loop
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def write(self, frame: str | bytes) -> None:
        try:
            text = frame.decode("utf-8", errors="ignore") if isinstance(frame, (bytes, bytearray)) else str(frame)
            data = json.loads(text)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        if data.get("session_id") and data.get("session_id") != self.session_id:
            return
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self.queue.put_nowait, data)

    def close(self) -> None:
        pass


def register_agui_routes(app_routes: list, *, cache: SwrCache, hub: FrangePushHub) -> None:
    from starlette.routing import Route

    async def info(_req: Request) -> JSONResponse:
        return JSONResponse({
            "version": "1.0.0",
            "native": True,
            "agents": {"hermes": {"description": "Native Hermes Gateway (Interfrange Direct)"}},
        })

    async def run_agent(req: Request) -> StreamingResponse:
        body = await req.json()
        thread_id = str(body.get("threadId") or body.get("thread_id") or uuid.uuid4())
        run_id = str(body.get("runId") or body.get("run_id") or uuid.uuid4())
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        last_user = ""
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    last_user = content
                elif isinstance(content, list):
                    last_user = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
                break

        async def _stream() -> AsyncIterator[str]:
            started = time.perf_counter()
            yield _sse({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id, "timestamp": _now_ms()})
            if not last_user.strip():
                yield _sse({"type": "RUN_ERROR", "message": "empty prompt", "timestamp": _now_ms()})
                return

            from tui_gateway import server as gw_server

            loop = asyncio.get_running_loop()
            session_id = thread_id
            sink = _InProcessTurnSink(session_id, loop)
            reg = getattr(gw_server, "_register_transport", None)
            unreg = getattr(gw_server, "_unregister_transport", None)
            if callable(reg):
                reg(sink)
            else:
                with gw_server._live_transports_lock:
                    gw_server._live_transports.add(sink)

            try:
                cache.invalidate("sessions")
                await dispatch_rpc("prompt.submit", {"session_id": session_id, "text": last_user})

                msg_id = f"m-{uuid.uuid4().hex[:10]}"
                buf_text: list[str] = []
                last_widget_id: str | None = None
                model_name: str | None = None
                usage: dict[str, Any] = {}

                while True:
                    if await req.is_disconnected():
                        break
                    try:
                        frame = await asyncio.wait_for(sink.queue.get(), timeout=25.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue

                    ev = str(frame.get("event") or frame.get("type") or "")
                    payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}

                    if ev == "message.delta":
                        delta = payload.get("text")
                        if isinstance(delta, str) and delta:
                            buf_text.append(delta)
                    elif ev == "tool.start":
                        tid = str(payload.get("tool_id") or uuid.uuid4().hex[:8])
                        tname = str(payload.get("name") or "tool")
                        yield _sse({"type": "TOOL_CALL_START", "toolCallId": tid, "toolCallName": f"hermes_{tname}", "parentMessageId": msg_id, "timestamp": _now_ms()})
                        args_txt = payload.get("args_text") or (json.dumps(payload.get("args")) if payload.get("args") else "")
                        if args_txt:
                            yield _sse({"type": "TOOL_CALL_ARGS", "toolCallId": tid, "delta": str(args_txt), "timestamp": _now_ms()})
                        yield _sse({"type": "TOOL_CALL_END", "toolCallId": tid, "timestamp": _now_ms()})
                    elif ev == "tool.complete":
                        tid = str(payload.get("tool_id") or "")
                        res_text = str(payload.get("result_text") or payload.get("summary") or payload.get("result") or "")
                        wid = extract_widget_id(res_text)
                        if wid:
                            last_widget_id = wid
                        if tid:
                            yield _sse({"type": "TOOL_CALL_RESULT", "messageId": f"res-{tid}", "toolCallId": tid, "content": res_text[:20000], "timestamp": _now_ms()})
                    elif ev == "session.usage":
                        if isinstance(payload.get("usage"), dict):
                            usage = payload["usage"]
                        if isinstance(payload.get("model"), str):
                            model_name = payload["model"]
                    elif ev in ("turn.complete", "turn.error", "turn.cancelled"):
                        full_text = "".join(buf_text)
                        pieces = split_cards_and_text(full_text, fallback_widget_id=last_widget_id)
                        part_i = 0
                        for piece in pieces:
                            if piece["kind"] == "text" and piece["text"].strip():
                                pid = msg_id if part_i == 0 else f"{msg_id}-p{part_i}"
                                part_i += 1
                                yield _sse({"type": "TEXT_MESSAGE_START", "messageId": pid, "role": "assistant", "timestamp": _now_ms()})
                                yield _sse({"type": "TEXT_MESSAGE_CONTENT", "messageId": pid, "delta": piece["text"], "timestamp": _now_ms()})
                                yield _sse({"type": "TEXT_MESSAGE_END", "messageId": pid, "timestamp": _now_ms()})
                            elif piece["kind"] == "activity":
                                yield _sse({
                                    "type": "ACTIVITY_SNAPSHOT",
                                    "messageId": f"{msg_id}-ui{piece['index']}",
                                    "activityType": "open-generative-ui",
                                    "content": piece["content"],
                                    "timestamp": _now_ms(),
                                })
                        yield _sse({
                            "type": "CUSTOM",
                            "name": "hermes.turn.metrics",
                            "value": {
                                "durationMs": int((time.perf_counter() - started) * 1000),
                                "model": model_name,
                                "inputTokens": usage.get("input_tokens") or usage.get("prompt_tokens"),
                                "outputTokens": usage.get("output_tokens") or usage.get("completion_tokens"),
                                "cacheReadTokens": usage.get("cache_read_tokens") or usage.get("cached_tokens"),
                            },
                            "timestamp": _now_ms(),
                        })
                        if ev == "turn.error":
                            yield _sse({"type": "RUN_ERROR", "message": str(payload.get("error") or "turn failed"), "timestamp": _now_ms()})
                        else:
                            yield _sse({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id, "timestamp": _now_ms()})
                        hub.publish("sessions")
                        break
            except Exception as exc:
                yield _sse({"type": "RUN_ERROR", "message": str(exc), "timestamp": _now_ms()})
            finally:
                if callable(unreg):
                    unreg(sink)
                else:
                    with gw_server._live_transports_lock:
                        gw_server._live_transports.discard(sink)

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    app_routes.extend([
        Route("/copilotkit/info", info, methods=["GET"]),
        Route("/copilotkit/agent/hermes/run", run_agent, methods=["POST"]),
        Route("/copilotkit", run_agent, methods=["POST"]),
    ])
