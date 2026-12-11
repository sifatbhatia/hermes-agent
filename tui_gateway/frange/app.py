"""Starlette ASGI app and Uvicorn listener lifecycle for native Interfrange inside Hermes."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .agui import register_agui_routes
from .auth import load_or_create_token, token_matches
from .auth import companion_data_dir
from .external_agents.service import ExternalAgentService
from .external_agents.terminal import TerminalHost
from .state import get_registry
from .cache import SwrCache
from .push_sse import FrangePushHub
from .routes_automation import register_automation_routes
from .routes_browser import register_browser_routes
from .routes_core import register_core_routes
from .routes_extras import register_extra_routes
from .routes_media import register_media_routes
from .routes_providers import register_provider_routes
from .routes_rooms import register_room_routes
from .routes_threads import register_thread_routes

logger = logging.getLogger("tui_gateway.frange")

_CORS_HEADERS = {
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET, POST, PUT, DELETE, OPTIONS",
    "access-control-allow-headers": "Authorization, Content-Type, Accept, If-None-Match, Range",
    "access-control-expose-headers": "ETag, X-Browser-Seq, Content-Range",
}


@dataclass
class FrangeAPIHandle:
    host: str
    port: int
    server: Any
    task: asyncio.Task[Any]
    hub: FrangePushHub


def create_frange_app(
    runner: Any = None,
    *,
    token: str | None = None,
    port: int = 8788,
) -> tuple[Starlette, FrangePushHub]:
    resolved_token, _cfg = (token, {}) if token else load_or_create_token()
    cache = SwrCache()
    hub = FrangePushHub()
    external_agents = ExternalAgentService(companion_data_dir(), get_registry())
    terminal_host = TerminalHost()
    terminal_lifecycle_lock = asyncio.Lock()
    async def delete_external(record):
        tid = record["threadId"]
        if record.get("agent") == "freebuff":
            async with terminal_lifecycle_lock:
                try:
                    await asyncio.to_thread(terminal_host.stop, tid)
                except ValueError:
                    pass
                get_registry().remove(tid)
        else:
            await asyncio.to_thread(external_agents.remove, tid)
    hub.on_invalidate(lambda kind: cache.invalidate(kind))

    routes: list[Route] = []
    register_core_routes(routes, runner=runner, cache=cache, hub=hub, port=port, token=resolved_token, delete_external=delete_external)
    register_media_routes(routes)
    register_thread_routes(routes, cache=cache, hub=hub, external_agents=external_agents, delete_external=delete_external)
    register_provider_routes(routes, cache=cache)
    register_automation_routes(routes)
    register_room_routes(routes, cache=cache, hub=hub)
    register_browser_routes(routes)
    register_extra_routes(routes, terminal_host, external_agents, terminal_lifecycle_lock)
    register_agui_routes(routes, cache=cache, hub=hub, external_agents=external_agents)

    async def frange_events(req: Request) -> StreamingResponse:
        return StreamingResponse(
            hub.stream(req),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    routes.append(Route("/api/frange/events", frange_events, methods=["GET"]))

    async def auth_and_cors(request: Request, call_next):
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=_CORS_HEADERS)
        if request.url.path != "/health" and request.url.path not in {'/terminal', '/terminal/app.js', '/terminal/xterm.js', '/terminal/fit.js', '/terminal/xterm.css'}:
            hdr = request.headers.get("authorization")
            qtok = request.query_params.get("token")
            if not token_matches(hdr, resolved_token) and not (qtok and token_matches(f"Bearer {qtok}", resolved_token)):
                return JSONResponse({"error": "unauthorized"}, status_code=401, headers=_CORS_HEADERS)
        resp = await call_next(request)
        for k, v in _CORS_HEADERS.items():
            resp.headers.setdefault(k, v)
        return resp

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            external_agents.close()
            await asyncio.to_thread(terminal_host.close)

    app = Starlette(routes=routes, middleware=[Middleware(BaseHTTPMiddleware, dispatch=auth_and_cors)], lifespan=lifespan)
    return app, hub


def _frange_listener_config() -> tuple[bool, str, int]:
    """Read ``frange:`` block from config.yaml or ``HERMES_FRANGE_PORT`` env var.

    Defaults to enabled on ``0.0.0.0:8788`` (coexists cleanly with the legacy Node bridge
    on ``8787``; set ``frange.port: 8787`` or ``HERMES_FRANGE_PORT=8787`` to replace it).
    Set ``HERMES_FRANGE_DISABLED=1`` or ``frange.enabled: false`` to disable.
    """
    if os.environ.get("HERMES_FRANGE_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        return False, "0.0.0.0", 8788
    env_port = os.environ.get("HERMES_FRANGE_PORT", "").strip()
    env_host = os.environ.get("HERMES_FRANGE_HOST", "").strip()
    enabled = True
    host = env_host or "0.0.0.0"
    port = int(env_port) if env_port.isdigit() else 8788
    try:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
        fc = cfg.get("frange")
        if isinstance(fc, dict):
            if fc.get("enabled") is False:
                enabled = False
            if not env_host and isinstance(fc.get("host"), str) and fc["host"].strip():
                host = fc["host"].strip()
            if not env_port and isinstance(fc.get("port"), int) and fc["port"] > 0:
                port = fc["port"]
    except Exception:
        pass
    return enabled, host, port


async def start_frange_listener(runner: Any) -> FrangeAPIHandle | None:
    enabled, host, port = _frange_listener_config()
    if not enabled:
        return None
    try:
        import uvicorn
        app, hub = create_frange_app(runner=runner, port=port)
        hub.ensure_hooked()
        config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        task = asyncio.create_task(server.serve(), name="frange-native-api")
        logger.info("Native Interfrange API listening on http://%s:%d (push SSE + AG-UI)", host, port)
        return FrangeAPIHandle(host=host, port=port, server=server, task=task, hub=hub)
    except Exception:
        logger.warning("Native Interfrange listener failed to start on %s:%d", host, port, exc_info=True)
        return None


async def stop_frange_listener(handle: FrangeAPIHandle | None) -> None:
    if handle is None:
        return
    handle.hub.close()
    handle.server.should_exit = True
    try:
        await asyncio.wait_for(asyncio.shield(handle.task), timeout=5.0)
    except Exception:
        pass
