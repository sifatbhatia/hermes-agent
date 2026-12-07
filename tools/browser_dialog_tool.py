"""Agent-facing tool: respond to a native JS dialog captured by the CDP supervisor.

Response-only: the agent calls ``browser_dialog(action=...)`` for a dialog the
supervisor holds; with several queued, the error names the candidate ids. Gated on ``_browser_cdp_check`` so it
appears together with ``browser_cdp``. Design: ``website/docs/developer-guide/browser-supervisor.md``.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from browser.supervisor import SUPERVISOR_REGISTRY
from tools.registry import registry

BROWSER_DIALOG_SCHEMA: dict[str, Any] = {
    "name": "browser_dialog",
    "description": (
        "Accept or dismiss a native JS dialog (alert/confirm/prompt) blocking the page.\n\n"
        "**Workflow:** when a page is blocked by a native dialog the CDP "
        "supervisor captured, call this tool with ``action='accept'`` or "
        "``action='dismiss'``.\n\n"
        "**Prompt dialogs:** pass ``prompt_text`` to supply the response "
        "string. Ignored for alert/confirm/beforeunload.\n\n"
        "**Multiple dialogs:** if more than one dialog is queued (rare — "
        "happens when a second dialog fires while the first is still open), "
        "pass ``dialog_id`` (the error lists the candidates) to disambiguate.\n\n"
        "**Availability:** present when a CDP endpoint is attached — "
        "a local Chromium-family browser via ``/browser connect``, or "
        "``browser.cdp_url`` in config.yaml — or when ``browser.engine`` "
        "is ``camoufox``, whose driver parks the same dialogs."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["accept", "dismiss"],
                "description": (
                    "'accept' clicks OK / returns the prompt text. "
                    "'dismiss' clicks Cancel / returns null from prompt(). "
                    "For ``beforeunload`` dialogs: 'accept' allows the "
                    "navigation, 'dismiss' keeps the page."
                ),
            },
            "prompt_text": {
                "type": "string",
                "description": (
                    "Response string for a ``prompt()`` dialog. Ignored for "
                    "other dialog types."
                ),
                "default": "",
            },
            "dialog_id": {
                "type": "string",
                "description": (
                    "Specific dialog to respond to, from "
                    "the candidate ids a previous call listed. Required "
                    "only when multiple dialogs are queued."
                ),
            },
        },
        "required": ["action"],
    },
}


def _respond_via_camoufox_driver(driver: Any, action: str, prompt_text: Optional[str],
                                 dialog_id: Optional[str]) -> str:
    """Camoufox sibling of the supervisor response path — same disambiguation semantics and the
    same result shape, over the driver surface instead of the CDP supervisor."""
    if action not in {"accept", "dismiss"}:
        return json.dumps({"success": False, "error": f"action must be 'accept' or 'dismiss', got {action!r}"})
    try:
        from browser.driver import DriverError  # health: allow PLC0415 -- kept beside its use like the module's other lazy tool imports
        pending = driver.pending_dialogs()
        if not pending:
            return json.dumps({"success": False, "error": "no dialog is currently open"})
        if dialog_id:
            dialog = next((d for d in pending if d.dialog_id == dialog_id), None)
            if dialog is None:
                known = sorted(d.dialog_id for d in pending)
                return json.dumps({"success": False,
                                   "error": f"dialog_id {dialog_id!r} not found (known: {known})"})
        elif len(pending) > 1:
            candidates = [d.dialog_id for d in pending]
            return json.dumps({"success": False,
                               "error": f"{len(pending)} pending dialogs; specify dialog_id. Candidates: {candidates}"})
        else:
            dialog = pending[0]
        driver.respond_to_dialog(dialog.dialog_id, accept=(action == "accept"), prompt_text=prompt_text or "")
    except DriverError as exc:
        return json.dumps({"success": False, "error": str(exc)})
    snapshot = {"id": dialog.dialog_id, "type": dialog.type, "message": dialog.message,
                "default_prompt": dialog.default_prompt}
    return json.dumps({"success": True, "action": action, "dialog": snapshot})


def browser_dialog(
    action: str,
    prompt_text: Optional[str] = None,
    dialog_id: Optional[str] = None,
    task_id: Optional[str] = None,
) -> str:
    """Respond to a pending dialog on the active task's CDP supervisor — or, when the task drives
    a Camoufox session (no CDP exists there), on its driver's own parked-dialog surface."""
    supervisor = SUPERVISOR_REGISTRY.get(task_id or "default")
    if supervisor is not None:
        result = supervisor.respond_to_dialog(action=action, prompt_text=prompt_text, dialog_id=dialog_id)
        if result.get("ok"):
            return json.dumps({"success": True, "action": action, "dialog": result.get("dialog", {})})
        return json.dumps({"success": False, "error": result.get("error", "unknown error")})
    try:
        from browser.session_camoufox import driver_for_task  # health: allow PLC0415 -- optional-extra engine probe
        driver = driver_for_task(task_id or "default")
    except Exception:  # health: allow BLE001 -- a lookup failure must not mask the honest error below
        driver = None
    if driver is not None:
        return _respond_via_camoufox_driver(driver, action, prompt_text, dialog_id)
    return json.dumps({
        "success": False,
        "error": (
            "No CDP supervisor is attached to this task: no browser "
            "session has been started yet. Call browser_exec or "
            "/browser connect first."
        ),
    })


def _browser_dialog_check() -> bool:
    """Gate: the CDP gate (so the two CDP tools appear/disappear together), plus the camoufox
    engine — a camoufox session has no CDP endpoint, but its driver parks the same dialogs."""
    from tools.browser_cdp_tool import _browser_cdp_check
    if _browser_cdp_check():
        return True
    try:
        from browser.session_camoufox import using_camoufox_engine  # health: allow PLC0415 -- optional-extra engine probe in a check_fn, which must stay cheap
        return bool(using_camoufox_engine())
    except Exception:  # health: allow BLE001 -- a config-read failure must not hide the tool on CDP setups
        return False


registry.register(
    name="browser_dialog",
    toolset="browser-cdp",
    schema=BROWSER_DIALOG_SCHEMA,
    handler=lambda args, **kw: browser_dialog(action=args.get("action", ""), prompt_text=args.get("prompt_text"),
                                              dialog_id=args.get("dialog_id"), task_id=kw.get("task_id")),
    check_fn=_browser_dialog_check,
    emoji="💬",
)
