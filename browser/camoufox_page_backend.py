"""The vault's page backend for Camoufox sessions (``browser_vault`` fill/enter_code).

``agent.browser_page_backend.BrowserPageBackend`` is the vault's contract for browsers with no CDP
endpoint — it was written for plugin browsers; a Camoufox driver satisfies it natively. One adapter
per driver (weak-keyed, so it dies with the driver). Resolution mirrors the ``browser_dialog``
routing: the CDP supervisor stays first wherever it exists, plugin/preview backends keep priority,
and the camoufox fallback engages only when nothing else claims the task.

Secret hygiene: the driver is in-process — no argv, no socket, no network — strictly safer than the
CDP websocket the supervisor uses. Errors crossing ``evaluate`` are transport-level ``DriverError``s;
core already replaces every secret-path failure with fixed text, and non-secret expressions are
non-secret by construction, so no credential bytes can appear in an error this backend produces.
"""

from __future__ import annotations

import logging
import weakref
from typing import Any, Optional

from agent.browser_page_backend import BrowserPageBackend

logger = logging.getLogger(__name__)

_backends: "weakref.WeakKeyDictionary[Any, CamoufoxPageBackend]" = weakref.WeakKeyDictionary()


class CamoufoxPageBackend(BrowserPageBackend):
    """The vault's eval/typing channel into one Camoufox driver's current page."""

    def __init__(self, driver: Any) -> None:
        self._driver = driver

    @property
    def name(self) -> str:
        return "Camoufox"

    def has_page(self, task_id: str) -> bool:
        """Cheap and side-effect free: the task's driver is alive and has an attached target.
        Never opens anything — a dead or page-less driver simply answers False and the vault
        falls through to its other channels."""
        try:
            driver = _driver_for(task_id)
            return driver is not None and driver.is_alive() and driver.current_target_id() is not None
        except Exception:  # health: allow BLE001 -- a probing failure means "no page here"
            return False

    def evaluate(self, task_id: str, expression: str, *, secret: bool) -> Any:
        """Marshal the expression onto the task's driver. Raises on failure — core's ``_page_eval``
        replaces every secret-path failure with fixed text before anything surfaces. Never opens a
        tab: a task with no live driver is a plain RuntimeError naming exactly that."""
        driver = _driver_for(task_id)
        if driver is None or not driver.is_alive():
            raise RuntimeError("the Camoufox browser for this task is gone")
        if driver.current_target_id() is None:
            raise RuntimeError("the Camoufox browser for this task has no open page")
        return driver.evaluate(expression)

    # ── Trusted typing ───────────────────────────────────────────────────────
    # The vault's trusted-typing flow calls ``insert_text(text, session_id=..., document=...)`` —
    # the CDP supervisor's shape. The camoufox analogue types into the driver's attached target;
    # the session token is the driver's target id captured when the fill's channel was resolved,
    # and the pin check is the same refusal the supervisor makes when it has moved: a fill that
    # started on one tab never types into another. There is no document handle driver-side — the
    # flow's synchronous in-page origin re-check (which runs before the first keystroke) is what
    # refuses a navigated page, exactly as on every page backend.

    def insert_text(self, text: str, *, session_id: Optional[str], document: Any,
                    timeout: float = 5.0) -> dict:
        if session_id and self._driver.current_target_id() != session_id:
            return {"ok": False, "code": "session_changed",
                    "error": "the camoufox driver moved to another tab since the page was checked"}
        try:
            self._driver.insert_text(text, timeout=timeout)
        except Exception:
            # Transport-level failure only — the text itself never enters the error (driver errors
            # carry the operation, never the payload), and the caller scrubs regardless.
            return {"ok": False, "error": "trusted input failed on the camoufox driver"}
        return {"ok": True}

    def pin_token(self) -> Optional[str]:
        """The session token the vault's fill pin carries for this backend: the driver's current
        target id. A fill started on one tab is pinned to it — typing after a tab move is refused."""
        try:
            return self._driver.current_target_id()
        except Exception:  # health: allow BLE001 -- a probing failure means nothing to pin
            return None


def _driver_for(task_id: str) -> Optional[Any]:
    from browser.session_camoufox import driver_for_task
    return driver_for_task(task_id or "default")


def backend_for_driver(driver: Any) -> CamoufoxPageBackend:
    """The one adapter for ``driver`` — identity matters: the vault's fill pin compares backend
    objects, so a fresh adapter per call would read as a channel move and refuse every fill."""
    backend = _backends.get(driver)
    if backend is None:
        backend = CamoufoxPageBackend(driver)
        _backends[driver] = backend
    return backend


def camoufox_page_backend_for_task(task_id: str) -> Optional[CamoufoxPageBackend]:
    """The backend when the task's camoufox driver is alive with an attached page, else None.
    Probing is cheap and side-effect free, matching the plugin registry's ``backend_for_task``."""
    try:
        driver = _driver_for(task_id)
        if driver is not None and driver.is_alive() and driver.current_target_id() is not None:
            return backend_for_driver(driver)
    except Exception:  # health: allow BLE001 -- a probing failure means "no page here"
        pass
    return None
