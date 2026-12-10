"""Tests for live browser viewport streaming & interactive takeover."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from browser.live_view import LiveBrowserManager, extract_step_label, extract_url_hint
from tui_gateway.frange.app import create_frange_app


class _FakeDriver:
    def __init__(self) -> None:
        self.alive = True
        self.url = "https://example.com/claim"
        self.title = "Submit a Claim"
        self.width = 1280
        self.height = 800
        self.actions: list[tuple[Any, ...]] = []
        self.shot_count = 0

    def is_alive(self) -> bool:
        return self.alive

    def screenshot(self, *, fmt: str = "jpeg", full_page: bool = False, timeout: float | None = None) -> bytes:
        self.shot_count += 1
        return f"FAKEJPEG-{self.shot_count}-{self.url}".encode("utf-8")

    def evaluate(self, expr: str, *, timeout: float | None = None) -> Any:
        if "history.back" in expr:
            self.actions.append(("back",))
            return None
        if "location.reload" in expr:
            self.actions.append(("reload",))
            return None
        return {"url": self.url, "title": self.title, "w": self.width, "h": self.height}

    def click(self, x: float, y: float, *, button: str = "left", click_count: int = 1, timeout: float | None = None) -> None:
        self.actions.append(("click", x, y, button, click_count))

    def scroll(self, x: float, y: float, dx: float, dy: float, *, timeout: float | None = None) -> None:
        self.actions.append(("scroll", x, y, dx, dy))

    def insert_text(self, text: str, *, timeout: float | None = None) -> None:
        self.actions.append(("type", text))

    def press_key(self, key: str, *, modifiers: int = 0, timeout: float | None = None) -> None:
        self.actions.append(("key", key, modifiers))

    def navigate(self, url: str, *, timeout: float | None = None) -> None:
        self.url = url
        self.actions.append(("navigate", url))


def test_extract_label_and_url_hint() -> None:
    code = "# Opening the claim form\nurl = 'https://settlement.example/form'\nnew_tab(url)\n"
    assert extract_step_label(code) == "Opening the claim form"
    assert extract_url_hint(code) == "https://settlement.example/form"
    assert extract_step_label("print(1)") == "Using browser..."


def test_live_browser_lifecycle_and_takeover(tmp_path: Path, monkeypatch) -> None:
    mgr = LiveBrowserManager()
    drv = _FakeDriver()
    monkeypatch.setattr(mgr, "_get_driver", lambda _state: drv)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)

    mgr.begin_exec("sess-1", task_id="sess-1", driver_session="cf-1", code="# Filing claim\nnew_tab('https://example.com/claim')")
    st_running = mgr.get_status("sess-1")
    assert st_running is not None
    assert st_running["active"] is True
    assert st_running["label"] == "Filing claim"

    meta = mgr.end_exec("sess-1", success=True)
    assert meta is not None
    assert meta["title"] == "Submit a Claim"
    assert meta["url"] == "https://example.com/claim"
    assert meta["snapshot_path"] and Path(meta["snapshot_path"]).is_file()

    # Interactive click with normalized coordinates [0.5, 0.25] on 1280x800 -> (640.0, 200.0)
    mgr.dispatch_input("sess-1", {"type": "click", "nx": 0.5, "ny": 0.25})
    assert ("click", 640.0, 200.0, "left", 1) in drv.actions

    # Type + submit, wheel, navigate, back, reload
    mgr.dispatch_input("sess-1", {"type": "type", "text": "sifat@tuta.io", "submit": True})
    assert ("type", "sifat@tuta.io") in drv.actions
    assert ("key", "Enter", 0) in drv.actions

    mgr.dispatch_input("sess-1", {"type": "wheel", "nx": 0.5, "ny": 0.5, "deltaY": 400})
    assert ("scroll", 640.0, 400.0, 0.0, 400.0) in drv.actions

    mgr.dispatch_input("sess-1", {"type": "navigate", "url": "example.org/next"})
    assert ("navigate", "https://example.org/next") in drv.actions

    mgr.dispatch_input("sess-1", {"type": "back"})
    assert ("back",) in drv.actions

    mgr.dispatch_input("sess-1", {"type": "reload"})
    assert ("reload",) in drv.actions


class _CoalescedDriver(_FakeDriver):
    """A driver with the one-operation ``capture_frame`` call (as CamoufoxDriver has)."""

    def __init__(self) -> None:
        super().__init__()
        self.captures: list[dict[str, Any]] = []
        self.busy = False
        self.pixels = "page-1"

    def capture_frame(self, *, quality: int = 60, timeout: float | None = None, skip_if_busy: bool = False):
        self.captures.append({"quality": quality, "skip_if_busy": skip_if_busy})
        if skip_if_busy and self.busy:
            return None
        return self.pixels.encode("utf-8"), {"url": self.url, "title": self.title, "w": 1920, "h": 946}


def _manager(monkeypatch, tmp_path: Path, drv: Any) -> LiveBrowserManager:
    mgr = LiveBrowserManager()
    monkeypatch.setattr(mgr, "_get_driver", lambda _state: drv)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    return mgr


def test_capture_is_one_driver_operation_and_unchanged_pages_keep_their_sequence(tmp_path: Path, monkeypatch) -> None:
    from browser import live_view

    drv = _CoalescedDriver()
    mgr = _manager(monkeypatch, tmp_path, drv)
    mgr.begin_exec("s", task_id="s", code="# Reading")
    mgr.end_exec("s", success=True)

    assert drv.shot_count == 0, "the coalesced call replaces screenshot() + evaluate()"
    assert drv.captures[-1]["quality"] == live_view._FINAL_JPEG_QUALITY, "the persisted snapshot stays crisp"
    seq = mgr.get_status("s")["seq"]
    assert (mgr.get_status("s")["width"], mgr.get_status("s")["height"]) == (1920, 946)

    monkeypatch.setattr(live_view, "_MIN_REFRESH_GAP_S", 0.0)
    assert mgr.get_frame("s", refresh=True)[2] == seq, "an identical frame does not bump the sequence"
    assert drv.captures[-1]["quality"] == live_view._live_quality()
    drv.pixels = "page-2"
    assert mgr.get_frame("s", refresh=True)[2] == seq + 1


def test_takeover_input_captures_once_and_the_following_poll_reuses_it(tmp_path: Path, monkeypatch) -> None:
    drv = _CoalescedDriver()
    mgr = _manager(monkeypatch, tmp_path, drv)
    mgr.begin_exec("s", task_id="s", code="# Reading")
    mgr.end_exec("s", success=True)
    before = len(drv.captures)

    drv.pixels = "after-click"
    mgr.dispatch_input("s", {"type": "click", "nx": 0.5, "ny": 0.5})
    data, _mime, _seq = mgr.get_frame("s")
    assert data == b"after-click"
    assert len(drv.captures) == before + 1, "one screenshot per click, not one per request"


def test_sampler_is_idle_without_a_viewer_and_never_queues_behind_the_agent(tmp_path: Path, monkeypatch) -> None:
    import time as _time
    from browser import live_view

    monkeypatch.setattr(live_view, "_SAMPLE_INTERVAL_S", 0.02)
    monkeypatch.setattr(live_view, "_SAMPLE_START_DELAY_S", 0.0)
    drv = _CoalescedDriver()
    mgr = _manager(monkeypatch, tmp_path, drv)
    mgr.begin_exec("s", task_id="s", code="# Working")
    _time.sleep(0.15)
    assert drv.captures == [], "nobody is watching: the agent's browser is left alone"

    mgr.get_frame("s")  # a viewer arrives
    drv.captures.clear()
    drv.busy = True
    _time.sleep(0.15)
    mgr.end_exec("s", success=True)
    sampled = drv.captures[:-1]  # the last one is end_exec's final frame
    assert sampled and all(c["skip_if_busy"] for c in sampled)


def test_an_unknown_session_never_resolves_to_another_conversations_browser(tmp_path: Path, monkeypatch) -> None:
    import pytest

    drv = _CoalescedDriver()
    mgr = _manager(monkeypatch, tmp_path, drv)
    # Another conversation (a Telegram bot, say) is the most recent browser in the registry.
    mgr.begin_exec("telegram-session", task_id="telegram-session", code="# Bot browsing")
    mgr.end_exec("telegram-session", success=True)
    shots = tmp_path / "cache" / "screenshots"
    (shots / "browser_live_old-thread_1000.jpg").write_bytes(b"old thread's own snapshot")

    # An old card from a different thread: its own history, never the bot's live browser.
    assert mgr.get_status("old-thread") is None
    assert mgr.get_frame("old-thread") == (b"old thread's own snapshot", "image/jpeg", 0)
    assert mgr.get_frame("thread-with-no-history") is None
    with pytest.raises(LookupError):
        mgr.dispatch_input("old-thread", {"type": "click", "nx": 0.5, "ny": 0.5})
    assert drv.actions == [], "nothing was sent to the other conversation's browser"

    # `latest` still means the most recent browser for viewing, but cannot be used to control it.
    assert mgr.get_status("latest")["sessionId"] == "telegram-session"
    with pytest.raises(LookupError):
        mgr.dispatch_input("latest", {"type": "click", "nx": 0.5, "ny": 0.5})
    assert drv.actions == []

    # The session's own id, and its registered aliases, still work.
    mgr.begin_exec("thread-a", task_id="task-a", driver_session="cf-a", code="# Mine")
    assert mgr.get_status("task-a")["sessionId"] == "thread-a"
    assert mgr.get_status("cf-a")["sessionId"] == "thread-a"
    mgr.dispatch_input("thread-a", {"type": "click", "nx": 0.5, "ny": 0.5})
    assert ("click", 640.0, 400.0, "left", 1) in drv.actions
    mgr.end_exec("thread-a", success=True)


def test_frame_falls_back_to_the_persisted_snapshot_after_a_restart(tmp_path: Path, monkeypatch) -> None:
    shots = tmp_path / "cache" / "screenshots"
    shots.mkdir(parents=True)
    (shots / "browser_live_sess-old_1000.jpg").write_bytes(b"older")
    (shots / "browser_live_sess-old_2000.jpg").write_bytes(b"newer")
    (shots / "browser_live_other_3000.jpg").write_bytes(b"other-session")
    mgr = _manager(monkeypatch, tmp_path, None)  # a fresh process: no in-memory sessions

    assert mgr.get_frame("sess-old") == (b"newer", "image/jpeg", 0)
    assert mgr.get_frame("latest") == (b"other-session", "image/jpeg", 0)
    assert mgr.get_frame("never-existed") is None


def test_long_poll_returns_as_soon_as_a_newer_frame_is_captured(tmp_path: Path, monkeypatch) -> None:
    import threading
    import time as _time

    drv = _CoalescedDriver()
    mgr = _manager(monkeypatch, tmp_path, drv)
    mgr.begin_exec("s", task_id="s", code="# Reading")
    mgr.end_exec("s", success=True)
    seq = mgr.get_status("s")["seq"]

    started = _time.perf_counter()
    assert mgr.get_frame("s", after=seq, wait=0.05)[2] == seq  # nothing new: times out
    assert _time.perf_counter() - started >= 0.04

    def change() -> None:
        _time.sleep(0.05)
        drv.pixels = "changed"
        mgr.capture_now("s")

    threading.Thread(target=change, daemon=True).start()
    started = _time.perf_counter()
    data, _mime, new_seq = mgr.get_frame("s", after=seq, wait=3.0)
    assert (data, new_seq) == (b"changed", seq + 1)
    assert _time.perf_counter() - started < 1.5


def test_camoufox_driver_withdraws_operations_whose_caller_timed_out(monkeypatch) -> None:
    import threading

    import pytest

    from browser.driver import DriverError
    from browser.session_camoufox import CamoufoxDriver

    monkeypatch.setattr(CamoufoxDriver, "_boot", lambda self: None)
    monkeypatch.setattr(CamoufoxDriver, "_teardown", lambda self: None)
    drv = CamoufoxDriver(headless=True, os_pin="windows")
    drv.start()
    try:
        release, entered, ran = threading.Event(), threading.Event(), []
        blocker = threading.Thread(
            target=lambda: drv._invoke(lambda: (entered.set(), release.wait(5)), 10.0), daemon=True)
        blocker.start()
        assert entered.wait(2)
        assert drv.is_busy()
        assert drv.capture_frame(skip_if_busy=True) is None, "a sampler declines instead of queueing"
        with pytest.raises(DriverError, match="timed out"):
            drv._invoke(lambda: ran.append("abandoned"), 0.05)
        release.set()
        blocker.join(2)
        assert drv._invoke(lambda: "next", 2.0) == "next"
        assert ran == [], "the abandoned operation never runs ahead of the agent's next one"
        assert not drv.is_busy()
    finally:
        drv.stop()


def test_frange_browser_routes_long_poll_and_downscale(tmp_path: Path, monkeypatch) -> None:
    import io

    from PIL import Image

    from browser import live_view

    buf = io.BytesIO()
    Image.new("RGB", (1920, 946), (18, 17, 16)).save(buf, "JPEG", quality=80)
    drv = _CoalescedDriver()
    drv.capture_frame = lambda **_kw: (buf.getvalue(), {"url": drv.url, "title": drv.title, "w": 1920, "h": 946})  # type: ignore[method-assign]
    monkeypatch.setattr(live_view.LIVE_BROWSER, "_get_driver", lambda _state: drv)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    live_view.LIVE_BROWSER.begin_exec("sess-lp", task_id="sess-lp", code="# Checking page")
    live_view.LIVE_BROWSER.end_exec("sess-lp", success=True)

    app, _hub = create_frange_app(runner=None, token="test-tok", port=8788)
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-tok"}

    full = client.get("/api/browser/live/sess-lp/frame", headers=headers)
    seq = int(full.headers["x-browser-seq"])
    assert Image.open(io.BytesIO(full.content)).width == 1920

    assert client.get(f"/api/browser/live/sess-lp/frame?after={seq}&wait=20", headers=headers).status_code == 304
    assert client.get(f"/api/browser/live/sess-lp/frame?after={seq - 1}", headers=headers).status_code == 200

    small = client.get("/api/browser/live/sess-lp/frame?w=900", headers=headers)
    assert small.status_code == 200
    assert Image.open(io.BytesIO(small.content)).size == (960, 473)
    assert len(small.content) < len(full.content)

    assert client.get("/api/browser/live/sess-lp/frame").status_code == 401


def test_frange_browser_routes_status_frame_etag_and_input(tmp_path: Path, monkeypatch) -> None:
    from browser import live_view

    drv = _FakeDriver()
    monkeypatch.setattr(live_view.LIVE_BROWSER, "_get_driver", lambda _state: drv)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)

    live_view.LIVE_BROWSER.begin_exec("sess-route", task_id="sess-route", code="# Checking page")
    live_view.LIVE_BROWSER.end_exec("sess-route", success=True)

    app, _hub = create_frange_app(runner=None, token="test-tok", port=8788)
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-tok"}

    r_status = client.get("/api/browser/live/sess-route/status", headers=headers)
    assert r_status.status_code == 200
    assert r_status.json()["title"] == "Submit a Claim"

    r_frame = client.get("/api/browser/live/sess-route/frame", headers=headers)
    assert r_frame.status_code == 200
    assert r_frame.headers["content-type"].startswith("image/jpeg")
    etag = r_frame.headers["etag"]

    r_304 = client.get("/api/browser/live/sess-route/frame", headers={**headers, "If-None-Match": etag})
    assert r_304.status_code == 304

    r_in = client.post("/api/browser/live/sess-route/input", headers=headers, json={"type": "click", "nx": 0.25, "ny": 0.5})
    assert r_in.status_code == 200
    assert r_in.json()["ok"] is True
    assert ("click", 320.0, 400.0, "left", 1) in drv.actions
