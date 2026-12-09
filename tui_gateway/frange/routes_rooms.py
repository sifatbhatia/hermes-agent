"""Native Interfrange `/api/rooms*` routes backed directly by Hermes `groups.*` handlers."""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from .cache import SwrCache
from .push_sse import FrangePushHub
from .routes_core import dispatch_rpc


def register_room_routes(app_routes: list, *, cache: SwrCache, hub: FrangePushHub) -> None:
    from starlette.routing import Route

    async def list_rooms(req: Request) -> JSONResponse:
        try:
            limit = min(100, max(1, int(req.query_params.get("limit", "40"))))
            offset = max(0, int(req.query_params.get("offset", "0")))
        except ValueError:
            limit, offset = 40, 0
        inc = req.query_params.get("includeDisbanded") == "1" or req.query_params.get("include_disbanded") == "1"

        async def _load() -> dict[str, Any]:
            caps = await dispatch_rpc("groups.capabilities", {})
            params: dict[str, Any] = {"limit": limit, "offset": offset}
            if inc:
                params["include_disbanded"] = True
            res = await dispatch_rpc("groups.list", params)
            rooms = (res or {}).get("rooms") or []
            return {
                "available": bool((caps or {}).get("driver")),
                "driver": bool((caps or {}).get("driver")),
                "seatableProfiles": (caps or {}).get("seatable_profiles") or [],
                "methods": (caps or {}).get("methods") or [],
                "features": (caps or {}).get("features") or [],
                "maxLogLimit": (caps or {}).get("max_log_limit") or 500,
                "rooms": rooms,
                "nextOffset": (res or {}).get("next_offset"),
            }

        try:
            payload = (
                await cache.get(f"rooms:{limit}", 5.0, 45.0, _load)
                if offset == 0 and not inc
                else await _load()
            )
            return JSONResponse(payload)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def _forward(req: Request, method: str, *, invalidate: bool = False) -> JSONResponse:
        try:
            body = await req.json()
            result = await dispatch_rpc(method, body if isinstance(body, dict) else {})
            if invalidate:
                cache.invalidate("rooms")
                hub.publish("rooms")
            return JSONResponse(result if isinstance(result, dict) else {"result": result})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def rooms_events(req: Request) -> StreamingResponse:
        async def _only_rooms():
            async for chunk in hub.stream(req):
                if chunk.startswith(":") or '"ready"' in chunk or '"kind":"rooms"' in chunk or '"ok": true' in chunk:
                    yield chunk

        return StreamingResponse(
            _only_rooms(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    app_routes.extend([
        Route("/api/rooms", list_rooms, methods=["GET"]),
        Route("/api/rooms", lambda req: _forward(req, "groups.create", invalidate=True), methods=["POST"]),
        Route("/api/rooms/open", lambda req: _forward(req, "groups.state"), methods=["POST"]),
        Route("/api/rooms/send", lambda req: _forward(req, "groups.send", invalidate=True), methods=["POST"]),
        Route("/api/rooms/control", lambda req: _forward(req, "groups.control", invalidate=True), methods=["POST"]),
        Route("/api/rooms/members", lambda req: _forward(req, "groups.members", invalidate=True), methods=["POST"]),
        Route("/api/rooms/rename", lambda req: _forward(req, "groups.rename", invalidate=True), methods=["POST"]),
        Route("/api/rooms/context", lambda req: _forward(req, "groups.context", invalidate=True), methods=["POST"]),
        Route("/api/rooms/disband", lambda req: _forward(req, "groups.disband", invalidate=True), methods=["POST"]),
        Route("/api/rooms/events", rooms_events, methods=["GET"]),
    ])
