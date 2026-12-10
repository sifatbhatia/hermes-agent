"""Live browser viewport streaming and interactive takeover HTTP routes for Interfrange."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from browser.live_view import LIVE_BROWSER


def _int_param(raw: str | None) -> int | None:
    try:
        return int(raw) if raw not in (None, "") else None
    except ValueError:
        return None


def register_browser_routes(routes: list[Route]) -> None:
    async def list_live(req: Request) -> JSONResponse:
        sessions = await asyncio.to_thread(LIVE_BROWSER.list_sessions)
        return JSONResponse({"sessions": sessions})

    async def get_status(req: Request) -> JSONResponse:
        session_id = req.path_params["session_id"]
        status = await asyncio.to_thread(LIVE_BROWSER.get_status, session_id)
        if status is None:
            return JSONResponse({"error": "no live browser for session", "active": False, "browserOpen": False}, status_code=404)
        return JSONResponse(status)

    async def get_frame(req: Request) -> Response:
        session_id = req.path_params["session_id"]
        q = req.query_params
        refresh = q.get("refresh") in ("1", "true", "yes")
        # Long-poll: ?after=<seq>&wait=<ms> holds the request until a newer frame exists, so a
        # viewer gets each frame as it is captured instead of polling on a timer.
        after = _int_param(q.get("after"))
        wait_ms = _int_param(q.get("wait")) or 0
        frame = await asyncio.to_thread(
            LIVE_BROWSER.get_frame, session_id, refresh=refresh, after=after, wait=max(0, wait_ms) / 1000.0)
        if frame is None:
            return Response(status_code=204)
        data, mime, seq = frame
        etag = f'"bf-{seq}"'
        unchanged = (after is not None and seq <= after) or req.headers.get("if-none-match") == etag
        if unchanged:
            return Response(status_code=304, headers={
                "ETag": etag, "Cache-Control": "no-cache", "X-Browser-Seq": str(seq)})
        # ?w=<px> serves a downscaled copy for small viewers (phone cards); clicks use normalized
        # coordinates, so the scale never affects takeover accuracy.
        max_width = _int_param(q.get("w"))
        if max_width and max_width > 0:
            data, mime = await asyncio.to_thread(LIVE_BROWSER.scale_frame, data, mime, seq, max_width)
        return Response(
            content=data,
            media_type=mime,
            headers={
                "ETag": etag,
                "Cache-Control": "no-cache, no-store",
                "X-Browser-Seq": str(seq),
            },
        )

    async def stream_mjpeg(req: Request) -> StreamingResponse:
        session_id = req.path_params["session_id"]

        async def gen() -> AsyncIterator[bytes]:
            last_seq = 0
            while not await req.is_disconnected():
                nxt = await asyncio.to_thread(LIVE_BROWSER.wait_next_frame, session_id, last_seq, timeout=1.5)
                if nxt is None:
                    await asyncio.sleep(0.5)
                    continue
                data, mime, seq, _active = nxt
                if seq != last_seq and data:
                    last_seq = seq
                    yield (
                        b"--frame\r\n"
                        + f"Content-Type: {mime}\r\nContent-Length: {len(data)}\r\n\r\n".encode("ascii")
                        + data
                        + b"\r\n"
                    )
                else:
                    await asyncio.sleep(0.25)

        return StreamingResponse(
            gen(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-cache, no-store", "Connection": "keep-alive"},
        )

    async def post_input(req: Request) -> JSONResponse:
        session_id = req.path_params["session_id"]
        try:
            payload: dict[str, Any] = await req.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        try:
            status = await asyncio.to_thread(LIVE_BROWSER.dispatch_input, session_id, payload)
            return JSONResponse({"ok": True, "status": status})
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    routes.extend([
        Route("/api/browser/live", list_live, methods=["GET"]),
        Route("/api/browser/live/{session_id}/status", get_status, methods=["GET"]),
        Route("/api/browser/live/{session_id}/frame", get_frame, methods=["GET"]),
        Route("/api/browser/live/{session_id}/stream", stream_mjpeg, methods=["GET"]),
        Route("/api/browser/live/{session_id}/input", post_input, methods=["POST"]),
    ])
