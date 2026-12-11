"""Native Interfrange `/api/automation*` routes (Cron jobs + Kanban boards).

Both surfaces are thin shims over the canonical gateway RPCs — ``cron.manage`` and the fenced
``kanban.*`` facade (kernel invariants enforced in ``tui_gateway/methods_kanban.py``). Nothing here
reads the kanban SQLite store or the cron ``jobs.json`` directly: the gateway is the writer and
the authority on both, and a direct file read would bypass the kernel's lifecycle rules.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

from starlette.requests import Request
from starlette.responses import JSONResponse

from .state import RpcError, dispatch_rpc

_CRON_ALLOWED: dict[str, set[str]] = {
    "list": {"action", "include_disabled", "profile"},
    "add": {"action", "name", "schedule", "prompt", "deliver", "repeat", "profile", "skills"},
    "remove": {"action", "name", "profile"},
    "pause": {"action", "name", "profile"},
    "resume": {"action", "name", "profile"},
    "get": {"action", "name", "profile"},
    "update": {"action", "name", "schedule", "prompt", "deliver", "repeat", "profile"},
    "duplicate": {"action", "name", "new_name", "profile"},
    "run": {"action", "name", "extra_prompt", "profile"},
}

_KANBAN_CREATE_KEYS = {
    "board", "title", "body", "assignee", "priority", "parents", "initial_status", "triage",
    "idempotency_key", "tasks",
}
_KANBAN_MUTATE_KEYS = {
    "board", "task_id", "action", "title", "body", "priority", "assignee", "text", "reason", "kind",
}
_KANBAN_MUTATE_ACTIONS = {"edit", "assign", "comment", "archive", "block", "unblock"}


def _project_cron(job: dict[str, Any], scoped: str | None) -> dict[str, Any]:
    jid = str(job.get("id") or job.get("job_id") or job.get("name") or "")
    name = str(job.get("name") or jid or "Scheduled job")
    state = str(job.get("state") or ("paused" if job.get("enabled") is False else "active"))
    return {
        "id": f"cron:{jid}",
        "source": "cron",
        "kind": "cron",
        "name": name,
        "title": name,
        "schedule": str(job.get("schedule_display") or job.get("schedule") or ""),
        "prompt": str(job.get("prompt") or job.get("prompt_preview") or ""),
        "status": state,
        "enabled": job.get("enabled") is not False and state != "paused",
        "nextRunAt": job.get("next_run_at"),
        "lastRunAt": job.get("last_run_at"),
        "lastStatus": job.get("last_status"),
        "profile": scoped or job.get("profile"),
        "raw": job,
    }


def _project_kanban_task(task: dict[str, Any], board_slug: str) -> dict[str, Any]:
    tid = str(task.get("id") or "")
    return {
        "id": f"kanban:{board_slug}:{tid}",
        "source": "kanban",
        "kind": "kanban",
        "boardSlug": board_slug,
        "taskId": tid,
        "title": str(task.get("title") or tid),
        "status": str(task.get("status") or "todo"),
        "assignee": task.get("assignee"),
        "priority": task.get("priority"),
        "updatedAt": task.get("completed_at") or task.get("started_at") or task.get("created_at"),
    }


def _err_status(exc: Exception) -> int:
    msg = str(exc).lower()
    if "not found" in msg or "unknown kanban" in msg or "not_found" in msg:
        return 404
    if isinstance(exc, RpcError) and exc.code in (4400, 4404):
        return 400 if exc.code == 4400 else 404
    return 502


async def _kanban_rpc(method: str, params: dict[str, Any], profile: str | None = None) -> dict[str, Any]:
    res = await dispatch_rpc(method, params, profile=profile)
    return res if isinstance(res, dict) else {}


async def _load_kanban_items(include_archived: bool, profile: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(boards, items) for the combined automation view through the kanban.* facade."""
    boards_res = await _kanban_rpc("kanban.boards", {"include_archived": include_archived}, profile=profile)
    boards_raw = boards_res.get("boards") if isinstance(boards_res.get("boards"), list) else []
    boards: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for b in boards_raw:
        if not isinstance(b, dict):
            continue
        slug = str(b.get("slug") or "")
        if not slug:
            continue
        boards.append({
            "slug": slug,
            "title": str(b.get("name") or slug),
            "description": b.get("description") or "",
            "archived": b.get("archived") is True,
            "counts": b.get("counts") if isinstance(b.get("counts"), dict) else {},
            "total": b.get("total") or 0,
            "isCurrent": b.get("is_current") is True,
        })
        try:
            listed = await _kanban_rpc("kanban.list", {"board": slug, "include_archived": include_archived}, profile=profile)
        except Exception:
            continue
        for t in listed.get("tasks") or []:
            if isinstance(t, dict):
                items.append(_project_kanban_task(t, slug))
    return boards, items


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

        kanban_status: dict[str, Any] = {"available": True, "mode": "gateway", "error": None}
        boards: list[dict[str, Any]] = []
        kb_items: list[dict[str, Any]] = []
        try:
            boards, kb_items = await _load_kanban_items(inc_arch, profile)
        except Exception as exc:
            kanban_status["available"] = False
            kanban_status["error"] = str(exc)
        return JSONResponse({
            "items": cron_items + kb_items,
            "sources": {"cron": cron_status, "kanban": kanban_status},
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

    async def kanban_boards(req: Request) -> JSONResponse:
        try:
            profile = (req.query_params.get("profile") or "").strip() or None
            params: dict[str, Any] = {}
            if req.query_params.get("includeArchived") in ("1", "true"):
                params["include_archived"] = True
            res = await _kanban_rpc("kanban.boards", params, profile=profile)
            return JSONResponse({"boards": res.get("boards") or [], "current": res.get("current")})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=_err_status(exc))

    async def kanban_tasks(req: Request) -> JSONResponse:
        try:
            profile = (req.query_params.get("profile") or "").strip() or None
            params: dict[str, Any] = {}
            for key, query_key in (("board", "board"), ("status", "status"), ("assignee", "assignee")):
                value = (req.query_params.get(query_key) or "").strip()
                if value:
                    params[key] = value
            if req.query_params.get("includeArchived") in ("1", "true"):
                params["include_archived"] = True
            res = await _kanban_rpc("kanban.list", params, profile=profile)
            tasks = res.get("tasks") if isinstance(res.get("tasks"), list) else []
            board = str(res.get("board") or params.get("board") or "default")
            return JSONResponse({
                "board": board,
                "count": res.get("count") or len(tasks),
                "tasks": tasks,
                "items": [_project_kanban_task(t, board) for t in tasks if isinstance(t, dict)],
            })
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=_err_status(exc))

    async def kanban_task_detail(req: Request) -> JSONResponse:
        try:
            board_slug = unquote(str(req.path_params.get("board_slug") or "")).strip()
            task_id = unquote(str(req.path_params.get("task_id") or "")).strip()
            if not board_slug or not task_id:
                return JSONResponse({"error": "board and task id are required"}, status_code=400)
            profile = (req.query_params.get("profile") or "").strip() or None
            res = await _kanban_rpc(
                "kanban.get", {"board": board_slug, "task_id": task_id}, profile=profile)
            return JSONResponse({
                "boardSlug": res.get("board") or board_slug,
                "task": res.get("task"),
                "parents": res.get("parents") or [],
                "children": res.get("children") or [],
                "comments": res.get("comments") or [],
                "runs": res.get("runs") or [],
                "latestSummary": res.get("latest_summary"),
            })
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=_err_status(exc))

    async def kanban_create(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                return JSONResponse({"error": "expected a JSON object"}, status_code=400)
            unknown = [k for k in body if k not in _KANBAN_CREATE_KEYS and k != "profile"]
            if unknown:
                return JSONResponse({"error": f"unknown create fields: {', '.join(sorted(unknown))}"}, status_code=400)
            if not body.get("title") and not body.get("tasks"):
                return JSONResponse({"error": "title (single task) or tasks (pipeline) is required"}, status_code=400)
            profile = str(body.get("profile") or "").strip() or None
            payload = {k: v for k, v in body.items() if k in _KANBAN_CREATE_KEYS and v is not None}
            res = await _kanban_rpc("kanban.create", payload, profile=profile)
            return JSONResponse({"ok": True, **res})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=_err_status(exc))

    async def kanban_mutate(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                return JSONResponse({"error": "expected a JSON object"}, status_code=400)
            unknown = [k for k in body if k not in _KANBAN_MUTATE_KEYS and k != "profile"]
            if unknown:
                return JSONResponse({"error": f"unknown mutate fields: {', '.join(sorted(unknown))}"}, status_code=400)
            action = str(body.get("action") or "")
            if action not in _KANBAN_MUTATE_ACTIONS:
                return JSONResponse(
                    {"error": f"action must be one of {sorted(_KANBAN_MUTATE_ACTIONS)}"}, status_code=400)
            if not str(body.get("task_id") or "").strip():
                return JSONResponse({"error": "task_id is required"}, status_code=400)
            profile = str(body.get("profile") or "").strip() or None
            payload = {k: v for k, v in body.items() if k in _KANBAN_MUTATE_KEYS and v is not None}
            res = await _kanban_rpc("kanban.mutate", payload, profile=profile)
            return JSONResponse({"ok": res.get("success") is True, **res})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=_err_status(exc))

    app_routes.extend([
        Route("/api/automation", automation_get, methods=["GET"]),
        Route("/api/automation/cron", automation_cron, methods=["GET", "POST"]),
        Route("/api/automation/kanban/boards", kanban_boards, methods=["GET"]),
        Route("/api/automation/kanban/tasks", kanban_tasks, methods=["GET"]),
        Route("/api/automation/kanban/tasks", kanban_create, methods=["POST"]),
        Route("/api/automation/kanban/mutate", kanban_mutate, methods=["POST"]),
        Route("/api/automation/kanban/tasks/{board_slug}/{task_id}", kanban_task_detail, methods=["GET"]),
    ])
