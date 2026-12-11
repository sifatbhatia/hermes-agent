"""``kanban.*`` RPC handlers — a fenced facade over the kanban kernel (``hermes_cli/kanban_db.py``).

Every read and write goes through the kernel's own functions (or read-only SQL for counts), so
claims, run ownership, dependency edges, block/unblock routing and the ``task_events`` audit log
stay consistent — the RPC surface never exposes raw dispatcher/run internals. Mutations are the
``kanban.mutate`` actions only. The kanban home is the SHARED Hermes root by design (one board
set across profiles), but handlers are still profile-scoped because task creation can resolve
project links through the active profile's ``projects.db`` and the scope binds the correct
runtime context.
"""

from __future__ import annotations

import dataclasses
import logging
import os

from .method_ctx import HandlerRegistry, bind_module

logger = logging.getLogger(__name__)

_registry = HandlerRegistry()
method = _registry.method

_E_KANBAN = 5400          # internal kernel/store failure
_E_KANBAN_ARG = 4400      # invalid params / validation refusal
_E_KANBAN_NOT_FOUND = 4404  # unknown board or task

_MAX_LIMIT = 500
_MAX_TITLE = 500
_MAX_BODY = 64 * 1024
_MAX_COMMENT = 16 * 1024
_MAX_PIPELINE = 50


def _kb():
    from hermes_cli import kanban_db
    return kanban_db


def _resolve_board(params: dict) -> str:
    """Validated board slug (default when omitted); raises ValueError on a bad slug,
    ``_BoardNotFound`` when a named board's DB does not exist (never create one implicitly)."""
    kb = _kb()
    raw = str(params.get("board") or "").strip()
    if not raw:
        return kb.DEFAULT_BOARD
    slug = kb._normalize_board_slug(raw)  # raises ValueError on a malformed slug
    if slug is None:
        return kb.DEFAULT_BOARD
    if slug != kb.DEFAULT_BOARD and not os.path.isfile(kb.kanban_db_path(slug)):
        raise _BoardNotFound(slug)
    return slug


class _BoardNotFound(Exception):
    pass


class _TaskNotFound(Exception):
    pass


def _connect(board: str):
    from hermes_cli import kanban_db_connect as kbc
    return kbc.connect_closing(board=board)


def _task_row(task) -> dict:
    import dataclasses
    row = dataclasses.asdict(task)
    # claim internals are dispatcher-owned; the wire facade never exposes them.
    for private in ("claim_lock", "claim_expires", "worker_pid", "current_run_id"):
        row.pop(private, None)
    return row


def _run_row(run) -> dict:
    import dataclasses
    row = dataclasses.asdict(run)
    for private in ("claim_lock", "claim_expires", "worker_pid"):
        row.pop(private, None)
    return row


def _board_counts(conn) -> dict:
    counts: dict[str, int] = {}
    for row in conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"):
        counts[str(row["status"])] = int(row["n"])
    return counts


def _kanban_method(name: str):
    """Register a kanban RPC with unified error mapping; profile-scoped (see module docstring)."""
    def decorator(fn):
        @method(name)
        @_registry.profile_scoped
        def handler(rid, params: dict) -> dict:
            try:
                return _ok(rid, fn(rid, params if isinstance(params, dict) else {}))
            except _BoardNotFound as e:
                return _err(rid, _E_KANBAN_NOT_FOUND, f"unknown kanban board: {e}")
            except _TaskNotFound as e:
                return _err(rid, _E_KANBAN_NOT_FOUND, f"unknown kanban task: {e}")
            except ValueError as e:
                return _err(rid, _E_KANBAN_ARG, str(e))
            except Exception as e:
                logger.warning("%s failed", name, exc_info=True)
                return _err(rid, _E_KANBAN, str(e))
        return handler
    return decorator


def _get_task_or_raise(conn, kb, task_id: str):
    task = kb.get_task(conn, task_id)
    if task is None:
        raise _TaskNotFound(task_id)
    return task


@_kanban_method("kanban.boards")
def _kanban_boards(rid, params: dict) -> dict:
    from hermes_cli import kanban_db_boards as kbb
    kb = _kb()
    include_archived = params.get("include_archived") is True
    current = kb.get_current_board()
    rows = []
    for meta in kbb.list_boards(include_archived=include_archived):
        slug = str(meta.get("slug") or kb.DEFAULT_BOARD)
        counts: dict[str, int] = {}
        total = 0
        if os.path.isfile(kb.kanban_db_path(slug)):
            try:
                with _connect(slug) as conn:
                    counts = _board_counts(conn)
                    total = sum(counts.values())
            except Exception:
                logger.warning("kanban.boards: counts failed for %s", slug, exc_info=True)
        rows.append({
            "slug": slug,
            "name": str(meta.get("name") or slug),
            "description": str(meta.get("description") or ""),
            "archived": meta.get("archived") is True,
            "counts": counts,
            "total": total,
            "is_current": slug == current,
        })
    return {"boards": rows, "current": current}


@_kanban_method("kanban.list")
def _kanban_list(rid, params: dict) -> dict:
    kb = _kb()
    board = _resolve_board(params)
    limit = params.get("limit")
    limit = min(_MAX_LIMIT, max(1, int(limit))) if isinstance(limit, int) else _MAX_LIMIT
    with _connect(board) as conn:
        tasks = kb.list_tasks(
            conn,
            status=params.get("status") or None,
            assignee=params.get("assignee") or None,
            include_archived=params.get("include_archived") is True,
            limit=limit,
        )
    rows = [_task_row(t) for t in tasks]
    return {"board": board, "tasks": rows, "count": len(rows)}


@_kanban_method("kanban.get")
def _kanban_get(rid, params: dict) -> dict:
    kb = _kb()
    board = _resolve_board(params)
    task_id = str(params.get("task_id") or "").strip()
    if not task_id:
        raise ValueError("task_id is required")
    with _connect(board) as conn:
        import dataclasses
        task = _get_task_or_raise(conn, kb, task_id)
        return {
            "board": board,
            "task": _task_row(task),
            "parents": list(kb.parent_ids(conn, task_id)),
            "children": list(kb.child_ids(conn, task_id)),
            "comments": [dataclasses.asdict(c) for c in kb.list_comments(conn, task_id)],
            "runs": [_run_row(r) for r in kb.list_runs(conn, task_id)],
            "latest_summary": kb.latest_summary(conn, task_id),
        }


def _create_one(conn, kb, *, title, body, assignee, priority, parents, initial_status, triage,
                idempotency_key=None) -> str:
    if not title or not str(title).strip():
        raise ValueError("title is required")
    if len(str(title)) > _MAX_TITLE:
        raise ValueError(f"title exceeds {_MAX_TITLE} characters")
    if body is not None and len(str(body)) > _MAX_BODY:
        raise ValueError(f"body exceeds {_MAX_BODY} bytes")
    kwargs: dict = {
        "title": str(title),
        "body": body,
        "assignee": assignee,
        "created_by": "kanban.create",
        "priority": int(priority) if priority is not None else 0,
        "parents": list(parents or ()),
        "triage": triage is True,
    }
    if initial_status:
        kwargs["initial_status"] = initial_status
    if idempotency_key:
        kwargs["idempotency_key"] = str(idempotency_key)
    return kb.create_task(conn, **kwargs)


@_kanban_method("kanban.create")
def _kanban_create(rid, params: dict) -> dict:
    kb = _kb()
    board = _resolve_board(params)
    batch = params.get("tasks")
    with _connect(board) as conn:
        if isinstance(batch, list) and batch:
            if len(batch) > _MAX_PIPELINE:
                raise ValueError(f"pipeline is capped at {_MAX_PIPELINE} tasks")
            # One outer transaction: ``create_task`` opts into savepoint nesting, so a batch
            # either lands whole or rolls back — never a half-created pipeline.
            from hermes_cli.kanban_db_connect import write_txn
            refs: dict[str, str] = {}
            ids: list[str] = []
            with write_txn(conn):
                for i, entry in enumerate(batch):
                    if not isinstance(entry, dict):
                        raise ValueError(f"tasks[{i}] must be an object")
                    parents = []
                    for parent in entry.get("parents") or []:
                        parent = str(parent)
                        # A sibling ref resolves to the id minted earlier in this batch; anything
                        # else must name an existing task (the kernel validates existence itself).
                        parents.append(refs.get(parent, parent))
                    new_id = _create_one(
                        conn, kb,
                        title=entry.get("title"),
                        body=entry.get("body"),
                        assignee=entry.get("assignee"),
                        priority=entry.get("priority"),
                        parents=parents,
                        initial_status=entry.get("initial_status"),
                        triage=entry.get("triage"),
                    )
                    ref = str(entry.get("ref") or "").strip()
                    if ref:
                        if ref in refs:
                            raise ValueError(f"duplicate pipeline ref: {ref!r}")
                        refs[ref] = new_id
                    ids.append(new_id)
            tasks = [kb.get_task(conn, tid) for tid in ids]
            return {
                "board": board,
                "task_ids": ids,
                "tasks": [_task_row(t) for t in tasks if t is not None],
            }
        title = params.get("title")
        task_id = _create_one(
            conn, kb,
            title=title,
            body=params.get("body"),
            assignee=params.get("assignee"),
            priority=params.get("priority"),
            parents=params.get("parents"),
            initial_status=params.get("initial_status"),
            triage=params.get("triage"),
            idempotency_key=params.get("idempotency_key"),
        )
        task = kb.get_task(conn, task_id)
        return {"board": board, "task_id": task_id, "task": _task_row(task) if task else None}


def _mutate_edit(conn, kb, task_id: str, params: dict) -> dict:
    title, body, priority = params.get("title"), params.get("body"), params.get("priority")
    if title is None and body is None and priority is None:
        raise ValueError("edit requires at least one of title, body, priority")
    if title is not None and (not str(title).strip() or len(str(title)) > _MAX_TITLE):
        raise ValueError(f"title must be non-empty and at most {_MAX_TITLE} characters")
    if body is not None and len(str(body)) > _MAX_BODY:
        raise ValueError(f"body exceeds {_MAX_BODY} bytes")
    if not kb.edit_task(conn, task_id, title=title, body=body,
                        priority=int(priority) if priority is not None else None):
        raise ValueError("edit refused: no change applied (unknown or immutable task)")
    return {"fields": [f for f, v in (("title", title), ("body", body), ("priority", priority)) if v is not None]}


def _mutate_assign(conn, kb, task_id: str, params: dict) -> dict:
    assignee = params.get("assignee")
    if assignee is not None and not str(assignee).strip():
        assignee = None  # empty string unassigns
    if not kb.assign_task(conn, task_id, assignee):
        raise ValueError("assign refused (unknown task or unchanged assignee)")
    return {"assignee": assignee}


def _mutate_comment(conn, kb, task_id: str, params: dict) -> dict:
    text = str(params.get("text") or "").strip()
    if not text:
        raise ValueError("comment text is required")
    if len(text) > _MAX_COMMENT:
        raise ValueError(f"comment exceeds {_MAX_COMMENT} bytes")
    comment_id = kb.add_comment(conn, task_id, "kanban.mutate", text)
    return {"comment_id": comment_id}


def _mutate_archive(conn, kb, task_id: str, params: dict) -> dict:
    if not kb.archive_task(conn, task_id):
        raise ValueError("archive refused (unknown task, already archived, or active run)")
    return {}


def _mutate_block(conn, kb, task_id: str, params: dict) -> dict:
    if not kb.block_task(conn, task_id, reason=params.get("reason"), kind=params.get("kind")):
        raise ValueError("block refused (unknown task or not in a blockable state)")
    return {}


def _mutate_unblock(conn, kb, task_id: str, params: dict) -> dict:
    if not kb.unblock_task(conn, task_id):
        raise ValueError("unblock refused (unknown task or not blocked)")
    return {}


_MUTATIONS = {
    "edit": _mutate_edit,
    "assign": _mutate_assign,
    "comment": _mutate_comment,
    "archive": _mutate_archive,
    "block": _mutate_block,
    "unblock": _mutate_unblock,
}


@_kanban_method("kanban.mutate")
def _kanban_mutate(rid, params: dict) -> dict:
    kb = _kb()
    board = _resolve_board(params)
    task_id = str(params.get("task_id") or "").strip()
    action = str(params.get("action") or "").strip()
    if not task_id:
        raise ValueError("task_id is required")
    mutate = _MUTATIONS.get(action)
    if mutate is None:
        raise ValueError(f"action must be one of {sorted(_MUTATIONS)}")
    with _connect(board) as conn:
        _get_task_or_raise(conn, kb, task_id)
        detail = mutate(conn, kb, task_id, params)  # kernel write_txn commits internally
        task = kb.get_task(conn, task_id)
        return {
            "success": True,
            "action": action,
            "board": board,
            "task": _task_row(task) if task else None,
            "detail": detail or None,
        }


def register(server) -> None:
    """Publish this module's helpers + handlers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
