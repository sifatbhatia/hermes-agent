"""Interface-conformance tests for ``browser.driver_cdp.CDPDriver`` — no real browser.

The fake is a real loopback WebSocket server (``websockets.sync.server``, the pattern
``tests/browser/test_browser_real_profile.py`` established for the cookie-jar read) implementing a
scriptable in-memory DevTools endpoint: targets, flat sessions, per-method error injection, event
injection and blackholed methods. The driver under test connects to it exactly as it would to a
Chromium endpoint, so the wire contract (ids, ``sessionId`` routing, event skipping) is what the
assertions pin — not a mock's opinion of it.
"""

from __future__ import annotations

import json
import threading

import pytest

from browser.driver import DriverError
from browser.driver_cdp import CDPDriver


class FakeDevtools:
    """A scriptable DevTools endpoint. ``handle`` runs per-connection on a server thread; all shared
    state is under the lock because several connections can be live at once."""

    def __init__(self):
        self.lock = threading.Lock()
        self.commands = []  # (method, params, session_id) in arrival order
        self.error_on: dict[str, dict] = {}  # method -> CDP error payload to answer with
        self.blackhole: set[str] = set()  # methods that never get a reply (timeout tests)
        self.inject_before_reply = []  # frames sent ahead of the next reply (events, foreign ids)
        self._target_seq = 0
        self._session_seq = 0
        self.targets: dict[str, dict] = {}
        self.eval_result = {"type": "number", "value": 42}
        self.eval_exception: dict | None = None  # exceptionDetails payload for Runtime.evaluate
        self.cookies = [{"name": "auth", "domain": ".example.com"}]

    def handle(self, ws):
        for raw in ws:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            method = msg.get("method")
            if not method:
                continue
            with self.lock:
                self.commands.append((method, msg.get("params") or {}, msg.get("sessionId")))
                error = self.error_on.get(method)
                blackholed = method in self.blackhole
                injected = list(self.inject_before_reply)
                self.inject_before_reply.clear()
                result = self._answer(method, msg.get("params") or {}, msg.get("sessionId"))
            for frame in injected:
                ws.send(frame if isinstance(frame, str) else json.dumps(frame))
            if blackholed:
                continue
            reply = {"id": msg["id"]}
            if error is not None:
                reply["error"] = error
            else:
                reply["result"] = result
            ws.send(json.dumps(reply))

    def _answer(self, method, params, session_id):
        if method == "Target.getTargets":
            return {"targetInfos": [dict(info, targetId=tid) for tid, info in self.targets.items()]}
        if method == "Target.createTarget":
            self._target_seq += 1
            target_id = f"target-{self._target_seq}"
            self.targets[target_id] = {"type": "page", "url": params.get("url", ""), "title": ""}
            return {"targetId": target_id}
        if method == "Target.closeTarget":
            self.targets.pop(params.get("targetId"), None)
            return {"success": True}
        if method == "Target.attachToTarget":
            self._session_seq += 1
            return {"sessionId": f"session-{self._session_seq}"}
        if method == "Runtime.evaluate":
            out = {"result": dict(self.eval_result)}
            if self.eval_exception is not None:
                out["exceptionDetails"] = dict(self.eval_exception)
            return out
        if method == "Page.captureScreenshot":
            import base64
            return {"data": base64.b64encode(b"png-bytes").decode()}
        if method == "Storage.getCookies":
            return {"cookies": list(self.cookies)}
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelector":
            return {"nodeId": 42}
        return {}


def _serve_fake():
    """Start the fake endpoint on a loopback port; return (server, FakeDevtools, ws_url)."""
    from websockets.sync.server import serve

    fake = FakeDevtools()
    server = serve(fake.handle, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.socket.getsockname()[1]
    return server, fake, f"ws://127.0.0.1:{port}/devtools/browser/fake"


@pytest.fixture
def endpoint():
    server, fake, url = _serve_fake()
    try:
        yield fake, url
    finally:
        server.shutdown()


def _started_driver(url):
    driver = CDPDriver(url, timeout=5.0)
    driver.start()
    return driver


class TestTargetLifecycle:
    def test_create_target_attaches_with_flatten_and_enables_domains(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            target_id = driver.create_target("https://example.com")
            assert target_id == "target-1"
            methods = [c[0] for c in fake.commands]
            # The wire sequence the pre-driver clients ran: create, attach, Page.enable, Runtime.enable.
            assert methods == ["Target.createTarget", "Target.attachToTarget", "Page.enable", "Runtime.enable"]
            attach = fake.commands[1]
            assert attach[1] == {"targetId": "target-1", "flatten": True}
            assert attach[2] is None  # browser level: no sessionId
            assert fake.commands[2][2] == "session-1"  # Page.enable rides the attached session
        finally:
            driver.stop()

    def test_page_operations_carry_the_attached_session_id(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.evaluate("1 + 1")
            eval_cmd = next(c for c in fake.commands if c[0] == "Runtime.evaluate")
            assert eval_cmd[2] == "session-1"
        finally:
            driver.stop()

    def test_close_target_detaches_when_current(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            target_id = driver.create_target()
            driver.close_target(target_id)
            assert "target-1" not in fake.targets
            with pytest.raises(DriverError, match="no target"):
                driver.evaluate("1")
        finally:
            driver.stop()

    def test_list_targets_maps_target_infos(self, endpoint):
        _fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target("https://example.com/x")
            targets = driver.list_targets()
            assert [(t.target_id, t.type, t.url) for t in targets] == [
                ("target-1", "page", "https://example.com/x")]
        finally:
            driver.stop()

    def test_attach_to_second_target_moves_the_session(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            first = driver.create_target()
            second = driver.create_target()
            assert first != second
            driver.attach(first)
            # The driver holds one session at a time: creating the second target detached the
            # first one's session, and the explicit re-attach detached the second one's.
            detaches = [c[1]["sessionId"] for c in fake.commands if c[0] == "Target.detachFromTarget"]
            assert detaches == ["session-1", "session-2"]
            driver.evaluate("1")
            eval_cmd = [c for c in fake.commands if c[0] == "Runtime.evaluate"][-1]
            assert eval_cmd[2] == "session-3"  # the re-attach's fresh session
        finally:
            driver.stop()


class TestEvaluate:
    def test_value_unwrapped(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            assert driver.evaluate("1 + 41") == 42
            params = [c for c in fake.commands if c[0] == "Runtime.evaluate"][-1][1]
            assert params["expression"] == "1 + 41"
            assert params["returnByValue"] is True and params["awaitPromise"] is True
        finally:
            driver.stop()

    def test_undefined_comes_back_none(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            fake.eval_result = {"type": "undefined"}
            assert driver.evaluate("undefined") is None
        finally:
            driver.stop()

    def test_non_serializable_comes_back_as_description(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            fake.eval_result = {"type": "function", "description": "function foo() {}"}
            assert driver.evaluate("() => 1") == "function foo() {}"
        finally:
            driver.stop()

    def test_javascript_exception_raises_driver_error(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            fake.eval_exception = {"text": "Uncaught ReferenceError",
                                   "exception": {"description": "x is not defined"}}
            with pytest.raises(DriverError, match="x is not defined"):
                driver.evaluate("x")
        finally:
            driver.stop()


class TestWireRobustness:
    def test_events_and_foreign_frames_are_skipped_while_awaiting(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            fake.inject_before_reply = [
                {"method": "Page.frameNavigated", "params": {"frame": {}}, "sessionId": "session-1"},
                {"id": 9999, "result": {}},  # another call's reply id, never ours
                [1, 2, 3],  # valid JSON but not a protocol object
                "not json at all",  # raw text: genuinely invalid JSON on the wire
            ]
            assert driver.evaluate("1") == 42
        finally:
            driver.stop()

    def test_cdp_error_raises_driver_error(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            fake.error_on["Target.createTarget"] = {"code": -32000, "message": "target crashed"}
            with pytest.raises(DriverError, match="target crashed"):
                driver.create_target()
        finally:
            driver.stop()

    def test_timeout_raises_driver_error(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            fake.blackhole.add("Runtime.evaluate")
            with pytest.raises(DriverError, match="timed out"):
                driver.evaluate("1", timeout=0.5)
        finally:
            driver.stop()

    def test_operations_before_attach_raise(self, endpoint):
        _fake, url = endpoint
        driver = _started_driver(url)
        try:
            with pytest.raises(DriverError, match="no target"):
                driver.evaluate("1")
            with pytest.raises(DriverError, match="no target"):
                driver.navigate("https://example.com")
            with pytest.raises(DriverError, match="no target"):
                driver.insert_text("x")
        finally:
            driver.stop()

    def test_operations_before_start_raise(self, endpoint):
        _, url = endpoint
        driver = CDPDriver(url)
        with pytest.raises(DriverError, match="not started"):
            driver.list_targets()


class TestPageOperations:
    def test_click_sends_press_then_release(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.click(10, 20)
            clicks = [c for c in fake.commands if c[0] == "Input.dispatchMouseEvent"]
            assert [c[1]["type"] for c in clicks] == ["mousePressed", "mouseReleased"]
            assert clicks[0][1] == {"type": "mousePressed", "x": 10, "y": 20, "button": "left", "clickCount": 1}
        finally:
            driver.stop()

    def test_insert_text(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.insert_text("s3cret")
            cmd = [c for c in fake.commands if c[0] == "Input.insertText"][-1]
            assert cmd[1] == {"text": "s3cret"}
            assert cmd[2] == "session-1"
        finally:
            driver.stop()

    def test_click_passes_button_and_click_count(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.click(10, 20, button="middle", click_count=2)
            clicks = [c for c in fake.commands if c[0] == "Input.dispatchMouseEvent"]
            assert all(c[1]["button"] == "middle" and c[1]["clickCount"] == 2 for c in clicks)
        finally:
            driver.stop()

    def test_scroll_is_a_mousewheel_event(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.scroll(5, 6, 10, -300)
            cmd = [c for c in fake.commands if c[0] == "Input.dispatchMouseEvent"][-1]
            assert cmd[1] == {"type": "mouseWheel", "x": 5, "y": 6, "deltaX": 10, "deltaY": -300}
        finally:
            driver.stop()

    def test_press_key_printable_char_sequence(self, endpoint):
        """A printable character is keyDown + char + keyUp with US-layout physical-key metadata —
        the exact trusted-input shape browser-harness documents for press_key."""
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.press_key("a")
            events = [c[1] for c in fake.commands if c[0] == "Input.dispatchKeyEvent"]
            assert [e["type"] for e in events] == ["keyDown", "char", "keyUp"]
            assert events[0]["code"] == "KeyA" and events[0]["windowsVirtualKeyCode"] == 65
            assert events[1]["text"] == "a"
        finally:
            driver.stop()

    def test_press_key_named_key_has_no_char_event(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.press_key("Enter")
            events = [c[1] for c in fake.commands if c[0] == "Input.dispatchKeyEvent"]
            assert [e["type"] for e in events] == ["keyDown", "keyUp"]
            assert events[0]["windowsVirtualKeyCode"] == 13
        finally:
            driver.stop()

    def test_press_key_shortcut_modifier_suppresses_char(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.press_key("a", modifiers=2)  # Ctrl+A: a shortcut chord never types the letter
            events = [c[1] for c in fake.commands if c[0] == "Input.dispatchKeyEvent"]
            assert [e["type"] for e in events] == ["keyDown", "keyUp"]
            assert events[0]["modifiers"] == 2
        finally:
            driver.stop()

    def test_press_key_shifted_char_implies_shift(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.press_key("A")
            events = [c[1] for c in fake.commands if c[0] == "Input.dispatchKeyEvent"]
            assert events[0]["modifiers"] == 8
        finally:
            driver.stop()

    def test_set_input_files_walks_the_dom_chain(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.set_input_files("#f", ["/tmp/a.png"])
            methods = [c[0] for c in fake.commands]
            assert methods[-3:] == ["DOM.getDocument", "DOM.querySelector", "DOM.setFileInputFiles"]
            query = [c for c in fake.commands if c[0] == "DOM.querySelector"][-1]
            assert query[1] == {"nodeId": 1, "selector": "#f"}
            setter = [c for c in fake.commands if c[0] == "DOM.setFileInputFiles"][-1]
            assert setter[1] == {"files": ["/tmp/a.png"], "nodeId": 42}
        finally:
            driver.stop()

    def test_wait_network_idle_is_explicitly_unimplemented(self, endpoint):
        """Network-idle needs the Network event stream — the supervisor's surface, not this client's."""
        _, url = endpoint
        driver = _started_driver(url)
        try:
            with pytest.raises(NotImplementedError):
                driver.wait_network_idle(1.0)
        finally:
            driver.stop()

    def test_navigate(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            driver.navigate("https://example.com/inbox")
            cmd = [c for c in fake.commands if c[0] == "Page.navigate"][-1]
            assert cmd[1] == {"url": "https://example.com/inbox"}
        finally:
            driver.stop()

    def test_screenshot_decodes_base64(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            assert driver.screenshot() == b"png-bytes"
            cmd = [c for c in fake.commands if c[0] == "Page.captureScreenshot"][-1]
            assert cmd[1] == {"format": "png", "captureBeyondViewport": False}
        finally:
            driver.stop()

    def test_cookies_are_read_at_browser_level(self, endpoint):
        fake, url = endpoint
        driver = _started_driver(url)
        try:
            driver.create_target()
            cookies = driver.get_cookies()
            assert cookies == [{"name": "auth", "domain": ".example.com"}]
            cmd = [c for c in fake.commands if c[0] == "Storage.getCookies"][-1]
            assert cmd[2] is None  # browser level: the cookie store spans every target
        finally:
            driver.stop()


class TestLifecycle:
    def test_is_alive_tracks_start_and_stop(self, endpoint):
        _, url = endpoint
        driver = CDPDriver(url)
        assert not driver.is_alive()
        driver.start()
        assert driver.is_alive()
        driver.stop()
        assert not driver.is_alive()
        driver.stop()  # idempotent

    def test_start_failure_raises_driver_error(self):
        driver = CDPDriver("ws://127.0.0.1:1/devtools/browser/none", timeout=1.0)
        with pytest.raises(DriverError, match="could not connect"):
            driver.start()

    def test_dialog_and_frame_surface_is_explicitly_unimplemented(self, endpoint):
        """The event surface belongs to the CDP supervisor until it is ported behind the driver;
        raising (rather than silently dropping events) is the contract."""
        _, url = endpoint
        driver = _started_driver(url)
        try:
            with pytest.raises(NotImplementedError):
                driver.pending_dialogs()
            with pytest.raises(NotImplementedError):
                driver.respond_to_dialog("d-1", accept=True)
            with pytest.raises(NotImplementedError):
                driver.frame_tree()
        finally:
            driver.stop()

    def test_driver_is_abc_conformant(self, endpoint):
        from browser.driver import BrowserDriver
        _, url = endpoint
        assert isinstance(_started_driver(url), BrowserDriver)
