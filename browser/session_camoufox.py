"""Camoufox local engine: a stealth Firefox driven through Playwright behind ``BrowserDriver``.

With ``browser.engine: camoufox``, each browser session owns one ``CamoufoxDriver`` and every
browser operation is marshalled onto the driver's dedicated thread: playwright's sync API runs a
greenlet event loop bound to the thread that started it, and its objects are NOT thread-safe, so
the driver is a thread plus a command queue and every public method is a closure executed there.

Proven facts (see the frange-perf branch history):

- Camoufox runs Windows-native and headless through the ``camoufox`` python package (sync API).
- ``os`` pinning ties the spoofed identity to the host OS so JS-level fingerprints don't contradict
  the machine's network-level fingerprint. Left un-pinned it claims Linux.
- First ``camoufox fetch`` downloads ~1.3 GB; the binary cache lives outside the repo.

Probed on this host: webdriver false, realistic plugins/mimeTypes/hardwareConcurrency, 1920x1080
screen, GPU-passed WebGL. Not yet proven: downloads, dialogs, frame tracking — the pieces
``supervisor_*`` watches over CDP events today. Camoufox has NO CDP endpoint, so a session on it
carries no ``cdp_url``: ``browser_exec`` (which drives the CDP-only browser-harness), the CDP
supervisor and the raw ``browser_cdp`` passthrough cannot serve it yet — see the package docs.
"""

from __future__ import annotations

import concurrent.futures
import logging
import queue
import threading
from typing import Any, Callable, Optional

from browser.driver import BrowserDriver, DriverError, TargetInfo

logger = logging.getLogger(__name__)

_CAMOUFOX_PACKAGE_HINT = "pip install camoufox && python -m camoufox fetch"

_START_TIMEOUT_S = 60.0  # first launch may unpack the fetched browser; the download itself is manual
_STOP_JOIN_TIMEOUT_S = 15.0


def camoufox_available() -> bool:
    """Cheap availability probe: the package imports. The browser binary is fetched lazily on
    first launch (``camoufox fetch``), so presence here is necessary but not sufficient — the
    launch thread surfaces a fetch failure as its own error."""
    try:
        import camoufox  # noqa: F401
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

    def __init__(self, *, headless: bool = True, os_pin: Optional[str] = None, timeout: float = 20.0) -> None:
        self._headless = headless
        self._os_pin = _host_os_pin() if os_pin is None else os_pin
        self._default_timeout = timeout
        self._queue: "queue.Queue[Optional[tuple[Callable[[], Any], concurrent.futures.Future]]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._boot_error: Optional[BaseException] = None
        self._stop_requested = False
        # ── Driver-thread-confined state below: never touched off-thread. ──
        self._cm: Any = None
        self._browser_or_context: Any = None
        self._context: Any = None
        self._pages: dict[str, Any] = {}  # driver-minted target id -> playwright Page
        self._page_seq = 0
        self._current: Optional[str] = None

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
        except BaseException as exc:  # surfaces on the caller thread, never lost in the greenlet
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
            try:
                fut.set_result(op())
            except BaseException as exc:
                fut.set_exception(exc)
        self._teardown()

    def _boot(self) -> None:
        """Start the browser and resolve the page-owning context. Runs on the driver thread."""
        from camoufox.sync_api import Camoufox

        kwargs: dict[str, Any] = {"headless": self._headless}
        if self._os_pin:
            kwargs["os"] = self._os_pin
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

    def _mint_id(self, page: Any) -> str:
        self._page_seq += 1
        target_id = f"cf-{self._page_seq}"
        self._pages[target_id] = page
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

    def get_cookies(self, *, timeout: Optional[float] = None) -> list[dict]:
        return self._invoke(lambda: list(self._context.cookies()), timeout)


# ── Engine integration (mirrors browser.lightpanda's registry) ─────────────────────────────────────
# Camoufox runs in-process, so there is no child-process record file and no orphan reaper: a dead
# Hermes takes the driver threads with it, and a live one reaps sessions through the janitor.

_drivers: dict[str, CamoufoxDriver] = {}
_drivers_lock = threading.Lock()


def using_camoufox_engine() -> bool:
    """True when ``browser.engine`` is ``camoufox``."""
    from browser.session_cloud import get_browser_engine
    return get_browser_engine() == "camoufox"


def launch_camoufox(session_name: str, *, headless: bool = True) -> tuple[Optional[CamoufoxDriver], Optional[str]]:
    """Start a Camoufox driver for ``session_name``; ``(driver, None)`` once the browser is up,
    else ``(None, error)``. Never raises."""
    if not camoufox_available():
        return None, ("browser.engine is 'camoufox' but the camoufox package is not installed. "
                      f"Install it with `{_CAMOUFOX_PACKAGE_HINT}` (the first fetch downloads ~1.3 GB), "
                      "or set browser.engine to auto.")
    driver = CamoufoxDriver(headless=headless)
    try:
        driver.start()
    except Exception as exc:  # health: allow BLE001 -- a launch failure is reported as the session error
        driver.stop()
        return None, f"camoufox could not be started: {exc}"
    with _drivers_lock:
        _drivers[session_name] = driver
    logger.info("Started camoufox driver for session %s", session_name)
    return driver, None


def get_driver(session_name: str) -> Optional[CamoufoxDriver]:
    with _drivers_lock:
        return _drivers.get(session_name)


def stop_camoufox(session_name: str) -> None:
    """Stop the driver for ``session_name`` (and with it the browser) and drop it from the registry."""
    with _drivers_lock:
        driver = _drivers.pop(session_name, None)
    if driver is not None:
        driver.stop()
        logger.debug("Stopped camoufox driver for session %s", session_name)


def stop_all_camoufox() -> None:
    """Stop every driver this process started. Idempotent; safe from atexit."""
    with _drivers_lock:
        names = list(_drivers)
    for name in names:
        try:
            stop_camoufox(name)
        except Exception as exc:  # health: allow BLE001 -- one stop failure must not skip the rest
            logger.debug("camoufox stop failed for %s: %s", name, exc)
