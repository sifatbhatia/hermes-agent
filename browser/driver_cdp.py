"""``BrowserDriver`` over a Chromium-family CDP WebSocket.

One persistent browser-level connection; page operations run on the flat session of the attached
target (``Target.attachToTarget(flatten=True)``) — the same attach model ``CDPSupervisor`` uses
against these browsers. Events and out-of-order frames arriving while a reply is awaited are
skipped, exactly as the pre-driver one-shot clients did; capturing them meaningfully is the
supervisor's event-driven job, which is why the dialog/frame surface stays unimplemented here.

This is a synchronous client: a single lock serializes command round-trips so the driver is safe to
share across threads, at the cost of one slow command head-of-line blocking the others (acceptable
for the short, bounded commands the in-process consumers issue).
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import threading
import time
from typing import Any, Optional

from browser.driver import BrowserDriver, DriverError, TargetInfo

logger = logging.getLogger(__name__)

# ── US-layout key metadata for trusted key events ────────────────────────────
# The same physical-key model browser-harness documents for press_key: `code` names the physical
# key (layout-independent), the virtual key code is the Win32 VK value, and shifted characters are
# resolved through their unshifted physical key.
_KEYS = {  # key → (windowsVirtualKeyCode, code, text)
    "Enter": (13, "Enter", "\r"), "Tab": (9, "Tab", "\t"), "Backspace": (8, "Backspace", ""),
    "Escape": (27, "Escape", ""), "Delete": (46, "Delete", ""), " ": (32, "Space", " "),
    "ArrowLeft": (37, "ArrowLeft", ""), "ArrowUp": (38, "ArrowUp", ""),
    "ArrowRight": (39, "ArrowRight", ""), "ArrowDown": (40, "ArrowDown", ""),
    "Home": (36, "Home", ""), "End": (35, "End", ""),
    "PageUp": (33, "PageUp", ""), "PageDown": (34, "PageDown", ""),
}
_PUNCTUATION_KEYS = {
    "`": ("Backquote", 192), "-": ("Minus", 189), "=": ("Equal", 187),
    "[": ("BracketLeft", 219), "]": ("BracketRight", 221), "\\": ("Backslash", 220),
    ";": ("Semicolon", 186), "'": ("Quote", 222), ",": ("Comma", 188),
    ".": ("Period", 190), "/": ("Slash", 191),
}
_SHIFTED_CHARS = {
    "~": "`", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6",
    "&": "7", "*": "8", "(": "9", ")": "0", "_": "-", "+": "=",
    "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
}


def _resolve_key(key: str) -> tuple[int, str, str]:
    """``(windowsVirtualKeyCode, code, text)`` for one harness-style key on a US layout."""
    if key in _KEYS:
        return _KEYS[key]
    if len(key) == 1:
        unshifted = _SHIFTED_CHARS.get(key, key)
        if unshifted.isascii() and "a" <= unshifted.lower() <= "z":
            return ord(unshifted.upper()), f"Key{unshifted.upper()}", key
        if unshifted.isdigit() and unshifted.isascii():
            return ord(unshifted), f"Digit{unshifted}", key
        if unshifted in _PUNCTUATION_KEYS:
            code, vk = _PUNCTUATION_KEYS[unshifted]
            return vk, code, key
        return 0, "", key  # no US physical key (CJK, accented, emoji): the char event still types it
    return 0, key, ""


class CDPDriver(BrowserDriver):
    """Drive one CDP browser endpoint (``ws://.../devtools/browser/...``)."""

    def __init__(self, cdp_url: str, *, timeout: float = 20.0) -> None:
        self._cdp_url = cdp_url
        self._default_timeout = timeout
        self._ws: Any = None
        self._lock = threading.Lock()  # serializes whole round-trips: events never interleave a reply
        self._ids = itertools.count(1)
        self._session_id: Optional[str] = None
        self._current_target: Optional[str] = None
        self._transport_failed = False

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._ws is not None:
            return
        from websockets.sync.client import connect

        from agent.proxy_bypass import loopback_connect_kwargs
        try:
            self._ws = connect(self._cdp_url, open_timeout=self._default_timeout, close_timeout=2,
                               max_size=None, **loopback_connect_kwargs(self._cdp_url))
        except Exception as exc:  # health: allow BLE001 -- any connect failure is a driver-level failure
            raise DriverError(f"could not connect to the browser's CDP endpoint: {exc}") from exc

    def stop(self) -> None:
        ws, self._ws = self._ws, None
        self._session_id = self._current_target = None
        if ws is not None:
            try:
                ws.close()
            except Exception as exc:  # health: allow BLE001 -- teardown must never raise
                logger.debug("CDP driver socket close failed: %s", exc)

    def is_alive(self) -> bool:
        return self._ws is not None and not self._transport_failed

    # ── Wire internals ───────────────────────────────────────────────────────

    def _timeout(self, timeout: Optional[float]) -> float:
        return self._default_timeout if timeout is None else timeout

    def _roundtrip(self, method: str, params: Optional[dict] = None, *,
                   session_id: Optional[str] = None, timeout: Optional[float] = None) -> dict:
        """Send one CDP command and await its reply, skipping events and out-of-order frames."""
        wait = self._timeout(timeout)
        with self._lock:
            ws = self._ws
            if ws is None:
                raise DriverError("CDP driver is not started")
            call_id = next(self._ids)
            payload: dict[str, Any] = {"id": call_id, "method": method, "params": params or {}}
            if session_id:
                payload["sessionId"] = session_id
            try:
                ws.send(json.dumps(payload))
            except Exception as exc:  # health: allow BLE001 -- any send failure means the socket is gone
                self._transport_failed = True
                raise DriverError(f"CDP {method} could not be sent: {exc}") from exc
            deadline = time.monotonic() + wait
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DriverError(f"CDP {method} timed out after {wait:g}s")
                try:
                    raw = ws.recv(timeout=remaining)
                except (TimeoutError, OSError) as exc:
                    raise DriverError(f"CDP {method} timed out after {wait:g}s") from exc
                except Exception as exc:  # health: allow BLE001 -- connection closed mid-read: socket is gone
                    self._transport_failed = True
                    raise DriverError(f"CDP {method} transport failure: {exc}") from exc
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue  # a non-JSON frame is not our reply; keep waiting
                if not isinstance(msg, dict):
                    continue  # valid JSON that is not a protocol object; keep waiting
                if msg.get("id") != call_id:
                    continue  # an event or another call's reply; keep waiting
                if "error" in msg:
                    error = msg["error"]
                    detail = error.get("message", error) if isinstance(error, dict) else error
                    raise DriverError(f"CDP {method} failed: {detail}")
                return msg.get("result", {})

    def _page_roundtrip(self, method: str, params: Optional[dict] = None, *,
                        timeout: Optional[float] = None) -> dict:
        """A round-trip on the attached target's session."""
        if not self._session_id:
            raise DriverError(f"no target is attached; create_target or attach before {method}")
        return self._roundtrip(method, params, session_id=self._session_id, timeout=timeout)

    # ── Target lifecycle ─────────────────────────────────────────────────────

    def list_targets(self) -> list[TargetInfo]:
        result = self._roundtrip("Target.getTargets")
        return [TargetInfo(target_id=str(t.get("targetId") or ""), type=str(t.get("type") or ""),
                           url=str(t.get("url") or ""), title=str(t.get("title") or ""))
                for t in result.get("targetInfos") or []]

    def attach(self, target_id: str) -> None:
        old_session = self._session_id
        result = self._roundtrip("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = result.get("sessionId")
        if not session_id:
            raise DriverError("Target.attachToTarget did not return a sessionId")
        self._session_id = session_id
        self._current_target = target_id
        # Page+Runtime enable: the same wire sequence the supervisor and the pre-driver clients ran
        # (both domains are event-only enables; the commands below work without them, but parity is
        # cheaper than a second attach flavor).
        self._roundtrip("Page.enable", session_id=session_id)
        self._roundtrip("Runtime.enable", session_id=session_id)
        if old_session and old_session != session_id:
            try:
                self._roundtrip("Target.detachFromTarget", {"sessionId": old_session}, timeout=3.0)
            except DriverError as exc:
                logger.debug("detaching the previous session failed (non-fatal): %s", exc)

    def create_target(self, url: str = "about:blank") -> str:
        result = self._roundtrip("Target.createTarget", {"url": url})
        target_id = str(result.get("targetId") or "")
        if not target_id:
            raise DriverError("Target.createTarget did not return a targetId")
        self.attach(target_id)
        return target_id

    def close_target(self, target_id: str) -> None:
        self._roundtrip("Target.closeTarget", {"targetId": target_id})
        if target_id == self._current_target:
            self._session_id = self._current_target = None

    def activate_target(self, target_id: str) -> None:
        self._roundtrip("Target.activateTarget", {"targetId": target_id})

    # ── Page operations ──────────────────────────────────────────────────────

    def navigate(self, url: str, *, timeout: Optional[float] = None) -> None:
        self._page_roundtrip("Page.navigate", {"url": url}, timeout=timeout)

    def evaluate(self, expression: str, *, timeout: Optional[float] = None) -> Any:
        # userGesture: clipboard / fullscreen APIs need user activation (same default the supervisor
        # evaluates with); awaitPromise mirrors Playwright's always-await semantics.
        result = self._page_roundtrip(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True, "userGesture": True},
            timeout=timeout,
        )
        exception = result.get("exceptionDetails")
        if exception:
            text = exception.get("text") or "JavaScript exception"
            description = (exception.get("exception") or {}).get("description")
            raise DriverError(f"{text}: {description}" if description else text)
        result_obj = result.get("result") or {}
        if "value" in result_obj:
            return result_obj["value"]
        if result_obj.get("type") == "undefined":
            return None
        # Non-serializable (functions, DOM nodes…): the browser's description is the useful answer.
        return result_obj.get("description") or result_obj.get("unserializableValue")

    def insert_text(self, text: str, *, timeout: Optional[float] = None) -> None:
        self._page_roundtrip("Input.insertText", {"text": text}, timeout=timeout)

    def click(self, x: float, y: float, *, button: str = "left", click_count: int = 1,
              timeout: Optional[float] = None) -> None:
        for event_type in ("mousePressed", "mouseReleased"):
            self._page_roundtrip("Input.dispatchMouseEvent",
                                 {"type": event_type, "x": x, "y": y, "button": button, "clickCount": click_count},
                                 timeout=timeout)

    def scroll(self, x: float, y: float, dx: float, dy: float, *, timeout: Optional[float] = None) -> None:
        self._page_roundtrip("Input.dispatchMouseEvent",
                             {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy},
                             timeout=timeout)

    def press_key(self, key: str, *, modifiers: int = 0, timeout: Optional[float] = None) -> None:
        """The exact keyDown/char/keyUp wire sequence browser-harness's press_key composes, so a
        driver-driven page observes the same trusted input as the harness path: listeners reading
        ``e.key`` / ``e.code`` / ``e.keyCode`` all agree, and a printable character produces its
        ``char`` event only when no Alt/Ctrl/Meta shortcut modifier is held."""
        vk, code, text = _resolve_key(key)
        if key in _SHIFTED_CHARS or (len(key) == 1 and key.isupper()):
            if not modifiers & (1 | 2 | 4):
                modifiers |= 8  # a shifted printable implies Shift unless a shortcut is being composed
        base = {"key": key, "code": code, "modifiers": modifiers,
                "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        printable_char = len(key) == 1 and bool(text) and not (modifiers & (1 | 2 | 4))
        self._page_roundtrip("Input.dispatchKeyEvent",
                             {"type": "keyDown", **base, **({} if printable_char or not text else {"text": text})},
                             timeout=timeout)
        if printable_char:
            self._page_roundtrip("Input.dispatchKeyEvent",
                                 {"type": "char", "text": text, **{k: v for k, v in base.items() if k != "text"}},
                                 timeout=timeout)
        self._page_roundtrip("Input.dispatchKeyEvent", {"type": "keyUp", **base}, timeout=timeout)

    def set_input_files(self, selector: str, files: list[str], *, timeout: Optional[float] = None) -> None:
        document = self._page_roundtrip("DOM.getDocument", {"depth": -1}, timeout=timeout)
        root_id = (document.get("root") or {}).get("nodeId")
        node = self._page_roundtrip("DOM.querySelector", {"nodeId": root_id, "selector": selector},
                                    timeout=timeout)
        node_id = node.get("nodeId")
        if not node_id:
            raise DriverError(f"no element for {selector!r}")
        self._page_roundtrip("DOM.setFileInputFiles", {"files": list(files), "nodeId": node_id}, timeout=timeout)

    def screenshot(self, *, fmt: str = "png", full_page: bool = False,
                   timeout: Optional[float] = None) -> bytes:
        result = self._page_roundtrip("Page.captureScreenshot",
                                      {"format": fmt, "captureBeyondViewport": full_page}, timeout=timeout)
        return base64.b64decode(result.get("data") or "")

    def get_cookies(self, *, timeout: Optional[float] = None) -> list[dict]:
        # Browser-level (no session): the cookie store spans every target.
        result = self._roundtrip("Storage.getCookies", timeout=timeout)
        return list(result.get("cookies") or [])
