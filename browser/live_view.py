"""Live browser viewport streaming and interactive takeover for Interfrange.

Captures live JPEG frames + page metadata (URL, title, viewport dimensions) from
active Camoufox or CDP/Chromium browser sessions while ``browser_exec`` runs,
persists one crisp final snapshot for thread history, and routes interactive
takeover actions (click, scroll/wheel, type, key, navigate, back, forward, reload)
back to the active browser page using normalized ``[0..1]`` viewport coordinates.
"""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("browser.live_view")

_STEP_COMMENT_RE = re.compile(r"^\s*#\s*(.+?)\s*$")
_URL_HINT_RE = re.compile(r"https?://[^\s'\"`)\]>]+", re.IGNORECASE)
_MAX_SESSIONS = 32
# The sampler only captures while a client is actually watching (a frame/status request within
# the window), and then only in the driver's idle time: nobody watching costs the agent nothing.
_SAMPLE_INTERVAL_S = 0.33
_SAMPLE_START_DELAY_S = 0.35
_VIEWER_WINDOW_S = 4.0
# A client-requested refresh on an idle browser re-captures at most this often; closer requests
# share the frame already in the buffer (input dispatch + poll no longer double-capture).
_MIN_REFRESH_GAP_S = 0.3
_MAX_FRAME_WAIT_S = 5.0
# Streaming frames trade a little quality for ~25% fewer bytes; the persisted snapshot stays crisp.
_LIVE_JPEG_QUALITY = 60
_FINAL_JPEG_QUALITY = 82
_SCALED_WIDTHS = (640, 960, 1280)
_SCALED_CACHE_MAX = 6
_SNAPSHOT_PREFIX = "browser_live_"
_LATEST_ALIASES = ("", "latest", "active", "default")


def _safe_session_id(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", session_id or "")[:32] or "session"


def _live_quality() -> int:
    """``browser.live_view.quality`` (1-100) from config, else the default. Read once."""
    global _cached_quality
    if _cached_quality is None:
        quality = _LIVE_JPEG_QUALITY
        try:
            from hermes_cli.config import load_config
            cfg = ((load_config() or {}).get("browser") or {}).get("live_view") or {}
            quality = max(20, min(95, int(cfg.get("quality", quality))))
        except Exception:
            pass
        _cached_quality = quality
    return _cached_quality


_cached_quality: Optional[int] = None


def extract_step_label(code: str | None) -> str:
    """Return the first `# comment` step description from browser_exec code, or a short fallback."""
    if not code:
        return "Browsing..."
    for line in str(code).splitlines()[:8]:
        s = line.strip()
        if not s:
            continue
        m = _STEP_COMMENT_RE.match(s)
        if m:
            return m.group(1)[:90]
        break
    return "Using browser..."


def extract_url_hint(code: str | None) -> str:
    if not code:
        return ""
    m = _URL_HINT_RE.search(str(code))
    return m.group(0)[:240] if m else ""


@dataclass
class LiveBrowserSession:
    session_id: str
    task_id: str = ""
    driver_session: Optional[str] = None
    active: bool = False
    label: str = "Using browser..."
    url: str = ""
    title: str = ""
    width: int = 1280
    height: int = 800
    frame_bytes: bytes = b""
    frame_mime: str = "image/jpeg"
    frame_seq: int = 0
    updated_at: float = field(default_factory=time.time)
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    success: Optional[bool] = None
    snapshot_path: str = ""
    captured_at: float = 0.0
    last_viewed_at: float = 0.0
    _stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _sampler: Optional[threading.Thread] = field(default=None, repr=False)

    def to_status_dict(self, *, browser_open: bool) -> dict[str, Any]:
        return {
            "sessionId": self.session_id,
            "active": self.active,
            "browserOpen": browser_open,
            "interactive": browser_open,
            "label": self.label,
            "url": self.url,
            "title": self.title,
            "width": self.width,
            "height": self.height,
            "seq": self.frame_seq,
            "hasFrame": bool(self.frame_bytes),
            "updatedAt": round(self.updated_at, 3),
            "startedAt": round(self.started_at, 3),
            "finishedAt": round(self.finished_at, 3) if self.finished_at else None,
            "success": self.success,
            "snapshotPath": self.snapshot_path or None,
        }


class LiveBrowserManager:
    """Thread-safe registry for live browser frame buffers and interactive takeover."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, LiveBrowserSession] = {}
        self._aliases: dict[str, str] = {}
        self._latest_id: Optional[str] = None
        self._frame_cond = threading.Condition(self._lock)
        self._scaled: dict[tuple[int, int, int], tuple[bytes, str]] = {}

    def _resolve_locked(self, session_id: str) -> Optional[LiveBrowserSession]:
        """The session registered under ``session_id`` (or an alias of it), else None.

        An id that is not registered NEVER resolves to some other session: every profile's browsing
        (other threads, Telegram, cron, sub-agents) shares this registry, so "the most recent one"
        would show — and let a viewer control — a browser that belongs to a different conversation.
        Only the explicit ``latest`` aliases mean "most recent".
        """
        sid = (session_id or "").strip()
        if sid in _LATEST_ALIASES:
            return self._sessions.get(self._latest_id) if self._latest_id else None
        state = self._sessions.get(sid)
        if state is not None:
            return state
        target = self._aliases.get(sid)
        return self._sessions.get(target) if target else None

    def _get_driver(self, state: LiveBrowserSession) -> Any:
        try:
            from browser.session_camoufox import driver_for_task, get_driver
        except Exception:
            return None
        drv = None
        if state.driver_session:
            drv = get_driver(state.driver_session)
        if drv is None and state.task_id:
            drv = driver_for_task(state.task_id)
        if drv is not None:
            try:
                if drv.is_alive():
                    return drv
            except Exception:
                return None
        return None

    def _get_cdp(self, state: LiveBrowserSession) -> Any:
        if not state.task_id:
            return None
        try:
            from browser.supervisor import SUPERVISOR_REGISTRY
            return SUPERVISOR_REGISTRY.capture(state.task_id)
        except Exception:
            return None

    def is_browser_open(self, state: LiveBrowserSession) -> bool:
        if self._get_driver(state) is not None:
            return True
        cdp = self._get_cdp(state)
        return bool(cdp is not None and cdp.is_valid())

    def begin_exec(
        self,
        session_id: str,
        *,
        task_id: Optional[str] = None,
        driver_session: Optional[str] = None,
        code: Optional[str] = None,
    ) -> LiveBrowserSession:
        key = (session_id or task_id or "default").strip() or "default"
        label = extract_step_label(code)
        url_hint = extract_url_hint(code)
        now = time.time()

        with self._lock:
            state = self._sessions.get(key)
            if state is None:
                state = LiveBrowserSession(session_id=key)
                self._sessions[key] = state
                while len(self._sessions) > _MAX_SESSIONS:
                    oldest_key = min(self._sessions, key=lambda k: self._sessions[k].updated_at)
                    if oldest_key == key:
                        break
                    self._sessions.pop(oldest_key, None)
            state.task_id = task_id or state.task_id or key
            if driver_session:
                state.driver_session = driver_session
            state.active = True
            state.label = label
            if url_hint and not state.url:
                state.url = url_hint
            state.started_at = now
            state.finished_at = None
            state.success = None
            state.updated_at = now
            state._stop_event.clear()
            if task_id and task_id != key:
                self._aliases[task_id] = key
            if driver_session and driver_session != key:
                self._aliases[driver_session] = key
            self._latest_id = key
            self._frame_cond.notify_all()

            if state._sampler is None or not state._sampler.is_alive():
                t = threading.Thread(
                    target=self._sample_loop,
                    args=(key,),
                    name=f"browser-live-{key[:12]}",
                    daemon=True,
                )
                state._sampler = t
                t.start()
        return state

    def _sample_loop(self, key: str) -> None:
        # Short initial delay so navigation starts before first screenshot.
        time.sleep(_SAMPLE_START_DELAY_S)
        while True:
            with self._lock:
                state = self._sessions.get(key)
                if state is None or not state.active or state._stop_event.is_set():
                    return
                stop_ev = state._stop_event
                watched = time.time() - state.last_viewed_at < _VIEWER_WINDOW_S
            if watched:
                try:
                    # skip_if_busy: sample only in the driver's idle time, never queued behind
                    # (or ahead of) the agent's own browser operations.
                    self.capture_now(key, timeout=1.2, skip_if_busy=True)
                except Exception as exc:
                    logger.debug("Live browser sample tick skipped for %s: %s", key, exc)
            if stop_ev.wait(_SAMPLE_INTERVAL_S):
                return

    def _capture_from_driver(self, driver: Any, timeout: float, *, quality: int,
                             skip_if_busy: bool = False) -> Optional[tuple[bytes, str, str, int, int]]:
        meta: Any = None
        coalesced = getattr(driver, "capture_frame", None)
        if callable(coalesced):
            # Frame + page info in ONE driver operation.
            got = coalesced(quality=quality, timeout=timeout, skip_if_busy=skip_if_busy)
            if not got:
                return None
            raw, meta = got
        else:
            # Drivers without the coalesced call: screenshot, then a separate page-info read.
            raw = driver.screenshot(fmt="jpeg", full_page=False, timeout=timeout)
            if raw:
                try:
                    meta = driver.evaluate(
                        "({url: location.href || '', title: document.title || '', w: window.innerWidth || 1280, h: window.innerHeight || 800})",
                        timeout=min(timeout, 1.0),
                    )
                except Exception:
                    meta = None
        if not raw:
            return None
        url, title, w, h = "", "", 1280, 800
        if isinstance(meta, dict):
            url = str(meta.get("url") or "")
            title = str(meta.get("title") or "")
            w = int(meta.get("w") or 1280)
            h = int(meta.get("h") or 800)
        return bytes(raw), url, title, max(1, w), max(1, h)

    def _capture_from_cdp(self, cdp: Any, timeout: float, *, quality: int) -> Optional[tuple[bytes, str, str, int, int]]:
        if not cdp.is_valid():
            return None
        shot = cdp.call(
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": quality},
            session_id=cdp.page_session_id or None,
            timeout=timeout,
        )
        data_b64 = ((shot or {}).get("result") or {}).get("data")
        if not isinstance(data_b64, str) or not data_b64:
            return None
        raw = base64.b64decode(data_b64)
        url, title, w, h = "", "", 1280, 800
        try:
            ev = cdp.call(
                "Runtime.evaluate",
                {
                    "expression": "({url: location.href || '', title: document.title || '', w: window.innerWidth || 1280, h: window.innerHeight || 800})",
                    "returnByValue": True,
                },
                session_id=cdp.page_session_id or None,
                timeout=min(timeout, 1.0),
            )
            val = (((ev or {}).get("result") or {}).get("result") or {}).get("value")
            if isinstance(val, dict):
                url = str(val.get("url") or "")
                title = str(val.get("title") or "")
                w = int(val.get("w") or 1280)
                h = int(val.get("h") or 800)
        except Exception:
            pass
        return raw, url, title, max(1, w), max(1, h)

    def capture_now(self, session_id: str, *, timeout: float = 2.0, quality: Optional[int] = None,
                    skip_if_busy: bool = False) -> Optional[LiveBrowserSession]:
        with self._lock:
            state = self._resolve_locked(session_id)
            if state is None:
                return None
        q = _live_quality() if quality is None else quality
        # Stamp the attempt, not just success: a closed browser must not be re-probed every poll.
        state.captured_at = time.time()
        driver = self._get_driver(state)
        captured = None
        if driver is not None:
            try:
                captured = self._capture_from_driver(driver, timeout=timeout, quality=q, skip_if_busy=skip_if_busy)
            except Exception as exc:
                logger.debug("Camoufox live capture failed: %s", exc)
        if captured is None and driver is None:
            cdp = self._get_cdp(state)
            if cdp is not None:
                try:
                    captured = self._capture_from_cdp(cdp, timeout=timeout, quality=q)
                except Exception as exc:
                    logger.debug("CDP live capture failed: %s", exc)
        if captured is None:
            return state
        raw, url, title, w, h = captured
        with self._lock:
            now = time.time()
            # An unchanged page keeps its sequence number, so pollers get 304s instead of
            # re-downloading and re-decoding an identical frame.
            if raw != state.frame_bytes or state.frame_mime != "image/jpeg":
                state.frame_bytes = raw
                state.frame_mime = "image/jpeg"
                state.frame_seq += 1
            if url:
                state.url = url
            if title:
                state.title = title
            state.width = w
            state.height = h
            state.updated_at = now
            self._frame_cond.notify_all()
        return state

    def _snapshot_dir(self) -> Path:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()) / "cache" / "screenshots"

    def _disk_frame(self, session_id: str, state: Optional[LiveBrowserSession] = None) -> Optional[tuple[bytes, str, int]]:
        """The persisted snapshot for a session whose frame buffer is gone (gateway restart) —
        sequence 0, so any live frame captured later supersedes it."""
        candidates: list[Path] = []
        if state is not None and state.snapshot_path:
            candidates.append(Path(state.snapshot_path))
        else:
            sid = (session_id or "").strip()
            prefix = _SNAPSHOT_PREFIX if sid in _LATEST_ALIASES else f"{_SNAPSHOT_PREFIX}{_safe_session_id(sid)}_"

            def stamp(p: Path) -> int:
                tail = p.stem.rsplit("_", 1)[-1]
                return int(tail) if tail.isdigit() else 0

            try:
                found = [p for p in self._snapshot_dir().iterdir()
                         if p.name.startswith(prefix) and p.suffix.lower() == ".jpg"]
            except Exception:
                found = []
            candidates.extend(sorted(found, key=stamp, reverse=True)[:1])
        for path in candidates:
            try:
                if path.is_file() and path.stat().st_size > 0:
                    mime = {".webp": "image/webp", ".png": "image/png"}.get(path.suffix.lower(), "image/jpeg")
                    return path.read_bytes(), mime, 0
            except Exception as exc:
                logger.debug("Could not read persisted browser snapshot %s: %s", path, exc)
        return None

    def scale_frame(self, data: bytes, mime: str, seq: int, max_width: int) -> tuple[bytes, str]:
        """``data`` downscaled to one of a few fixed widths (cached per frame) for small viewers;
        the original when it is already narrow enough or Pillow is unavailable."""
        width = next((w for w in _SCALED_WIDTHS if w >= max_width), None)
        if width is None or not data:
            return data, mime
        key = (hash(data), seq, width)
        with self._lock:
            hit = self._scaled.get(key)
        if hit is not None:
            return hit
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(data)) as im:
                if im.width <= width:
                    return data, mime
                im.draft("RGB", (width, max(1, round(im.height * width / im.width))))
                out = im.convert("RGB").resize(
                    (width, max(1, round(im.height * width / im.width))), Image.BILINEAR)
            buf = io.BytesIO()
            out.save(buf, "JPEG", quality=_live_quality())
            scaled = (buf.getvalue(), "image/jpeg")
        except Exception as exc:
            logger.debug("Live frame downscale skipped: %s", exc)
            return data, mime
        with self._lock:
            while len(self._scaled) >= _SCALED_CACHE_MAX:
                self._scaled.pop(next(iter(self._scaled)))
            self._scaled[key] = scaled
        return scaled

    def _persist_snapshot(self, state: LiveBrowserSession) -> str:
        if not state.frame_bytes:
            return ""
        try:
            from hermes_constants import get_hermes_home
            out_dir = Path(get_hermes_home()) / "cache" / "screenshots"
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_id = _safe_session_id(state.session_id)
            ts = int(time.time() * 1000)
            target = out_dir / f"{_SNAPSHOT_PREFIX}{safe_id}_{ts}.jpg"
            target.write_bytes(state.frame_bytes)
            return str(target)
        except Exception as exc:
            logger.debug("Could not persist browser live snapshot: %s", exc)
            return ""

    def end_exec(
        self,
        session_id: str,
        *,
        success: bool = True,
        existing_screenshot_path: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            state = self._resolve_locked(session_id)
            if state is None:
                return None
            state._stop_event.set()
            state.active = False
            state.success = success
            state.finished_at = time.time()

        # Always capture one final clean frame after browser_exec finishes (full quality: this is
        # the frame persisted for thread history).
        try:
            self.capture_now(state.session_id, timeout=2.5, quality=_FINAL_JPEG_QUALITY)
        except Exception:
            pass

        # If capture failed but the script itself saved a screenshot, load it into the frame buffer.
        if not state.frame_bytes and existing_screenshot_path:
            try:
                p = Path(existing_screenshot_path)
                if p.is_file() and p.stat().st_size > 0:
                    data = p.read_bytes()
                    mime = "image/webp" if p.suffix.lower() == ".webp" else (
                        "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
                    )
                    with self._lock:
                        state.frame_bytes = data
                        state.frame_mime = mime
                        state.frame_seq += 1
                        state.snapshot_path = str(p)
                        state.updated_at = time.time()
            except Exception:
                pass

        snapshot_path = existing_screenshot_path or ""
        if not snapshot_path or not Path(snapshot_path).is_file():
            snapshot_path = self._persist_snapshot(state)
        with self._lock:
            if snapshot_path:
                state.snapshot_path = snapshot_path
            state.updated_at = time.time()
            self._frame_cond.notify_all()
            return {
                "session_id": state.session_id,
                "url": state.url,
                "title": state.title,
                "label": state.label,
                "width": state.width,
                "height": state.height,
                "snapshot_path": state.snapshot_path or None,
                "success": success,
            }

    def get_status(self, session_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            state = self._resolve_locked(session_id)
            if state is None:
                return None
        browser_open = self.is_browser_open(state)
        with self._lock:
            return state.to_status_dict(browser_open=browser_open)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self._sessions.values(), key=lambda s: s.updated_at, reverse=True)
        return [s.to_status_dict(browser_open=self.is_browser_open(s)) for s in items]

    def get_frame(self, session_id: str, *, refresh: bool = False, after: Optional[int] = None,
                  wait: float = 0.0) -> Optional[tuple[bytes, str, int]]:
        """The newest frame as ``(bytes, mime, seq)``.

        ``refresh`` asks for a fresh capture of a browser no ``browser_exec`` is driving (a running
        exec is sampled already); captures are throttled, so overlapping requests share one.
        ``after`` + ``wait`` long-poll: block up to ``wait`` seconds for a frame newer than
        ``after``. With no in-memory frame (gateway restart) the persisted snapshot is served.
        """
        now = time.time()
        with self._lock:
            state = self._resolve_locked(session_id)
            if state is not None:
                state.last_viewed_at = now
                want_capture = not state.frame_bytes or (refresh and not state.active)
                delay = _MIN_REFRESH_GAP_S - (now - state.captured_at)
        if state is None:
            return self._disk_frame(session_id)
        if want_capture:
            if delay > 0:
                time.sleep(delay)
            # Another request may have captured while this one waited out the gap: share its frame.
            if time.time() - state.captured_at >= _MIN_REFRESH_GAP_S:
                self.capture_now(state.session_id, timeout=2.0)
        if after is not None and wait > 0:
            deadline = time.time() + min(wait, _MAX_FRAME_WAIT_S)
            with self._frame_cond:
                while state.frame_seq <= after:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    self._frame_cond.wait(timeout=remaining)
                    state.last_viewed_at = time.time()
        with self._lock:
            if state.frame_bytes:
                return state.frame_bytes, state.frame_mime, state.frame_seq
        return self._disk_frame(session_id, state)

    def wait_next_frame(self, session_id: str, last_seq: int, *, timeout: float = 2.0) -> Optional[tuple[bytes, str, int, bool]]:
        with self._frame_cond:
            state = self._resolve_locked(session_id)
            if state is None:
                return None
            if state.frame_seq <= last_seq:
                self._frame_cond.wait(timeout=timeout)
            state = self._resolve_locked(session_id)
            if state is None or not state.frame_bytes:
                return None
            return state.frame_bytes, state.frame_mime, state.frame_seq, state.active

    def dispatch_input(self, session_id: str, action: dict[str, Any]) -> dict[str, Any]:
        """Execute an interactive user takeover action against the live browser page.

        Control requires the session's own id: ``latest`` is accepted for viewing only, because
        "whichever browser ran most recently" is not something a viewer can knowingly drive.
        """
        if (session_id or "").strip() in _LATEST_ALIASES:
            raise LookupError("A browser session id is required to control a browser")
        with self._lock:
            state = self._resolve_locked(session_id)
            if state is None:
                raise LookupError("No active browser session found")
            w, h = max(1, state.width), max(1, state.height)
            state.last_viewed_at = time.time()

        kind = str(action.get("type") or "").strip().lower()
        if not kind:
            raise ValueError("Missing input action type")

        driver = self._get_driver(state)
        if driver is not None:
            self._dispatch_camoufox_input(driver, kind, action, w, h)
        else:
            cdp = self._get_cdp(state)
            if cdp is None or not cdp.is_valid():
                raise RuntimeError("Browser is no longer open for interactive control")
            self._dispatch_cdp_input(cdp, kind, action, w, h)

        # Brief settle so DOM / navigation paints before capturing the fresh frame.
        time.sleep(0.22 if kind in ("navigate", "back", "forward", "reload") else 0.12)
        self.capture_now(state.session_id, timeout=2.5)
        return self.get_status(state.session_id) or {}

    def _scaled_xy(self, action: dict[str, Any], w: int, h: int) -> tuple[float, float]:
        if "nx" in action and "ny" in action:
            nx = max(0.0, min(1.0, float(action["nx"])))
            ny = max(0.0, min(1.0, float(action["ny"])))
            return round(nx * w, 1), round(ny * h, 1)
        x = max(0.0, min(float(w), float(action.get("x", w / 2))))
        y = max(0.0, min(float(h), float(action.get("y", h / 2))))
        return x, y

    def _normalize_url(self, raw: str) -> str:
        url = str(raw or "").strip()
        if not url:
            raise ValueError("URL is required")
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
            url = "https://" + url
        return url

    def _dispatch_camoufox_input(self, driver: Any, kind: str, action: dict[str, Any], w: int, h: int) -> None:
        if kind == "click":
            x, y = self._scaled_xy(action, w, h)
            btn = str(action.get("button") or "left")
            count = max(1, min(3, int(action.get("clickCount") or 1)))
            driver.click(x, y, button=btn, click_count=count, timeout=5.0)
        elif kind in ("wheel", "scroll"):
            x, y = self._scaled_xy(action, w, h)
            dx = float(action.get("deltaX") or 0.0)
            dy = float(action.get("deltaY") or 360.0)
            driver.scroll(x, y, dx, dy, timeout=5.0)
        elif kind == "type":
            text = str(action.get("text") or "")
            if text:
                driver.insert_text(text, timeout=5.0)
            if action.get("submit") is True:
                driver.press_key("Enter", timeout=5.0)
        elif kind == "key":
            key = str(action.get("key") or "").strip()
            if not key:
                raise ValueError("key is required")
            mods = int(action.get("modifiers") or 0)
            driver.press_key(key, modifiers=mods, timeout=5.0)
        elif kind == "navigate":
            url = self._normalize_url(str(action.get("url") or ""))
            driver.navigate(url, timeout=15.0)
        elif kind == "back":
            driver.evaluate("window.history.back()", timeout=5.0)
        elif kind == "forward":
            driver.evaluate("window.history.forward()", timeout=5.0)
        elif kind == "reload":
            driver.evaluate("window.location.reload()", timeout=8.0)
        else:
            raise ValueError(f"Unsupported browser input action: {kind}")

    def _dispatch_cdp_input(self, cdp: Any, kind: str, action: dict[str, Any], w: int, h: int) -> None:
        sid = cdp.page_session_id or None
        if kind == "click":
            x, y = self._scaled_xy(action, w, h)
            btn = str(action.get("button") or "left")
            count = max(1, min(3, int(action.get("clickCount") or 1)))
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session_id=sid, timeout=5.0)
            cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": btn, "clickCount": count}, session_id=sid, timeout=5.0)
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": btn, "clickCount": count}, session_id=sid, timeout=5.0)
        elif kind in ("wheel", "scroll"):
            x, y = self._scaled_xy(action, w, h)
            dx = float(action.get("deltaX") or 0.0)
            dy = float(action.get("deltaY") or 360.0)
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy}, session_id=sid, timeout=5.0)
        elif kind == "type":
            text = str(action.get("text") or "")
            if text:
                cdp.call("Input.insertText", {"text": text}, session_id=sid, timeout=5.0)
            if action.get("submit") is True:
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "windowsVirtualKeyCode": 13}, session_id=sid, timeout=5.0)
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "windowsVirtualKeyCode": 13}, session_id=sid, timeout=5.0)
        elif kind == "key":
            key = str(action.get("key") or "").strip()
            if not key:
                raise ValueError("key is required")
            vk_map = {"Enter": 13, "Backspace": 8, "Tab": 9, "Escape": 27, "ArrowDown": 40, "ArrowUp": 38, "ArrowLeft": 37, "ArrowRight": 39}
            vk = vk_map.get(key, 0)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "windowsVirtualKeyCode": vk}, session_id=sid, timeout=5.0)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "windowsVirtualKeyCode": vk}, session_id=sid, timeout=5.0)
        elif kind == "navigate":
            url = self._normalize_url(str(action.get("url") or ""))
            cdp.call("Page.navigate", {"url": url}, session_id=sid, timeout=15.0)
        elif kind == "back":
            cdp.call("Runtime.evaluate", {"expression": "window.history.back()"}, session_id=sid, timeout=5.0)
        elif kind == "forward":
            cdp.call("Runtime.evaluate", {"expression": "window.history.forward()"}, session_id=sid, timeout=5.0)
        elif kind == "reload":
            cdp.call("Page.reload", {}, session_id=sid, timeout=8.0)
        else:
            raise ValueError(f"Unsupported browser input action: {kind}")


LIVE_BROWSER = LiveBrowserManager()
