"""Native compatibility handlers for optional ACP agents & terminal endpoints."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse


def register_extra_routes(app_routes: list) -> None:
    from starlette.routing import Route

    async def list_agents(_req: Request) -> JSONResponse:
        return JSONResponse({"agents": []})

    async def list_agent_threads(_req: Request) -> JSONResponse:
        return JSONResponse({"threads": []})

    async def create_agent_thread(_req: Request) -> JSONResponse:
        return JSONResponse({"error": "External ACP coding agents are not enabled in native Hermes mode."}, status_code=501)

    async def terminal_unavailable(_req: Request) -> JSONResponse:
        return JSONResponse({"running": False, "available": False, "error": "Embedded PTY terminal is not enabled in native Hermes mode."}, status_code=200)

    app_routes.extend([
        Route("/api/agents", list_agents, methods=["GET"]),
        Route("/api/agents/threads", list_agent_threads, methods=["GET"]),
        Route("/api/agents/threads", create_agent_thread, methods=["POST"]),
        Route("/api/terminal/output", terminal_unavailable, methods=["GET"]),
        Route("/api/terminal/start", terminal_unavailable, methods=["POST"]),
        Route("/api/terminal/restart", terminal_unavailable, methods=["POST"]),
        Route("/api/terminal/input", terminal_unavailable, methods=["POST"]),
        Route("/api/terminal/resize", terminal_unavailable, methods=["POST"]),
    ])
