"""Native Interfrange `/api/rooms*` routes backed directly by Hermes `groups.*` handlers,
with full attachment upload/download, `MEDIA:` rewriting, and SSE push events.
"""

from __future__ import annotations

import base64
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .cache import SwrCache
from .push_sse import FrangePushHub
from .routes_media import rewrite_agent_media
from .state import dispatch_rpc


def _rewrite_room_payload(payload: Any) -> Any:
    """Rewrite standalone `MEDIA:<path>` tags inside room log messages so images render inline."""
    if not isinstance(payload, dict):
        return payload
    for key in ("messages", "log", "events", "entries"):
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            for field in ("text", "content", "body"):
                val = row.get(field)
                if isinstance(val, str) and ("MEDIA:" in val or "](/" in val or "](C:" in val):
                    row[field] = rewrite_agent_media(val)
    return payload


async def serve_room_attachment_by_media_id(req: Request, media_id: str) -> Response | None:
    """Serve `rm_<room_id>__<attachment_id>` media aliases via `groups.attachment.get`."""
    rest = media_id[3:]
    if "__" not in rest:
        return None
    room_id, att_id = rest.split("__", 1)
    try:
        res = await dispatch_rpc("groups.attachment.get", {"room_id": room_id, "attachment_id": att_id})
        if not isinstance(res, dict) or not res.get("content_base64"):
            return None
        raw = base64.b64decode(str(res["content_base64"]))
        mime = str(res.get("mime_type") or res.get("content_type") or "application/octet-stream")
        etag = f'"rm-{room_id}-{att_id}-{len(raw)}"'
        if req.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=31536000, immutable"})
        return Response(
            content=raw,
            status_code=200,
            media_type=mime,
            headers={"ETag": etag, "Cache-Control": "private, max-age=31536000, immutable"},
        )
    except Exception:
        return None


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

    async def _forward(req: Request, method: str, *, invalidate: bool = False, rewrite_media: bool = False) -> JSONResponse:
        try:
            body = await req.json()
            result = await dispatch_rpc(method, body if isinstance(body, dict) else {})
            if rewrite_media:
                result = _rewrite_room_payload(result)
            if invalidate:
                cache.invalidate("rooms")
                hub.publish("rooms")
            return JSONResponse(result if isinstance(result, dict) else {"result": result})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def upload_attachment(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                return JSONResponse({"error": "invalid body"}, status_code=400)
            params = {
                "room_id": str(body.get("roomId") or body.get("room_id") or ""),
                "filename": str(body.get("filename") or body.get("name") or "file"),
                "mime_type": str(body.get("mimeType") or body.get("mime_type") or "application/octet-stream"),
                "content_base64": str(body.get("base64") or body.get("content_base64") or ""),
            }
            res = await dispatch_rpc("groups.attachment.upload", params)
            return JSONResponse(res if isinstance(res, dict) else {"result": res})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def download_attachment(req: Request) -> Response:
        room_id = (req.query_params.get("roomId") or req.query_params.get("room_id") or "").strip()
        att_id = (req.query_params.get("attachmentId") or req.query_params.get("attachment_id") or "").strip()
        if not room_id or not att_id:
            return JSONResponse({"error": "roomId and attachmentId required"}, status_code=400)
        resp = await serve_room_attachment_by_media_id(req, f"rm_{room_id}__{att_id}")
        if resp is None:
            return JSONResponse({"error": "attachment not found"}, status_code=404)
        return resp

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
        Route("/api/rooms/open", lambda req: _forward(req, "groups.state", rewrite_media=True), methods=["POST"]),
        Route("/api/rooms/send", lambda req: _forward(req, "groups.send", invalidate=True), methods=["POST"]),
        Route("/api/rooms/attachment/upload", upload_attachment, methods=["POST"]),
        Route("/api/rooms/attachment", download_attachment, methods=["GET"]),
        Route("/api/rooms/control", lambda req: _forward(req, "groups.control", invalidate=True), methods=["POST"]),
        Route("/api/rooms/members", lambda req: _forward(req, "groups.members", invalidate=True), methods=["POST"]),
        Route("/api/rooms/rename", lambda req: _forward(req, "groups.rename", invalidate=True), methods=["POST"]),
        Route("/api/rooms/context", lambda req: _forward(req, "groups.context", invalidate=True), methods=["POST"]),
        Route("/api/rooms/disband", lambda req: _forward(req, "groups.disband", invalidate=True), methods=["POST"]),
        Route("/api/rooms/events", rooms_events, methods=["GET"]),
    ])
