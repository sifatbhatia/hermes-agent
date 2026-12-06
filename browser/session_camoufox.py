"""Camoufox engine scaffold — launch lifecycle only, not yet wired into session selection.

Status of the integration (see frange-perf branch history): every browser session in Hermes
carries a ``cdp_url`` and ``browser_exec`` speaks raw CDP to it — even the Lightpanda engine.
Camoufox is a Firefox fork driven exclusively through Playwright's protocol, so integrating it
as a third ``browser.engine`` means introducing a driver abstraction over the small CDP command
surface (``session_cdp.py`` uses ~20 methods, dominated by ``Runtime.evaluate``, with Playwright
equivalents for all of them). This module captures the proven launch half of that work:

- Camoufox runs Windows-native and headless through the ``camoufox`` python package (sync API,
  which must live in a dedicated thread: playwright's greenlet loop cannot share one).
- ``os="windows"`` pins the spoofed identity to the host OS so JS-level fingerprints don't
  contradict the machine's network-level fingerprint. Left un-pinned it claims Linux.
- First ``camoufox fetch`` downloads ~1.3 GB; the binary cache lives outside the repo.

Probed on this host: webdriver false, realistic plugins/mimeTypes/hardwareConcurrency,
1920x1080 screen, GPU-passed WebGL. Not yet proven: downloads, dialogs, frame tracking —
the pieces ``supervisor_*`` watches over CDP events today.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

_CAMOUFOX_PACKAGE_HINT = "pip install camoufox && python -m camoufox fetch"


def camoufox_available() -> bool:
    """Cheap availability probe: the package imports. The browser binary is fetched lazily on
    first launch (``camoufox fetch``), so presence here is necessary but not sufficient — the
    launch thread surfaces a fetch failure as its own error."""
    try:
        import camoufox  # noqa: F401
        return True
    except ImportError:
        return False


class CamoufoxDriver:
    """Owns one Camoufox browser on its own thread; every Playwright call is marshalled onto it.

    Playwright's sync API runs a greenlet event loop bound to the thread that started it, so the
    driver is a thread plus a command queue shaped like the future driver interface: evaluate,
    navigate, screenshot. Deliberately minimal — the integration session grows it toward the
    CDP surface ``session_cdp.py`` actually uses.
    """

    def __init__(self, *, headless: bool = True, os_pin: Optional[str] = "windows"):
        self._headless = headless
        self._os_pin = os_pin
        self._browser: Any = None
        self._page: Any = None
        self._cm: Any = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._error: Optional[BaseException] = None

    def start(self) -> "CamoufoxDriver":
        self._thread = threading.Thread(target=self._run, name="camoufox-driver", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=60):
            raise TimeoutError("camoufox did not start in 60s")
        if self._error is not None:
            raise RuntimeError(f"camoufox launch failed: {self._error}")
        return self

    def _run(self) -> None:
        try:
            from camoufox.sync_api import Camoufox

            kwargs: dict[str, Any] = {"headless": self._headless}
            if self._os_pin:
                kwargs["os"] = self._os_pin
            self._cm = Camoufox(**kwargs)
            self._browser = self._cm.__enter__()
            self._page = self._browser.new_page()
        except BaseException as exc:  # surfaces on the caller thread, never lost in the greenlet
            self._error = exc
        finally:
            self._ready.set()
        # The thread must outlive the calls marshalled onto it; the real driver turns this into a
        # command loop. The scaffold keeps the objects alive for the caller's direct use.
        # (Integration note: playwright sync objects are NOT thread-safe — all page/evaluate calls
        # in the real driver are invoked from this thread via a queue.)

    def stop(self) -> None:
        try:
            if self._cm is not None:
                self._cm.__exit__(None, None, None)
        except Exception as exc:
            logger.debug("camoufox stop raised: %s", exc)
