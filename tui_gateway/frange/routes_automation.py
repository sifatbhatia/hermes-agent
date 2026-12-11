"""Native Interfrange `/api/automation*` routes (Cron jobs + local Kanban boards)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from starlette.requests import Request
from starlette.responses import JSONResponse

from .state import dispatch_rpc

_CRON_ALLOWED: dict[str, set[str]] = {
    "list": {"action", "include_disabled", "profile"},
    "add": {"action", "name", "schedule", "prompt", "deliver", "repeat", "profile", "skills"},
    "remove": {"action", "name", "profile"},
    "pause": {"action", "name", "profile"},
    "resume": {"action", "name", "profile"},
}


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def _project_cron(job: dict[str, Any], scoped: str | None) -> dict[str, Any]:
    jid = str(job.get("id") or job.get("name") or "")
    name = str(job.get("name") or jid or "Scheduled job")
    state = str(job.get("state") or ("paused" if job.get("enabled") is False else "active"))
    return {
        "id": f"cron:{jid}",
        "source": "cron",
        "kind": "cron",
        "name": name,
        "title": name,
        "schedule": str(job.get("schedule_display") or job.get("schedule") or ""),
        "prompt": str(job.get("prompt") or ""),
        "status": state,
        "enabled": job.get("enabled") is not False and state != "paused",
        "nextRunAt": job.get("next_run_at"),
        "lastRunAt": job.get("last_run_at"),
        "lastStatus": job.get("last_status"),
        "profile": scoped or job.get("profile"),
        "raw": job,
    }


def _read_kanban_boards(include_archived: bool = False) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]], str | None]:
    kb_dir = _hermes_home() / "kanban"
    if not kb_dir.is_dir():
        return False, [], [], None
    boards: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    try:
        for entry in sorted(kb_dir.iterdir()):
            if not entry.is_dir():
                continue
            bfile = entry / "board.json"
            if not bfile.is_file():
                continue
            try:
                data = json.loads(bfile.read_text(encoding="utf-8"))
            except Exception:
                continue
            slug = entry.name
            title = str(data.get("title") or slug)
            boards.append({"slug": slug, "title": title})
            tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
            for t in tasks:
                if not isinstance(t, dict):
                    continue
                if not include_archived and t.get("archived") is True:
                    continue
                tid = str(t.get("id") or "")
                items.append({
                    "id": f"kanban:{slug}:{tid}",
                    "source": "kanban",
                    "kind": "kanban",
                    "boardSlug": slug,
                    "boardTitle": title,
                    "taskId": tid,
                    "title": str(t.get("title") or tid),
                    "status": str(t.get("status") or t.get("column") or "todo"),
                    "updatedAt": t.get("updated_at") or t.get("updatedAt"),
                })
        return True, boards, items, None
    except Exception as exc:
        return False, [], [], str(exc)


_BOARD_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


def register_automation_routes(app_routes: list) -> None:
    from starlette.routing import Route

    async def automation_get(req: Request) -> JSONResponse:
        profile = (req.query_params.get("profile") or "").strip() or None
        inc_arch = req.query_params.get("includeArchived") in ("1", "true")

        cron_status: dict[str, Any] = {"available": True, "mode": "gateway", "scoped": profile, "gatewayRunning": True, "error": None}
        cron_items: list[dict[str, Any]] = []
        try:
            params: dict[str, Any] = {"action": "list", "include_disabled": True}
            if profile:
                params["profile"] = profile
            res = await dispatch_rpc("cron.manage", params, profile=profile)
            if isinstance(res, dict) and not res.get("error"):
                scoped = str(res.get("scoped") or "") or profile
                cron_status["scoped"] = scoped
                cron_status["gatewayRunning"] = res.get("gateway_running") if isinstance(res.get("gateway_running"), bool) else True
                jobs = res.get("jobs") if isinstance(res.get("jobs"), list) else []
                cron_items = [_project_cron(j, scoped) for j in jobs if isinstance(j, dict)]
            else:
                cron_status["available"] = False
                cron_status["error"] = str((res or {}).get("error") or "cron unavailable")
        except Exception as exc:
            cron_status["available"] = False
            cron_status["error"] = str(exc)

        kb_avail, boards, kb_items, kb_err = _read_kanban_boards(include_archived=inc_arch)
        return JSONResponse({
            "items": cron_items + kb_items,
            "sources": {
                "cron": cron_status,
                "kanban": {"available": kb_avail, "mode": "local-readonly", "error": kb_err},
            },
            "boards": boards,
        })

    async def automation_cron(req: Request) -> JSONResponse:
        try:
            if req.method == "GET":
                profile = (req.query_params.get("profile") or "").strip() or None
                payload: dict[str, Any] = {"action": "list", "include_disabled": True}
                if profile:
                    payload["profile"] = profile
            else:
                body = await req.json()
                if not isinstance(body, dict):
                    return JSONResponse({"error": "invalid request"}, status_code=400)
                payload = dict(body)

            action = str(payload.get("action") or "")
            allowed = _CRON_ALLOWED.get(action)
            if not allowed or any(k not in allowed for k in payload):
                return JSONResponse({"error": "invalid cron action or parameters"}, status_code=400)

            profile = str(payload.get("profile") or "").strip() or None
            res = await dispatch_rpc("cron.manage", payload, profile=profile)
            if isinstance(res, dict) and (res.get("error") or res.get("success") is False):
                return JSONResponse({"error": str(res.get("error") or "cron action failed")}, status_code=502)
            scoped = str((res or {}).get("scoped") or "") or profile
            jobs = res.get("jobs") if isinstance(res, dict) and isinstance(res.get("jobs"), list) else None
            return JSONResponse({
                "source": "cron",
                "scoped": scoped,
                "gatewayRunning": res.get("gateway_running") if isinstance(res, dict) and isinstance(res.get("gateway_running"), bool) else True,
                "jobs": jobs,
                "items": [_project_cron(j, scoped) for j in jobs if isinstance(j, dict)] if jobs is not None else None,
                "result": res,
            })
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def kanban_task_detail(req: Request) -> JSONResponse:
        board_slug = unquote(str(req.path_params.get("board_slug") or "")).strip()
        task_id = unquote(str(req.path_params.get("task_id") or "")).strip()
        if not board_slug or not _BOARD_SLUG_RE.match(board_slug) or ".." in board_slug:
            return JSONResponse({"error": "invalid board slug"}, status_code=400)
        kb_root = (_hermes_home() / "kanban").resolve()
        bfile = (kb_root / board_slug / "board.json").resolve()
        try:
            bfile.relative_to(kb_root)
        except ValueError:
            return JSONResponse({"error": "invalid board slug"}, status_code=400)
        if not bfile.is_file():
            return JSONResponse({"error": "board not found"}, status_code=404)
        try:
            data = json.loads(bfile.read_text(encoding="utf-8"))
            for t in data.get("tasks") or []:
                if isinstance(t, dict) and str(t.get("id") or "") == task_id:
                    return JSONResponse({"boardSlug": board_slug, "task": t})
            return JSONResponse({"error": "task not found"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    app_routes.extend([
        Route("/api/automation", automation_get, methods=["GET"]),
        Route("/api/automation/cron", automation_cron, methods=["GET", "POST"]),
        Route("/api/automation/kanban/tasks/{board_slug}/{task_id}", kanban_task_detail, methods=["GET"]),
    ])
