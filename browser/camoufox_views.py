"""Per-session tab-scoped views over one shared Camoufox engine.

A persistent Camoufox profile can have only one live browser context, so every session of one bot
shares a ``CamoufoxDriver`` engine. What must NOT be shared is the *attached tab*: one session's
``new_tab``/``switch_tab`` must never redirect another session's next operation. ``CamoufoxDriverView``
implements the same ``BrowserDriver`` interface while keeping its own current target and owned-target
set. Each operation selects its own target and calls the existing engine method under a per-engine
session lock, so the driver abstraction, dialog/frame behavior and vault page backend are unchanged.
"""

from __future__ import annotations

from typing import Any, Optional

from browser.driver import BrowserDriver, DialogInfo, DriverError, TargetInfo


class CamoufoxDriverView(BrowserDriver):
    """One session's tab-scoped view over a shared ``CamoufoxDriver`` engine."""

    #: Tells driver_exec that list_targets is already scoped to this view's owned tabs. Without
    #: this marker it would treat every target as owned (the plain-driver legacy behavior).
    scoped_tabs = True

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._current: Optional[str] = None
        self.owned: set[str] = set()

    # ── lifecycle ──
    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def is_alive(self) -> bool:
        return self._engine.is_alive()

    # ── target lifecycle ──
    def list_targets(self) -> list[TargetInfo]:
        # This runs a driver-thread op that prunes/syncs pages and may move the engine's in-flight
        # target; keep it inside the session lock so it cannot slip between another view's target
        # selection and its operation.
        with self._engine._session_lock:
            return self._engine.session_targets(self.owned)

    def create_target(self, url: str = "about:blank") -> str:
        with self._engine._session_lock:
            target_id = self._engine.create_target(url)
            self.owned.add(target_id)
            self._current = target_id
            return target_id

    def close_target(self, target_id: str) -> None:
        if target_id not in self.owned:
            raise DriverError(f"unknown target {target_id!r}")
        with self._engine._session_lock:
            self._engine.close_target(target_id)
            self.owned.discard(target_id)
            if self._current == target_id:
                self._current = None

    def attach(self, target_id: str) -> None:
        if target_id not in self.owned:
            raise DriverError(f"unknown or closed target {target_id!r}")
        with self._engine._session_lock:
            # Page lookup/mutation is driver-thread-confined; marshal it like _select() does.
            self._engine._invoke(lambda: self._engine._select_target(target_id), None)
            self._current = target_id

    def activate_target(self, target_id: str) -> None:
        if target_id not in self.owned:
            raise DriverError(f"unknown or closed target {target_id!r}")
        self._engine.activate_target(target_id)

    # ── page operations ──
    def _select(self) -> None:
        """Bind the engine's in-flight page to this view's current target.

        The selection is marshalled onto the driver thread (the page registry is driver-confined),
        then the caller's operation runs under the shared session lock, so no sibling view can move
        the engine between the two calls.
        """
        if self._current is None:
            raise DriverError("no target is attached; create_target or attach first")
        self._engine._invoke(lambda: self._engine._select_target(self._current), None)

    def navigate(self, url: str, *, timeout: Optional[float] = None) -> None:
        with self._engine._session_lock:
            self._select()
            self._engine.navigate(url, timeout=timeout)

    def evaluate(self, expression: str, *, timeout: Optional[float] = None) -> Any:
        with self._engine._session_lock:
            self._select()
            return self._engine.evaluate(expression, timeout=timeout)

    def insert_text(self, text: str, *, timeout: Optional[float] = None) -> None:
        with self._engine._session_lock:
            self._select()
            self._engine.insert_text(text, timeout=timeout)

    def click(self, x: float, y: float, *, button: str = "left", click_count: int = 1,
              timeout: Optional[float] = None) -> None:
        with self._engine._session_lock:
            self._select()
            self._engine.click(x, y, button=button, click_count=click_count, timeout=timeout)

    def scroll(self, x: float, y: float, dx: float, dy: float, *, timeout: Optional[float] = None) -> None:
        with self._engine._session_lock:
            self._select()
            self._engine.scroll(x, y, dx, dy, timeout=timeout)

    def press_key(self, key: str, *, modifiers: int = 0, timeout: Optional[float] = None) -> None:
        with self._engine._session_lock:
            self._select()
            self._engine.press_key(key, modifiers=modifiers, timeout=timeout)

    def set_input_files(self, selector: str, files: list[str], *, timeout: Optional[float] = None) -> None:
        with self._engine._session_lock:
            self._select()
            self._engine.set_input_files(selector, list(files), timeout=timeout)

    def wait_network_idle(self, timeout: float = 10.0) -> bool:
        with self._engine._session_lock:
            self._select()
            return self._engine.wait_network_idle(timeout=timeout)

    def screenshot(self, *, fmt: str = "png", full_page: bool = False,
                   timeout: Optional[float] = None) -> bytes:
        with self._engine._session_lock:
            self._select()
            return self._engine.screenshot(fmt=fmt, full_page=full_page, timeout=timeout)

    def capture_frame(self, *, quality: int = 60, timeout: Optional[float] = None,
                      skip_if_busy: bool = False) -> Optional[tuple[bytes, dict]]:
        """This view's tab as a JPEG plus page metadata, in one engine operation (the live view).
        ``skip_if_busy`` returns None rather than wait on a sibling session or queued agent work."""
        lock = self._engine._session_lock
        if not lock.acquire(blocking=not skip_if_busy):
            return None
        try:
            if self._current is None:
                return None
            return self._engine.capture_frame(quality=quality, timeout=timeout,
                                              skip_if_busy=skip_if_busy, target_id=self._current)
        finally:
            lock.release()

    def get_cookies(self, *, timeout: Optional[float] = None) -> list[dict]:
        return self._engine.get_cookies(timeout=timeout)

    # ── dialog / frame surface (same semantics, but on this session's page) ──
    def pending_dialogs(self) -> list[DialogInfo]:
        return self._engine.pending_dialogs_for(self.owned)

    def respond_to_dialog(self, dialog_id: str, *, accept: bool, prompt_text: Optional[str] = None) -> None:
        pending = self._engine.pending_dialogs_for(self.owned)
        if all(d.dialog_id != dialog_id for d in pending):
            raise DriverError(f"dialog {dialog_id!r} is not pending for this session "
                              f"(known: {sorted(d.dialog_id for d in pending)})")
        self._engine.respond_to_dialog(dialog_id, accept=accept, prompt_text=prompt_text)

    def frame_tree(self) -> list[dict]:
        with self._engine._session_lock:
            self._select()
            return self._engine.frame_tree()

    def current_target_id(self) -> Optional[str]:
        """The view's attached target id, or None (cheap, queue-bypassing like the engine's)."""
        return self._current
