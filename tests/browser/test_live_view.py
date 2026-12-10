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
