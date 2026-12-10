"""Camoufox local engine: a stealth Firefox driven through Playwright behind ``BrowserDriver``.

With ``browser.engine: camoufox``, each browser session drives through a ``CamoufoxDriver``
(or, when a persistent per-bot profile is configured, a tab-scoped view over one shared driver) and
every browser operation is marshalled onto the driver's dedicated thread: playwright's sync API runs a
greenlet event loop bound to the thread that started it, and its objects are NOT thread-safe, so
the driver is a thread plus a command queue and every public method is a closure executed there.

Proven facts (see the frange-perf branch history):

- Camoufox runs Windows-native and headless through the ``camoufox`` python package (sync API).
- ``os`` pinning ties the spoofed identity to the host OS so JS-level fingerprints don't contradict
  the machine's network-level fingerprint. Left un-pinned it claims Linux.
- First ``camoufox fetch`` downloads ~1.3 GB; the binary cache lives outside the repo.

Probed on this host: webdriver false, realistic plugins/mimeTypes/hardwareConcurrency, 1920x1080
screen, GPU-passed WebGL, and (slice 3) dialogs — captured through ``page.on("dialog")`` with the
CDP supervisor's policy semantics — and live frame trees. Not yet proven: downloads. Camoufox has
NO CDP endpoint, so a session on it carries no ``cdp_url``: the CDP supervisor and the raw
``browser_cdp`` passthrough cannot serve it (``browser_exec`` runs in-process over this driver —
see the package docs), and the vault autofill channel is the remaining gap.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import queue
import threading
from typing import Any, Callable, Optional

from browser.driver import BrowserDriver, DialogInfo, DriverError, TargetInfo

logger = logging.getLogger(__name__)

_CAMOUFOX_PACKAGE_HINT = "pip install camoufox && python -m camoufox fetch"

_START_TIMEOUT_S = 60.0  # first launch may unpack the fetched browser; the download itself is manual
_STOP_JOIN_TIMEOUT_S = 15.0

# Dialog policy values mirror browser.supervisor_dialogs exactly — same config keys, same semantics,
# so browser.dialog_policy means one thing regardless of engine.
_DIALOG_POLICY_MUST_RESPOND = "must_respond"
_DIALOG_POLICY_AUTO_DISMISS = "auto_dismiss"
_DIALOG_POLICY_AUTO_ACCEPT = "auto_accept"
_VALID_DIALOG_POLICIES = frozenset(
    {_DIALOG_POLICY_MUST_RESPOND, _DIALOG_POLICY_AUTO_DISMISS, _DIALOG_POLICY_AUTO_ACCEPT})
_DEFAULT_DIALOG_TIMEOUT_S = 300.0

_FRAME_META_JS = ("({url: location.href || '', title: document.title || '', "
                  "w: window.innerWidth || 1280, h: window.innerHeight || 800})")


def camoufox_available() -> bool:
    """Cheap availability probe: the package imports. The browser binary is fetched lazily on
    first launch (``camoufox fetch``), so presence here is necessary but not sufficient — the
    launch thread surfaces a fetch failure as its own error."""
    try:
        import camoufox
        return True
    except ImportError:
        return False


def _host_os_pin() -> str:
    """The Camoufox ``os`` pin matching this host, so the spoofed fingerprint does not contradict it."""
    from hermes_platform.host.facts import os_family
    return {"win32": "windows", "darwin": "macos"}.get(os_family(), "linux")


class CamoufoxDriver(BrowserDriver):
    """Owns one Camoufox browser on its own thread; every Playwright call is marshalled onto it.

    Thread confinement is the whole design: ``self._context`` / ``self._pages`` / ``self._cm`` are
    touched ONLY inside ``_thread_main`` and the operation closures it runs. Everything a public
    method returns across the boundary is plain data (ids, values, bytes) — never a playwright
    object.
    """

    def __init__(self, *, headless: bool = True, os_pin: Optional[str] = None, timeout: float = 20.0,
                 dialog_policy: str = _DIALOG_POLICY_MUST_RESPOND,
                 dialog_timeout_s: float = _DEFAULT_DIALOG_TIMEOUT_S,
                 user_data_dir: str = "") -> None:
        self._headless = headless
        self._os_pin = _host_os_pin() if os_pin is None else os_pin
        # Persistent Firefox profile. Empty = the historical ephemeral Camoufox context.
        self._user_data_dir = user_data_dir
        self._default_timeout = timeout
        self._dialog_policy = dialog_policy if dialog_policy in _VALID_DIALOG_POLICIES else _DIALOG_POLICY_MUST_RESPOND
        self._dialog_timeout_s = dialog_timeout_s if dialog_timeout_s > 0 else _DEFAULT_DIALOG_TIMEOUT_S
        self._queue: queue.Queue[Optional[tuple[Callable[[], Any], concurrent.futures.Future]]] = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._boot_error: Optional[BaseException] = None
        self._stop_requested = False
        # True while the driver thread is inside an operation. Written only by that thread; read
        # cross-thread by ``is_busy`` as a GIL-atomic, at-worst-momentarily-stale flag.
        self._in_flight = False
        # ── Dialog state: the handler writes it on the driver thread, foreign threads answer through
        # it. EVERYTHING under the lock is plain Python — a responder never touches a playwright object,
        # so the answer path works even while the driver thread is parked inside a dialog-blocked call.
        self._dialogs_lock = threading.Lock()
        self._dialog_seq = 0
        # dialog_id -> {"info": DialogInfo, "event": Event, "accept": bool, "prompt_text": str|None,
        #               "resolved": bool, "by": str} — ``dialog`` (the playwright object) is in there too
        # but is only ever used on the driver thread, inside the handler that parked it.
        self._pending_dialogs: dict[str, dict[str, Any]] = {}
        # ── Driver-thread-confined state below: never touched off-thread. ──
        self._cm: Any = None
        self._browser_or_context: Any = None
        self._context: Any = None
        self._pages: dict[str, Any] = {}  # driver-minted target id -> playwright Page
        self._page_seq = 0
        self._current: Optional[str] = None
        self._frame_ids: dict[Any, str] = {}  # playwright Frame object -> minted id (connection-stable)
        self._frame_seq = 0
        # Serializes one session's (attach + operation) pair against other sessions' pairs when
        # several sessions share this browser. ``_invoke`` serializes individual calls; this lock
        # closes the gap between choosing a target and running the operation on it.
        self._session_lock = threading.RLock()

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._thread_main, name="camoufox-driver", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=_START_TIMEOUT_S):
            raise DriverError(f"camoufox did not start in {_START_TIMEOUT_S:g}s")
        if self._boot_error is not None:
            hint = f" ({_CAMOUFOX_PACKAGE_HINT})" if isinstance(self._boot_error, ImportError) else ""
            raise DriverError(f"camoufox launch failed: {self._boot_error}{hint}") from self._boot_error

    def stop(self) -> None:
        self._stop_requested = True
        # Release parked dialog handlers FIRST: a handler waiting on its answer event blocks the
        # driver thread, so the sentinel below would never be processed and teardown would hang.
        # The release is pure Python signaling, safe from this thread.
        self._release_all_dialogs("driver_stop")
        thread = self._thread
        if thread is not None and thread.is_alive():
            self._queue.put(None)  # shutdown sentinel, processed after already-queued operations
            thread.join(timeout=_STOP_JOIN_TIMEOUT_S)
            if thread.is_alive():
                logger.warning("camoufox driver thread did not stop within %ss; leaving the daemon thread",
                               _STOP_JOIN_TIMEOUT_S)

    def is_alive(self) -> bool:
        return (self._thread is not None and self._thread.is_alive() and self._ready.is_set()
                and self._boot_error is None and not self._stop_requested)

    # ── Marshalling ──────────────────────────────────────────────────────────

    def _timeout(self, timeout: Optional[float]) -> float:
        return self._default_timeout if timeout is None else timeout

    def _invoke(self, op: Callable[[], Any], timeout: Optional[float]) -> Any:
        """Run ``op`` on the driver thread and return its plain-data result."""
        if self._thread is None or not self._ready.is_set():
            raise DriverError("camoufox driver is not started")
        if not self._thread.is_alive() or self._stop_requested:
            raise DriverError("camoufox driver is stopped")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((op, fut))
        try:
            return fut.result(timeout=self._timeout(timeout))
        except concurrent.futures.TimeoutError as exc:
            # Still queued behind a long operation: withdraw it, so the caller's abandoned work
            # (live-view samples above all) never runs later and delays the agent's next action.
            # A no-op once the driver thread has started it.
            fut.cancel()
            raise DriverError(f"camoufox operation timed out after {self._timeout(timeout):g}s") from exc
        except DriverError:
            raise
        except Exception as exc:  # health: allow BLE001 -- playwright errors cross the boundary as DriverError
            raise DriverError(f"camoufox operation failed: {exc}") from exc

    # ── Driver thread ────────────────────────────────────────────────────────

    def _thread_main(self) -> None:
        """Boot Camoufox, then run queued operations until the shutdown sentinel; teardown here too:
        ``Camoufox.__exit__`` must run on the thread whose greenlet loop started the browser."""
        try:
            self._boot()
        except BaseException as exc:  # health: allow BLE001 -- deliberate boundary: boot failures cross to the caller thread as boot_error, never lost in the greenlet
            self._boot_error = exc
            self._ready.set()
            self._teardown()
            return
        self._ready.set()
        while True:
            item = self._queue.get()
            if item is None:
                break
            op, fut = item
            if not fut.set_running_or_notify_cancel():
                continue  # its caller timed out while it was still queued (see _invoke)
            self._in_flight = True
            try:
                fut.set_result(op())
            except BaseException as exc:  # health: allow BLE001 -- deliberate boundary: every operation failure crosses the queue as the future's exception
                fut.set_exception(exc)
            finally:
                self._in_flight = False
        self._teardown()

    def _boot(self) -> None:
        """Start the browser and resolve the page-owning context. Runs on the driver thread."""
        from camoufox.sync_api import Camoufox

        kwargs: dict[str, Any] = {"headless": self._headless}
        if self._os_pin:
            kwargs["os"] = self._os_pin
        if self._user_data_dir:
            # Camoufox persists only when BOTH are present: user_data_dir alone is ignored by the
            # launcher's persistent-context path, which would silently give a throwaway profile.
            kwargs["persistent_context"] = True
            kwargs["user_data_dir"] = self._user_data_dir
        self._cm = Camoufox(**kwargs)
        self._browser_or_context = self._cm.__enter__()
        # Camoufox yields a persistent BrowserContext in current releases; duck-type both shapes so a
        # browser object gets one explicit context every target shares (per-page ephemeral contexts
        # would split the cookie jar and make target enumeration meaningless).
        if hasattr(self._browser_or_context, "pages"):
            self._context = self._browser_or_context
        else:
            contexts = getattr(self._browser_or_context, "contexts", None) or []
            self._context = contexts[0] if contexts else self._browser_or_context.new_context()

    def _teardown(self) -> None:
        try:
            if self._cm is not None:
                self._cm.__exit__(None, None, None)
        except Exception as exc:  # health: allow BLE001 -- teardown must never kill the driver thread
            logger.debug("camoufox stop raised: %s", exc)
        finally:
            self._cm = self._browser_or_context = self._context = None
            self._pages = {}
            self._current = None

    # ── Driver-thread operation bodies ───────────────────────────────────────

    def _require_page(self) -> Any:
        page = self._pages.get(self._current or "")
        if page is None or page.is_closed():
            raise DriverError("no target is attached; create_target or attach first")
        return page

    def session_targets(self, owned: set[str]) -> list[TargetInfo]:
        """Targets owned by one session view, plus popups its pages opened.

        Runs on the driver thread. A page another session owns is never adopted.
        """
        def op() -> list[TargetInfo]:
            self._prune_and_sync_pages()
            owned_pages = {self._pages[tid] for tid in owned if tid in self._pages}
            for target_id, page in list(self._pages.items()):
                if target_id in owned:
                    continue
                try:
                    opener = page.opener()
                except Exception:  # health: allow BLE001 -- a fake/older Playwright without opener()
                    opener = None
                if opener is not None and opener in owned_pages:
                    owned.add(target_id)
                    owned_pages.add(page)
            out = []
            for target_id in sorted(owned):
                page = self._pages.get(target_id)
                if page is None or page.is_closed():
                    continue
                try:
                    title = page.title()
                except Exception:  # health: allow BLE001 -- a dying page still lists, without a title
                    title = ""
                out.append(TargetInfo(target_id=target_id, type="page",
                                      url=str(page.url), title=title or ""))
            return out
        return self._invoke(op, None)

    def _select_target(self, target_id: str) -> None:
        """Bind the next engine operation to ``target_id`` (driver thread).

        Called by a per-session view under ``_session_lock`` so a sibling session cannot move the
        engine between this selection and the operation that follows it.
        """
        if target_id not in self._pages or self._pages[target_id].is_closed():
            raise DriverError(f"unknown or closed target {target_id!r}")
        self._current = target_id

    def _mint_id(self, page: Any) -> str:
        self._page_seq += 1
        target_id = f"cf-{self._page_seq}"
        self._pages[target_id] = page
        try:
            page.on("dialog", lambda dialog, tid=target_id: self._on_dialog(dialog, tid))
        except Exception as exc:  # health: allow BLE001 -- a page dying mid-registration is not fatal
            logger.debug("dialog listener registration failed on %s: %s", target_id, exc)
        return target_id

    def _prune_and_sync_pages(self) -> None:
        """Drop ids whose page closed or left the context; mint ids for pages the page itself opened
        (popups), so list_targets reflects the real browser. Runs on the driver thread."""
        live = list(self._context.pages)
        self._pages = {tid: page for tid, page in self._pages.items() if page in live and not page.is_closed()}
        if self._current is not None and self._current not in self._pages:
            self._current = None
        known = set(self._pages.values())
        for page in live:
            if page not in known and not page.is_closed():
                self._mint_id(page)

    def _op_create_target(self, url: str) -> str:
        page = self._context.new_page()
        target_id = self._mint_id(page)
        self._current = target_id
        if url and url != "about:blank":
            try:
                page.goto(url, wait_until="commit")
            except Exception as exc:
                # CDP's createTarget never reports navigation failure (the tab shows an error page);
                # Playwright raises. Surface the failure but don't leak the half-open target.
                self._close_target_id(target_id)
                raise DriverError(f"camoufox could not navigate the new target to {url!r}: {exc}") from exc
        return target_id

    def _close_target_id(self, target_id: str) -> None:
        page = self._pages.pop(target_id, None)
        if self._current == target_id:
            self._current = None
        if page is not None and not page.is_closed():
            page.close()

    # ── Dialog capture ───────────────────────────────────────────────────────
    # Proven on the real browser (frange-perf slice-3 probes): playwright auto-dismisses a dialog
    # with no listener; with one, the dialog stays open and page JS freezes behind it. The handler
    # fires ON THE DRIVER THREAD inside whichever operation is in flight (sync-playwright events
    # only dispatch while the thread is inside a playwright call, so an unsolicited dialog is
    # delivered by the next operation — never while the driver sits idle). The handler may answer
    # the dialog itself re-entrantly, and a foreign thread can supply the answer through pure-Python
    # state. Those facts make the CDP supervisor's shape portable: the handler IS the out-of-band
    # answerer. ``must_respond`` parks it on an Event; ``browser_dialog`` (or the watchdog, or
    # stop()) resolves the entry without any playwright contact, so the answer lands even though
    # the driver thread — and with it the whole command queue — is blocked inside the
    # dialog-triggering operation.

    def _on_dialog(self, dialog: Any, target_id: str) -> None:
        """Playwright dialog handler; runs on the driver thread inside the in-flight operation."""
        try:
            kind = str(dialog.type)
            message = str(dialog.message)
            default = str(dialog.default_value or "")
        except Exception as exc:  # health: allow BLE001 -- a dying dialog object leaves nothing to park
            logger.debug("dialog on %s died before capture: %s", target_id, exc)
            return
        auto = {_DIALOG_POLICY_AUTO_DISMISS: (False, None),
                _DIALOG_POLICY_AUTO_ACCEPT: (True, default)}.get(self._dialog_policy)
        if auto is not None:
            self._answer_dialog_object(dialog, accept=auto[0], prompt_text=auto[1])
            return
        with self._dialogs_lock:
            self._dialog_seq += 1
            dialog_id = f"cf-d-{self._dialog_seq}"
            entry = {"info": DialogInfo(dialog_id=dialog_id, type=kind, message=message, default_prompt=default),
                     "event": threading.Event(), "accept": False, "prompt_text": None,
                     "resolved": False, "by": "", "dialog": dialog, "target_id": target_id}
            self._pending_dialogs[dialog_id] = entry
        watchdog = threading.Timer(self._dialog_timeout_s, self._resolve_dialog,
                                   args=(dialog_id, False, None, "watchdog"))
        watchdog.daemon = True
        watchdog.start()
        logger.info("camoufox dialog %s (%s) parked on %s — awaiting browser_dialog or the %gs watchdog",
                    dialog_id, kind, target_id, self._dialog_timeout_s)
        entry["event"].wait()  # the driver thread parks here — intended; the page is frozen anyway
        watchdog.cancel()
        with self._dialogs_lock:
            done = self._pending_dialogs.pop(dialog_id, entry)
        self._answer_dialog_object(dialog, accept=done["accept"], prompt_text=done["prompt_text"])

    def _answer_dialog_object(self, dialog: Any, *, accept: bool, prompt_text: Optional[str]) -> None:
        """Apply the answer on the driver thread. A failure means the dialog already went away
        (navigation, browser close) — the page unblocks either way, so it is logged, never raised."""
        try:
            if accept:
                dialog.accept(prompt_text=prompt_text) if prompt_text is not None else dialog.accept()
            else:
                dialog.dismiss()
        except Exception as exc:  # health: allow BLE001 -- a dead dialog is already answered in effect
            logger.debug("dialog answer failed (dialog already gone): %s", exc)

    def _resolve_dialog(self, dialog_id: str, accept: bool, prompt_text: Optional[str], by: str) -> bool:
        """Supply a parked dialog's answer and release its handler. Pure Python — never touches the
        playwright object, so it is safe from any thread while the driver thread is parked. First
        resolver wins (agent before watchdog before driver stop)."""
        with self._dialogs_lock:
            entry = self._pending_dialogs.get(dialog_id)
            if entry is None or entry["resolved"]:
                return False
            entry.update(accept=accept, prompt_text=prompt_text, resolved=True, by=by)
            entry["event"].set()
            return True

    def _release_all_dialogs(self, by: str) -> None:
        with self._dialogs_lock:
            ids = list(self._pending_dialogs)
        for dialog_id in ids:
            self._resolve_dialog(dialog_id, False, None, by)

    def pending_dialogs(self) -> list[DialogInfo]:
        """JavaScript dialogs currently parked. BYPASSES the command queue by design: the queue is
        exactly what a parked dialog blocks, so a marshalled query could never answer. The lock
        only ever guards plain Python state."""
        with self._dialogs_lock:
            return [entry["info"] for entry in self._pending_dialogs.values()]

    def pending_dialogs_for(self, target_ids: set[str]) -> list[DialogInfo]:
        """Parked dialogs on ``target_ids`` only. A shared per-bot browser has other sessions'
        dialogs; a session's own dialog surface must not show or answer those."""
        with self._dialogs_lock:
            return [entry["info"] for entry in self._pending_dialogs.values()
                    if entry.get("target_id") in target_ids]

    def current_target_id(self) -> Optional[str]:
        """The attached target id, or None. Cheap probe BYPASSING the command queue — a cross-thread
        read of one object reference (atomic under the GIL), which can at worst be momentarily
        stale; the vault's ``has_page``/pin probes use it where a marshalled read could wedge
        behind a dialog-blocked queue."""
        return self._current

    def respond_to_dialog(self, dialog_id: str, *, accept: bool, prompt_text: Optional[str] = None) -> None:
        """Answer a parked dialog. Bypasses the command queue for the same reason as
        ``pending_dialogs`` — the actual accept/dismiss is applied by the parked handler on the
        driver thread, keeping every playwright object thread-confined."""
        with self._dialogs_lock:
            known = sorted(self._pending_dialogs)
        if not self._resolve_dialog(dialog_id, accept, prompt_text, "agent"):
            raise DriverError(f"dialog {dialog_id!r} is not pending (known: {known})")

    # ── Frame tree ───────────────────────────────────────────────────────────

    def frame_tree(self) -> list[dict]:
        """The attached target's frames, walked live (``page.frames`` is always current, so no event
        machine is needed). Entries: ``frame_id``, ``url``, ``name``, ``parent_frame_id``,
        ``is_main``, ``depth``. Ids are minted per playwright frame object — which the connection
        caches per guid — so one frame keeps its id across snapshots while it stays attached; ids
        mean nothing outside this driver."""
        def op() -> list[dict]:
            page = self._require_page()
            frames = list(page.frames)
            live = set(frames)
            for obj in list(self._frame_ids):
                if obj not in live:
                    del self._frame_ids[obj]

            def fid(frame: Any) -> str:
                if frame not in self._frame_ids:
                    self._frame_seq += 1
                    self._frame_ids[frame] = f"cf-f-{self._frame_seq}"
                return self._frame_ids[frame]

            out = []
            for frame in frames:
                parent = frame.parent_frame
                depth, walker = 0, frame
                while walker.parent_frame is not None and depth < 32:  # the cap is cycle paranoia
                    depth += 1
                    walker = walker.parent_frame
                out.append({"frame_id": fid(frame), "url": str(frame.url), "name": str(frame.name or ""),
                            "parent_frame_id": fid(parent) if parent is not None else None,
                            "is_main": parent is None, "depth": depth})
            return out

        return self._invoke(op, None)

    # ── Target lifecycle (public, marshalled) ────────────────────────────────

    def list_targets(self) -> list[TargetInfo]:

        def op() -> list[TargetInfo]:
            self._prune_and_sync_pages()
            out = []
            for target_id, page in self._pages.items():
                try:
                    title = page.title() if not page.is_closed() else ""
                except Exception:  # health: allow BLE001 -- a dying page still lists, without a title
                    title = ""
                out.append(TargetInfo(target_id=target_id, type="page",
                                      url="" if page.is_closed() else str(page.url), title=title or ""))
            return out

        return self._invoke(op, None)

    def create_target(self, url: str = "about:blank") -> str:
        return self._invoke(lambda: self._op_create_target(url), None)

    def close_target(self, target_id: str) -> None:

        def op() -> None:
            if target_id not in self._pages:
                raise DriverError(f"unknown target {target_id!r}")
            self._close_target_id(target_id)

        return self._invoke(op, None)

    def attach(self, target_id: str) -> None:

        def op() -> None:
            self._prune_and_sync_pages()
            page = self._pages.get(target_id)
            if page is None or page.is_closed():
                raise DriverError(f"unknown or closed target {target_id!r}")
            self._current = target_id

        return self._invoke(op, None)

    def activate_target(self, target_id: str) -> None:

        def op() -> None:
            page = self._pages.get(target_id)
            if page is None or page.is_closed():
                raise DriverError(f"unknown or closed target {target_id!r}")
            page.bring_to_front()

        return self._invoke(op, None)

    # ── Page operations (public, marshalled) ─────────────────────────────────

    def navigate(self, url: str, *, timeout: Optional[float] = None) -> None:
        return self._invoke(lambda: self._require_page().goto(url, wait_until="commit"), timeout)

    def evaluate(self, expression: str, *, timeout: Optional[float] = None) -> Any:
        # Playwright awaits a promise result and serializes the value by itself; a JavaScript
        # exception raises, which ``_invoke`` crosses as DriverError.
        return self._invoke(lambda: self._require_page().evaluate(expression), timeout)

    def insert_text(self, text: str, *, timeout: Optional[float] = None) -> None:
        return self._invoke(lambda: self._require_page().keyboard.insert_text(text), timeout)

    def click(self, x: float, y: float, *, button: str = "left", click_count: int = 1,
              timeout: Optional[float] = None) -> None:
        return self._invoke(lambda: self._require_page().mouse.click(x, y, button=button, click_count=click_count),
                            timeout)

    def scroll(self, x: float, y: float, dx: float, dy: float, *, timeout: Optional[float] = None) -> None:
        def op() -> None:
            page = self._require_page()
            page.mouse.move(x, y)  # playwright's wheel carries no position; it lands where the mouse is
            page.mouse.wheel(dx, dy)
        return self._invoke(op, timeout)

    def press_key(self, key: str, *, modifiers: int = 0, timeout: Optional[float] = None) -> None:
        """Playwright's keyboard already models physical keys (a shifted printable is pressed with
        Shift internally, and no synthetic ``char`` event is emitted for a shortcut chord — the
        quirk browser-harness hand-crafts around CDP), so the mapping is modifiers-down, press,
        modifiers-up."""
        def op() -> None:
            page = self._require_page()
            held = [name for bit, name in ((1, "Alt"), (2, "Control"), (4, "Meta"), (8, "Shift"))
                    if modifiers & bit]
            try:
                for mod in held:
                    page.keyboard.down(mod)
                page.keyboard.press("Space" if key == " " else key)
            finally:
                for mod in reversed(held):
                    page.keyboard.up(mod)
        return self._invoke(op, timeout)

    def set_input_files(self, selector: str, files: list[str], *, timeout: Optional[float] = None) -> None:
        def op() -> None:
            try:
                self._require_page().set_input_files(selector, list(files))
            except Exception as exc:
                if "no element" in str(exc).lower() or "not an <input" in str(exc).lower():
                    raise DriverError(f"no element for {selector!r}") from exc
                raise
        return self._invoke(op, timeout)

    def wait_network_idle(self, timeout: float = 10.0) -> bool:
        """Playwright's ``networkidle`` load state IS the harness's idle semantics (no network
        activity for 500 ms). The marshal deadline must outlive the wait itself, so the in-thread
        timeout is the caller's plus the driver's own grace."""
        def op() -> bool:
            try:
                self._require_page().wait_for_load_state("networkidle", timeout=timeout * 1000)
                return True
            except Exception as exc:
                if "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower():
                    return False
                raise
        return self._invoke(op, timeout + 10.0)

    def screenshot(self, *, fmt: str = "png", full_page: bool = False,
                   timeout: Optional[float] = None) -> bytes:
        return self._invoke(lambda: self._require_page().screenshot(type=fmt, full_page=full_page), timeout)

    def is_busy(self) -> bool:
        """An operation is running or queued. Cheap probe BYPASSING the command queue (like
        ``current_target_id``), so an opportunistic caller can decline to queue behind the agent."""
        return self._in_flight or not self._queue.empty()

    def capture_frame(self, *, quality: int = 60, timeout: Optional[float] = None,
                      skip_if_busy: bool = False,
                      target_id: Optional[str] = None) -> Optional[tuple[bytes, dict]]:
        """A viewport JPEG plus page metadata (``url``, ``title``, ``w``, ``h``) in ONE queued
        operation, for the live view. ``skip_if_busy`` returns None instead of queueing when the
        driver has work, so a periodic sampler only ever uses idle time and never delays the agent.
        ``target_id`` (a session view's tab) is selected inside the same operation."""
        if skip_if_busy and self.is_busy():
            return None

        def op() -> tuple[bytes, dict]:
            if target_id is not None:
                self._select_target(target_id)
            page = self._require_page()
            raw = page.screenshot(type="jpeg", quality=max(1, min(100, int(quality))), full_page=False)
            try:
                meta = page.evaluate(_FRAME_META_JS)
            except Exception:  # health: allow BLE001 -- a navigating page still yields its frame
                meta = None
            return bytes(raw), meta if isinstance(meta, dict) else {}

        return self._invoke(op, timeout)

    def get_cookies(self, *, timeout: Optional[float] = None) -> list[dict]:
        return self._invoke(lambda: list(self._context.cookies()), timeout)


# ── Engine integration (mirrors browser.lightpanda's registry) ─────────────────────────────────────
# Camoufox runs in-process, so there is no child-process record file and no orphan reaper: a dead
# Hermes takes the driver threads with it, and a live one reaps sessions through the janitor.

_drivers: dict[str, Any] = {}  # session name -> CamoufoxDriver (ephemeral) or CamoufoxDriverView
_drivers_lock = threading.Lock()
# One persistent Camoufox engine per profile DIRECTORY, shared by every session using it. Firefox's
# profile lock makes concurrent independent persistent contexts on one dir unsafe; one engine owns
# the profile and each session drives through its own tab-scoped view. Different dirs (different
# bots) have different entries and launch/drive concurrently. The engine stops when the last
# session's view releases it. Keying by the dir (not the home) also keeps two profiles that
# explicitly pin the SAME browser.user_data_dir on one engine, exactly like the Chromium launcher's
# shared-profile behavior — never two Firefoxes on one profile.
_profile_engines: dict[str, CamoufoxDriver] = {}
_profile_engine_refs: dict[str, int] = {}
_session_engine_keys: dict[str, str] = {}
# Held only across the slow first launch for one (home, profile dir). A global lock would make bot
# A's launch block bot B's, which is exactly the cross-profile parallelism requirement.
_profile_launch_locks: dict[str, threading.Lock] = {}


def _profile_launch_lock(key: str) -> threading.Lock:
    with _drivers_lock:
        return _profile_launch_locks.setdefault(key, threading.Lock())


def using_camoufox_engine() -> bool:
    """True when ``browser.engine`` is ``camoufox``."""
    from browser.session_cloud import get_browser_engine
    return get_browser_engine() == "camoufox"


def _new_engine(*, headless: bool, user_data_dir: str) -> tuple[Optional[CamoufoxDriver], Optional[str]]:
    try:
        from browser.session_cdp import get_dialog_policy_config
        policy, timeout_s = get_dialog_policy_config()
    except Exception:  # health: allow BLE001 -- a config read failure must not block a launch
        policy, timeout_s = _DIALOG_POLICY_MUST_RESPOND, _DEFAULT_DIALOG_TIMEOUT_S
    kwargs = {"user_data_dir": user_data_dir} if user_data_dir else {}
    driver = CamoufoxDriver(headless=headless, dialog_policy=policy, dialog_timeout_s=timeout_s, **kwargs)
    try:
        driver.start()
    except Exception as exc:  # health: allow BLE001 -- a launch failure is reported as the session error
        driver.stop()
        return None, f"camoufox could not be started: {exc}"
    return driver, None


def _persistent_view(session_name: str, *, headless: bool,
                     user_data_dir: str) -> tuple[Optional[Any], Optional[str]]:
    """Create/join the profile's engine and return this session's tab-scoped view."""
    from browser.camoufox_views import CamoufoxDriverView
    # Same canonical key for the same dir (case/relative spelling included), so an explicit
    # user_data_dir shared by two profiles never gets two Firefox engines on one profile.
    profile_key = os.path.normcase(os.path.abspath(os.path.expanduser(user_data_dir)))
    with _profile_launch_lock(profile_key):
        with _drivers_lock:
            existing = _drivers.get(session_name)
            if existing is not None:
                return existing, None
            engine = _profile_engines.get(profile_key)
            if engine is not None and not engine.is_alive():
                _profile_engines.pop(profile_key, None)
                _profile_engine_refs.pop(profile_key, None)
                for name, key in list(_session_engine_keys.items()):
                    if key == profile_key:
                        _session_engine_keys.pop(name, None)
                        _drivers.pop(name, None)
                engine = None
        if engine is None:
            engine, err = _new_engine(headless=headless, user_data_dir=user_data_dir)
            if engine is None:
                return None, err
            with _drivers_lock:
                _profile_engines[profile_key] = engine
                _profile_engine_refs[profile_key] = 0
        view = CamoufoxDriverView(engine)
        with _drivers_lock:
            _profile_engine_refs[profile_key] = _profile_engine_refs.get(profile_key, 0) + 1
            _session_engine_keys[session_name] = profile_key
            _drivers[session_name] = view
        logger.info("Started camoufox view for session %s on profile %s", session_name, user_data_dir)
        return view, None


def launch_camoufox(session_name: str, *, headless: bool = True,
                    user_data_dir: str = "") -> tuple[Optional[Any], Optional[str]]:
    """Start (or join) a Camoufox driver for ``session_name``; ``(driver, None)`` once the browser
    is up, else ``(None, error)``. Never raises. Dialog handling follows the same
    ``browser.dialog_policy`` / ``browser.dialog_timeout_s`` config the CDP supervisor reads.

    ``user_data_dir`` empty = the legacy one-ephemeral-driver-per-session behavior. A non-empty dir
    is the bot's persistent identity: every session of that profile shares ONE engine (Firefox
    cannot open two persistent contexts on one profile dir), while each session gets its own
    tab-scoped view. Same-profile launches serialize on a per-profile lock only for the launch;
    different profiles launch and drive concurrently.
    """
    if not camoufox_available():
        return None, ("browser.engine is 'camoufox' but the camoufox package is not installed. "
                      f"Install it with `{_CAMOUFOX_PACKAGE_HINT}` (the first fetch downloads ~1.3 GB), "
                      "or set browser.engine to auto.")
    if not user_data_dir:
        with _drivers_lock:
            existing = _drivers.get(session_name)
            if existing is not None:
                return existing, None
        engine, err = _new_engine(headless=headless, user_data_dir="")
        if engine is not None:
            with _drivers_lock:
                _drivers[session_name] = engine
            logger.info("Started camoufox driver for session %s", session_name)
        return engine, err
    return _persistent_view(session_name, headless=headless, user_data_dir=user_data_dir)


def get_driver(session_name: str) -> Optional[Any]:
    with _drivers_lock:
        return _drivers.get(session_name)


def stop_camoufox(session_name: str) -> None:
    """Release ``session_name``'s driver/view. An ephemeral driver stops immediately; a persistent
    per-profile engine stops only after its last session releases it."""
    with _drivers_lock:
        driver = _drivers.pop(session_name, None)
        profile_key = _session_engine_keys.pop(session_name, None)
        if profile_key is None:
            stop_engine = driver
        else:
            refs = _profile_engine_refs.get(profile_key, 0) - 1
            if refs > 0:
                _profile_engine_refs[profile_key] = refs
                return
            _profile_engine_refs.pop(profile_key, None)
            stop_engine = _profile_engines.pop(profile_key, None)
            if stop_engine is None and driver is not None:
                stop_engine = getattr(driver, "_engine", None)
    if stop_engine is not None:
        try:
            stop_engine.stop()
        except Exception as exc:  # health: allow BLE001 -- teardown must never abort
            logger.debug("camoufox stop failed for %s: %s", session_name, exc)
        else:
            logger.debug("Stopped camoufox driver for session %s", session_name)


def stop_all_camoufox() -> None:
    """Stop every engine this process started. Idempotent; safe from atexit."""
    with _drivers_lock:
        engines = list(_profile_engines.values())
        engines += [d for d in _drivers.values() if not hasattr(d, "_engine")]
        engines += [d._engine for d in _drivers.values() if hasattr(d, "_engine")]
        _drivers.clear()
        _profile_engines.clear()
        _profile_engine_refs.clear()
        _session_engine_keys.clear()
    seen = set()
    for engine in engines:
        if id(engine) in seen:
            continue
        seen.add(id(engine))
        try:
            engine.stop()
        except Exception as exc:  # health: allow BLE001 -- one stop failure must not skip the rest
            logger.debug("camoufox stop failed: %s", exc)


_task_drivers: dict[str, CamoufoxDriver] = {}
_task_drivers_lock = threading.Lock()


def register_task_driver(task_id: str, driver: CamoufoxDriver) -> None:
    """Record that ``task_id`` most recently drove ``driver`` (called from the browser_exec dispatch)."""
    with _task_drivers_lock:
        _task_drivers[task_id or "default"] = driver


def driver_for_task(task_id: str) -> Optional[CamoufoxDriver]:
    """The camoufox driver ``task_id`` most recently drove, or None. Dead drivers are dropped."""
    with _task_drivers_lock:
        driver = _task_drivers.get(task_id or "default")
    if driver is not None and not driver.is_alive():
        with _task_drivers_lock:
            if _task_drivers.get(task_id or "default") is driver:
                del _task_drivers[task_id or "default"]
        return None
    return driver
