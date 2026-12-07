"""The browser driver interface: one sync, thread-safe facade over one browser.

Hermes drives browsers two ways. Chromium-family browsers expose CDP, and the agent process speaks
it in three places: the persistent ``browser.supervisor.CDPSupervisor`` (an async, event-driven
client), small one-shot sync websocket clients (``real_profile_logins``, ``session_real_profile``),
and the ``browser_cdp`` raw passthrough. Camoufox — a Firefox fork driven ONLY through Playwright's
python API — speaks no CDP at all, so a session on it has no ``cdp_url`` and every CDP-shaped seam
must have a driver-shaped answer instead.

``BrowserDriver`` captures exactly the operations the in-process CDP surface uses, nothing more:

- target lifecycle — list / create / close / attach / activate targets (``Target.*``)
- page operations on the attached target — evaluate, navigate, insert_text, click, screenshot
  (``Runtime.evaluate``, ``Page.navigate``, ``Input.insertText``, ``Input.dispatchMouseEvent``,
  ``Page.captureScreenshot``)
- browser-level cookies (``Storage.getCookies``)
- the dialog / frame event surface (``Page.javascriptDialog*``, ``Page.frame*``) as query + respond
  operations, implemented Camoufox-side (slice 3: parked dialogs with the supervisor's policy
  semantics, live frame walks). The CDP backend deliberately keeps raising ``NotImplementedError``
  here — see the surface's comment block for why the supervisor remains its only CDP owner.

Semantics a backend must honor:

- The driver is synchronous and safe to call from any thread; implementations serialize internally.
- ``create_target`` also attaches the new target (every in-repo flow that opens a tab immediately
  works in it); ``attach`` re-points later page operations. Page operations with no attached target
  raise ``DriverError``.
- ``evaluate`` awaits a promise result and returns the JSON-serializable value; a transport failure
  or a JavaScript exception raises ``DriverError``.
- ``navigate`` returns once the navigation is committed, not fully loaded.
- ``DriverError`` IS a ``RuntimeError`` so existing callers that catch RuntimeError keep working.

Implementations: ``browser.driver_cdp.CDPDriver`` (Chromium-family, CDP websocket) and
``browser.session_camoufox.CamoufoxDriver`` (Playwright-marshalled).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

_NOT_YET = (
    "dialog and frame capture is not ported behind the driver interface yet: on CDP browsers it is "
    "owned by browser.supervisor.CDPSupervisor, and the Camoufox/Playwright translation is a later slice"
)


class DriverError(RuntimeError):
    """A driver operation failed: transport, browser-side error, timeout or a JavaScript exception."""


@dataclass(frozen=True)
class TargetInfo:
    """One browser target (a tab/page; workers and iframes are not surfaced at this level)."""

    target_id: str
    type: str  # "page" for every target current backends expose
    url: str
    title: str = ""


@dataclass(frozen=True)
class DialogInfo:
    """A JavaScript dialog (alert/confirm/prompt/beforeunload) open on the attached target."""

    dialog_id: str
    type: str
    message: str
    default_prompt: str = ""


class BrowserDriver(ABC):
    """Sync, thread-safe driver for one browser. See the module docstring for the semantics contract."""

    # ── Lifecycle ────────────────────────────────────────────────────────────

    @abstractmethod
    def start(self) -> None:
        """Connect to (or launch) the browser. Raises DriverError when it cannot."""

    @abstractmethod
    def stop(self) -> None:
        """Release the browser connection/backend. Best-effort, idempotent, never raises."""

    @abstractmethod
    def is_alive(self) -> bool:
        """Cheap liveness: the driver is started and its backend channel has not been stopped."""

    # ── Target lifecycle ─────────────────────────────────────────────────────

    @abstractmethod
    def list_targets(self) -> list[TargetInfo]:
        """The browser's page targets."""

    @abstractmethod
    def create_target(self, url: str = "about:blank") -> str:
        """Open ``url`` in a new target, attach it (making it current), and return its target id."""

    @abstractmethod
    def close_target(self, target_id: str) -> None:
        """Close a target. Closing the attached target detaches it."""

    @abstractmethod
    def attach(self, target_id: str) -> None:
        """Make an open target the current one for page operations."""

    @abstractmethod
    def activate_target(self, target_id: str) -> None:
        """Bring a target to the front (best-effort on backends whose browser has no visible UI)."""

    # ── Page operations (on the attached target) ─────────────────────────────

    @abstractmethod
    def navigate(self, url: str, *, timeout: Optional[float] = None) -> None:
        """Navigate the attached target; returns once the navigation is committed."""

    @abstractmethod
    def evaluate(self, expression: str, *, timeout: Optional[float] = None) -> Any:
        """Evaluate ``expression`` in the attached target, await a promise result, and return the
        JSON-serializable value (None when undefined; non-serializable results may come back as the
        browser's description string)."""

    @abstractmethod
    def insert_text(self, text: str, *, timeout: Optional[float] = None) -> None:
        """Type ``text`` as trusted input into whatever element holds focus. The caller MUST assert
        focus first — typing a secret into the wrong focused element leaks it."""

    @abstractmethod
    def click(self, x: float, y: float, *, button: str = "left", click_count: int = 1,
              timeout: Optional[float] = None) -> None:
        """A trusted mouse click at viewport coordinates ``(x, y)`` (press + release)."""

    @abstractmethod
    def press_key(self, key: str, *, modifiers: int = 0, timeout: Optional[float] = None) -> None:
        """A trusted key press (down + up) of one key. ``key`` is a named key (``"Enter"``,
        ``"Backspace"``, ``"ArrowLeft"``…) or a single printable character. ``modifiers`` is the
        CDP bitfield: 1=Alt, 2=Ctrl, 4=Meta, 8=Shift — held while the key is pressed."""

    @abstractmethod
    def scroll(self, x: float, y: float, dx: float, dy: float, *, timeout: Optional[float] = None) -> None:
        """A trusted mouse-wheel scroll of ``(dx, dy)`` at viewport coordinates ``(x, y)``."""

    @abstractmethod
    def set_input_files(self, selector: str, files: list[str], *, timeout: Optional[float] = None) -> None:
        """Set local file paths on the file input matching ``selector`` (a trusted upload)."""

    @abstractmethod
    def screenshot(self, *, fmt: str = "png", full_page: bool = False,
                   timeout: Optional[float] = None) -> bytes:
        """A screenshot of the attached target's viewport (or full page) as ``fmt`` bytes."""

    @abstractmethod
    def get_cookies(self, *, timeout: Optional[float] = None) -> list[dict]:
        """The browser's cookies. The dict shape is the backend's own (CDP or Playwright keys)."""

    def wait_network_idle(self, timeout: float = 10.0) -> bool:
        """Wait until the attached target's network has been idle (~500 ms without requests),
        True when the idle window was reached. Not abstract: on CDP this needs the Network event
        stream, which is the supervisor's event surface — the CDP driver raises like the dialog
        surface; the Playwright backend implements it natively."""
        raise NotImplementedError(
            "network-idle waiting is not ported behind the driver interface for this backend: on CDP "
            "browsers it is owned by browser.supervisor.CDPSupervisor's Network event stream, and only "
            "the Playwright backend implements it natively"
        )

    # ── Dialog / frame event surface ─────────────────────────────────────────
    # Not abstract: overriding is opting into the event translation, never a requirement for a
    # working driver. Implemented Camoufox-side (slice 3) — the Playwright backend parks dialogs
    # and walks frames natively. Deliberately NOT implemented on the CDP driver: on CDP browsers
    # this surface is owned by browser.supervisor.CDPSupervisor, whose always-running event loop is
    # what makes capture reliable. The CDP driver is a serialized request/response client with no
    # background reader — events would only be noticed mid-round-trip — and a dialog blocks the
    # very connection the answer must travel on, so a correct implementation needs either a second
    # connection or a reader thread: a redesign of a byte-for-byte-preserved component duplicating
    # what the supervisor already does. On a CDP session the answer to "who handles dialogs" stays
    # "the supervisor", full stop.

    def pending_dialogs(self) -> list[DialogInfo]:
        """JavaScript dialogs currently open on the attached target."""
        raise NotImplementedError(_NOT_YET)

    def respond_to_dialog(self, dialog_id: str, *, accept: bool, prompt_text: Optional[str] = None) -> None:
        """Answer a pending dialog (accept/dismiss, with the prompt text for prompt dialogs)."""
        raise NotImplementedError(_NOT_YET)

    def frame_tree(self) -> list[dict]:
        """The attached target's frames. Shape is backend-defined until the supervisor port fixes it."""
        raise NotImplementedError(_NOT_YET)
