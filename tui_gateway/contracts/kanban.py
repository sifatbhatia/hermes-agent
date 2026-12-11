"""Shared kanban board RPCs (``kanban.*``).

Handlers: ``tui_gateway/methods_kanban.py``. Row shapes serialize the kernel dataclasses in
``hermes_cli/kanban_db.py`` (``Task`` / ``Run`` / ``Comment``); they are open models because the
kernel owns the closed set and may add columns. The RPC surface is a fenced facade: mutation
goes through ``kanban.mutate`` actions only — raw dispatcher/run internals are never exposed.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from .base import JsonValue, Result
from .common import OpenModel, ProfileParams
from .registry import method

# ── shared row shapes ─────────────────────────────────────────────────────────────────────────


class KanbanBoard(OpenModel):
    """One board row: metadata from ``kanban_db_boards.list_boards`` plus per-status counts."""

    slug: str
    name: str
    description: str | None = None
    archived: bool = False
    counts: dict[str, int] = {}
    total: int = 0
    is_current: bool = False


class KanbanTask(OpenModel):
    """``hermes_cli/kanban_db.py::Task`` serialized; open because the kernel owns the row."""

    id: str
    title: str
    body: str | None = None
    assignee: str | None = None
    status: str
    priority: int = 0
    created_by: str | None = None
    created_at: int | None = None
    started_at: int | None = None
    completed_at: int | None = None
    result: str | None = None
    board: str | None = None
    project_id: str | None = None
    branch_name: str | None = None
    workspace_kind: str | None = None
    consecutive_failures: int | None = None
    last_failure_error: str | None = None


class KanbanRun(OpenModel):
    """``hermes_cli/kanban_db.py::Run`` serialized."""

    id: int
    task_id: str
    profile: str | None = None
    status: str | None = None
    started_at: int | None = None
    ended_at: int | None = None
    outcome: str | None = None
    summary: str | None = None
    error: str | None = None


class KanbanComment(OpenModel):
    """``hermes_cli/kanban_db.py::Comment`` serialized."""

    id: int
    task_id: str
    author: str
    body: str
    created_at: int


# ── kanban.boards ─────────────────────────────────────────────────────────────────────────────


class KanbanBoardsParams(ProfileParams):
    include_archived: bool | None = None


class KanbanBoardsResult(Result):
    boards: list[KanbanBoard]
    current: str | None = None


method("kanban.boards", params=KanbanBoardsParams, result=KanbanBoardsResult,
       doc="List the shared kanban boards (default + named) with per-status task counts.")


# ── kanban.list ───────────────────────────────────────────────────────────────────────────────


class KanbanListParams(ProfileParams):
    board: str | None = None
    status: str | None = None
    assignee: str | None = None
    include_archived: bool | None = None
    limit: int | None = Field(default=None, ge=1, le=1000)


class KanbanListResult(Result):
    board: str
    tasks: list[KanbanTask]
    count: int


method("kanban.list", params=KanbanListParams, result=KanbanListResult,
       doc="List tasks on one board, optionally filtered by status/assignee; archived rows are "
           "excluded unless include_archived.")


# ── kanban.get ────────────────────────────────────────────────────────────────────────────────


class KanbanGetParams(ProfileParams):
    task_id: str = Field(min_length=1)
    board: str | None = None


class KanbanGetResult(Result):
    board: str
    task: KanbanTask
    parents: list[str]
    children: list[str]
    comments: list[KanbanComment]
    runs: list[KanbanRun]
    latest_summary: str | None = None


method("kanban.get", params=KanbanGetParams, result=KanbanGetResult,
       doc="Full detail of one task: body, result, dependency links, comments and run history.")


# ── kanban.create ─────────────────────────────────────────────────────────────────────────────


class KanbanCreateTaskInput(OpenModel):
    """One entry of a dependency-linked pipeline (``tasks``). ``ref`` is a client-chosen key
    sibling entries may cite in ``parents`` to wire the graph before ids exist."""

    ref: str | None = None
    title: str = Field(min_length=1)
    body: str | None = None
    assignee: str | None = None
    priority: int | None = None
    parents: list[str] | None = None
    initial_status: Literal["running", "blocked"] | None = None
    triage: bool | None = None


class KanbanCreateParams(ProfileParams):
    board: str | None = None
    title: str | None = None
    body: str | None = None
    assignee: str | None = None
    priority: int | None = None
    parents: list[str] | None = None
    initial_status: Literal["running", "blocked"] | None = None
    triage: bool | None = None
    idempotency_key: str | None = None
    #: Pipeline batch: entries are created in order, each ``parents`` entry resolving either an
    #: existing task id or a sibling ``ref``. Exactly one of ``title`` / ``tasks`` is required.
    tasks: list[KanbanCreateTaskInput] | None = None


class KanbanCreateResult(Result):
    board: str
    #: Single-task create.
    task_id: str | None = None
    task: KanbanTask | None = None
    #: Pipeline create, in input order.
    task_ids: list[str] | None = None
    tasks: list[KanbanTask] | None = None


method("kanban.create", params=KanbanCreateParams, result=KanbanCreateResult,
       doc="Create one task or a dependency-linked pipeline through the kanban kernel, which "
           "enforces claim, dependency and lifecycle invariants.")


# ── kanban.mutate ─────────────────────────────────────────────────────────────────────────────


class KanbanMutateParams(ProfileParams):
    task_id: str = Field(min_length=1)
    board: str | None = None
    action: Literal["edit", "assign", "comment", "archive", "block", "unblock"]
    #: edit fields (at least one required for action="edit").
    title: str | None = None
    body: str | None = None
    priority: int | None = None
    #: assign target profile (None/absent unassigns when explicitly null is meaningless — use "").
    assignee: str | None = None
    #: comment body for action="comment".
    text: str | None = None
    #: block reason/kind for action="block".
    reason: str | None = None
    kind: Literal["needs_input", "transient", "dependency", "capability"] | None = None


class KanbanMutateResult(Result):
    success: bool
    action: str
    board: str
    task: KanbanTask | None = None
    detail: dict[str, JsonValue] | None = None


method("kanban.mutate", params=KanbanMutateParams, result=KanbanMutateResult,
       doc="Fenced task mutation: edit title/body/priority, assign, comment, archive, block or "
           "unblock — always through kernel functions, never raw run/dispatcher internals.")
