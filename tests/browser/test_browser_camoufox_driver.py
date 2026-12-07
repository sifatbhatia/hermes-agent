"""Unit tests for ``browser.session_camoufox.CamoufoxDriver`` — no real camoufox install.

A fake ``camoufox`` package is injected into ``sys.modules`` (the driver's import is deferred to
boot, so the injection seam needs no import hooks). The fake's page/context objects record the
thread every method runs on: the central contract under test is the command-queue marshalling —
playwright's sync objects are not thread-safe, so EVERY call must land on the driver thread — plus
result/exception propagation across the boundary and the lifecycle of the thread itself.
"""

from __future__ import annotations

import sys
import threading
import types
from unittest.mock import patch

import pytest

from browser.driver import BrowserDriver, DriverError
from browser.session_camoufox import CamoufoxDriver


class FakeKeyboard:
    def __init__(self, page):
        self._page = page

    def insert_text(self, text):
        self._page._record("insert_text", text)

    def press(self, key):
        self._page._record("key_press", key)

    def down(self, key):
        self._page._record("key_down", key)

    def up(self, key):
        self._page._record("key_up", key)


class FakeMouse:
    def __init__(self, page):
        self._page = page

    def click(self, x, y, button="left", click_count=1):
        self._page._record("click", x, y, button, click_count)

    def move(self, x, y):
        self._page._record("mouse_move", x, y)

    def wheel(self, dx, dy):
        self._page._record("wheel", dx, dy)


class FakeDialog:
    """A playwright Dialog: read-only type/message/default_value, answered exactly once."""

    def __init__(self, type="alert", message="a dialog", default_value=""):
        self.type = type
        self.message = message
        self.default_value = default_value
        self.answered = None  # ("accept", prompt_text) | ("dismiss", None) once the handler answers

    def accept(self, prompt_text=None):
        self.answered = ("accept", prompt_text)

    def dismiss(self):
        self.answered = ("dismiss", None)


class FakeFrame:
    """A playwright Frame: url/name/parent_frame, identity-stable like the connection's cached objects."""

    def __init__(self, url, name="", parent_frame=None):
        self.url = url
        self.name = name
        self.parent_frame = parent_frame


class FakePage:
    def __init__(self, context):
        self.context = context
        self.url = "about:blank"
        self.calls = []  # (method, thread_ident) in arrival order
        self.keyboard = FakeKeyboard(self)
        self.mouse = FakeMouse(self)
        self.eval_script = lambda expr: f"evaluated:{expr}"
        self._closed = False
        self.gate = None  # optional threading.Event a call blocks on (timeout tests)
        self.dialog_handlers = []
        self.scripted_dialog = None  # a FakeDialog the evaluate trigger fires
        self.frames = []

    def _record(self, method, *args):
        self.calls.append((method, threading.get_ident(), args))
        if self.gate is not None:
            self.gate.wait(timeout=30)  # a real page call blocking on the browser

    def on(self, event, handler):
        self._record("on", event)
        if event == "dialog":
            self.dialog_handlers.append(handler)

    def _fire_dialog(self, dialog):
        """What the browser does when page JS opens a dialog: dispatch to the listeners, inside
        whatever call is in flight. A parking handler blocks THIS call — exactly like the real thing."""
        for handler in list(self.dialog_handlers):
            handler(dialog)

    def evaluate(self, expression):
        self._record("evaluate")
        if expression == "throw()":
            raise RuntimeError("playwright-js-error")
        if expression == "trigger_dialog()" and self.scripted_dialog is not None:
            self._fire_dialog(self.scripted_dialog)  # blocks here while a must_respond handler parks
            return f"after-dialog:{self.scripted_dialog.answered}"
        return self.eval_script(expression)

    def goto(self, url, wait_until=None):
        self._record("goto")
        if url == "https://unreachable.invalid":
            raise RuntimeError("NS_ERROR_UNKNOWN_HOST")
        self.url = url

    def screenshot(self, type="png", full_page=False):
        self._record("screenshot")
        return b"fake-image-bytes"

    def title(self):
        self._record("title")
        return "Fake title"

    def set_input_files(self, selector, files):
        self._record("set_input_files", selector, files)

    def wait_for_load_state(self, state, timeout=None):
        self._record("wait_for_load_state", state, timeout)
        if self.context.idle_times_out:
            raise RuntimeError("Timeout 30000ms exceeded")

    def close(self):
        self._record("close")
        self._closed = True
        if self in self.context.pages:
            self.context.pages.remove(self)

    def is_closed(self):
        return self._closed

    def bring_to_front(self):
        self._record("bring_to_front")


class FakeContext:
    """Duck-typed as a BrowserContext (has ``pages``), the shape current camoufox releases yield."""

    def __init__(self):
        self.pages = []
        self.thread_idents = set()
        self.idle_times_out = False

    def new_page(self):
        page = FakePage(self)
        self.pages.append(page)
        return page

    def cookies(self):
        return [{"name": "session", "domain": ".example.com", "sameSite": "Lax"}]


class FakeCamoufox:
    """The ``camoufox.sync_api.Camoufox`` context manager; class-level records for assertions."""

    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.context = FakeContext()
        self.entered_on = None
        self.exited_on = None
        FakeCamoufox.instances.append(self)

    def __enter__(self):
        self.entered_on = threading.get_ident()
        if self.kwargs.get("headless") == "explode":
            raise RuntimeError("browser binary missing")
        return self.context

    def __exit__(self, *args):
        self.exited_on = threading.get_ident()
        return False


@pytest.fixture
def fake_camoufox_module():
    """Inject the fake camoufox package; the driver imports it lazily at boot on its own thread."""
    FakeCamoufox.instances = []
    package = types.ModuleType("camoufox")
    sync_api = types.ModuleType("camoufox.sync_api")
    sync_api.Camoufox = FakeCamoufox
    package.sync_api = sync_api
    with patch.dict(sys.modules, {"camoufox": package, "camoufox.sync_api": sync_api}):
        yield FakeCamoufox


@pytest.fixture
def driver(fake_camoufox_module):
    d = CamoufoxDriver(headless=True, os_pin="windows", timeout=5.0)
    d.start()
    try:
        yield d
    finally:
        d.stop()


def _driver_thread_ident(driver) -> int:
    assert driver._thread is not None
    return driver._thread.ident


class TestMarshalling:
    """The command-queue contract: every operation body executes on the driver thread."""

    def test_boot_runs_on_the_driver_thread(self, driver, fake_camoufox_module):
        instance = fake_camoufox_module.instances[0]
        assert instance.entered_on == _driver_thread_ident(driver)
        assert instance.entered_on != threading.get_ident()

    def test_operations_run_on_the_driver_thread(self, driver):
        target_id = driver.create_target()
        driver.evaluate("1 + 1")
        driver.insert_text("hello")
        driver.click(5, 6)
        driver.screenshot()
        driver.get_cookies()
        driver.navigate("https://example.com")
        driver.activate_target(target_id)
        page = driver._pages[target_id]  # reading test-side state is fine; calling is what is banned
        driver_ident = _driver_thread_ident(driver)
        assert page.calls, "no page calls recorded"
        methods = [c[0] for c in page.calls]
        for expected in ("goto", "evaluate", "insert_text", "click", "screenshot", "bring_to_front"):
            assert expected in methods, f"{expected} never reached the page"
        assert all(ident == driver_ident for _, ident, _ in page.calls)
        assert driver_ident != threading.get_ident()

    def test_results_cross_the_boundary(self, driver):
        driver.create_target()
        assert driver.evaluate("document.title") == "evaluated:document.title"
        assert driver.screenshot() == b"fake-image-bytes"
        assert driver.get_cookies() == [{"name": "session", "domain": ".example.com", "sameSite": "Lax"}]

    def test_operation_errors_cross_as_driver_error(self, driver):
        driver.create_target()
        with pytest.raises(DriverError, match="playwright-js-error"):
            driver.evaluate("throw()")

    def test_operations_are_serialized_in_order(self, driver):
        driver.create_target()
        for i in range(5):
            driver.evaluate(f"expr-{i}")
        page = driver._pages[driver._current]
        evals = [c for c in page.calls if c[0] == "evaluate"]
        assert len(evals) == 5  # queued one at a time, none lost or reordered onto another thread


class TestLifecycle:
    def test_not_started_raises(self, fake_camoufox_module):
        d = CamoufoxDriver()
        with pytest.raises(DriverError, match="not started"):
            d.evaluate("1")
        assert not d.is_alive()

    def test_stop_exits_the_browser_on_the_driver_thread(self, fake_camoufox_module):
        d = CamoufoxDriver(headless=True, os_pin="windows", timeout=5.0)
        d.start()
        ident = _driver_thread_ident(d)
        d.stop()
        instance = fake_camoufox_module.instances[0]
        assert instance.exited_on == ident, "Camoufox.__exit__ must run on the driver thread (greenlet affinity)"
        assert not d.is_alive()
        d.stop()  # idempotent

    def test_operations_after_stop_raise(self, driver):
        driver.stop()
        with pytest.raises(DriverError, match="stopped"):
            driver.evaluate("1")

    def test_boot_failure_surfaces_on_the_caller_thread(self, fake_camoufox_module):
        d = CamoufoxDriver(headless="explode", os_pin="windows", timeout=5.0)
        with pytest.raises(DriverError, match="browser binary missing"):
            d.start()
        assert not d.is_alive()
        instance = fake_camoufox_module.instances[0]
        assert instance.exited_on is not None, "a half-booted browser must still be exited"

    def test_os_pin_and_headless_reach_the_constructor(self, fake_camoufox_module):
        d = CamoufoxDriver(headless=True, os_pin="windows", timeout=5.0)
        d.start()
        try:
            assert fake_camoufox_module.instances[0].kwargs == {"headless": True, "os": "windows"}
        finally:
            d.stop()

    def test_default_os_pin_follows_the_host(self, fake_camoufox_module):
        import sys as _sys
        expected = {"win32": "windows", "darwin": "macos"}.get(_sys.platform, "linux")
        d = CamoufoxDriver(timeout=5.0)
        d.start()
        try:
            assert fake_camoufox_module.instances[0].kwargs["os"] == expected
        finally:
            d.stop()


class TestTargets:
    def test_create_target_attaches_and_navigates(self, driver):
        target_id = driver.create_target("https://example.com")
        assert target_id.startswith("cf-")
        page = driver._pages[target_id]
        assert page.url == "https://example.com"
        assert driver.evaluate("1") == "evaluated:1"  # already attached

    def test_create_target_navigation_failure_closes_the_target(self, driver):
        with pytest.raises(DriverError, match="could not navigate"):
            driver.create_target("https://unreachable.invalid")
        assert driver.list_targets() == []

    def test_attach_switching_and_unknown_targets(self, driver):
        first = driver.create_target()
        second = driver.create_target()
        assert first != second
        driver.attach(first)
        assert driver._current == first
        with pytest.raises(DriverError, match="unknown or closed target"):
            driver.attach("cf-999")
        with pytest.raises(DriverError, match="unknown target"):
            driver.close_target("cf-999")

    def test_close_target_detaches_when_current(self, driver):
        target_id = driver.create_target()
        driver.close_target(target_id)
        assert target_id not in driver._pages
        with pytest.raises(DriverError, match="no target"):
            driver.evaluate("1")

    def test_page_operations_require_an_attached_target(self, driver):
        with pytest.raises(DriverError, match="no target"):
            driver.evaluate("1")
        with pytest.raises(DriverError, match="no target"):
            driver.navigate("https://example.com")
        with pytest.raises(DriverError, match="no target"):
            driver.screenshot()

    def test_list_targets_syncs_foreign_and_closed_pages(self, driver):
        target_id = driver.create_target("https://example.com/a")
        # A page the site itself opened (popup): never minted through create_target.
        driver._context.new_page()  # test-side factory call only seeds the fake browser's state
        targets = driver.list_targets()
        urls = sorted(t.url for t in targets)
        assert "https://example.com/a" in urls
        assert any(t.target_id != target_id for t in targets), "the popup never got a driver id"
        # Closing one drops it from the listing.
        driver.close_target(target_id)
        assert all(t.target_id != target_id for t in driver.list_targets())


class TestInputMappings:
    """The extended driver surface (press_key/scroll/set_input_files/wait_network_idle) mapped onto
    playwright — asserted on the fake's record, thread-confined like every other operation."""

    def _page(self, driver):
        target_id = driver.create_target()
        return driver._pages[target_id]

    def test_press_key_chord_is_modifier_down_press_up(self, driver):
        page = self._page(driver)
        driver.press_key("a", modifiers=2)
        seq = [(c[0], c[2]) for c in page.calls if c[0].startswith("key_")]
        assert seq == [("key_down", ("Control",)), ("key_press", ("a",)), ("key_up", ("Control",))]

    def test_press_key_space_maps_to_playwright_space(self, driver):
        page = self._page(driver)
        driver.press_key(" ")
        assert any(c[0] == "key_press" and c[2] == ("Space",) for c in page.calls)

    def test_press_key_modifier_release_survives_a_press_failure(self, driver):
        page = self._page(driver)
        original = page.keyboard.press
        page.keyboard.press = lambda key: (_ for _ in ()).throw(RuntimeError("key boom"))
        try:
            with pytest.raises(DriverError):
                driver.press_key("x", modifiers=8)
        finally:
            page.keyboard.press = original
        ups = [c for c in page.calls if c[0] == "key_up"]
        assert ups and ups[-1][2] == ("Shift",), "a held modifier must never stay wedged down"

    def test_scroll_moves_mouse_then_wheels(self, driver):
        page = self._page(driver)
        driver.scroll(5, 6, 10, -300)
        kinds = [c[0] for c in page.calls if c[0] in ("mouse_move", "wheel")]
        assert kinds == ["mouse_move", "wheel"]
        wheel = [c for c in page.calls if c[0] == "wheel"][-1]
        assert wheel[2] == (10, -300)

    def test_click_passes_button_and_count(self, driver):
        page = self._page(driver)
        driver.click(1, 2, button="right", click_count=2)
        click = [c for c in page.calls if c[0] == "click"][-1]
        assert click[2] == (1, 2, "right", 2)

    def test_set_input_files_passthrough(self, driver):
        page = self._page(driver)
        driver.set_input_files("#f", ["/tmp/a.png"])
        call = [c for c in page.calls if c[0] == "set_input_files"][-1]
        assert call[2] == ("#f", ["/tmp/a.png"])

    def test_wait_network_idle_true_and_false(self, driver):
        self._page(driver)
        assert driver.wait_network_idle(2.0) is True
        driver._context.idle_times_out = True
        assert driver.wait_network_idle(2.0) is False  # a timeout is the harness's False, not an error


class TestDialogCapture:
    """The parked-dialog surface — the camoufox answer to what the CDP supervisor owns on Chromium.
    The fake fires dialogs synchronously inside evaluate, exactly like the real browser: a parking
    handler blocks the evaluate (and with it the driver thread) until the answer arrives."""

    def _policy_driver(self, fake_camoufox_module, policy, timeout_s=300.0):
        d = CamoufoxDriver(headless=True, os_pin="windows", timeout=5.0,
                           dialog_policy=policy, dialog_timeout_s=timeout_s)
        d.start()
        return d

    def _trigger_async(self, driver):
        """Run the dialog-triggering evaluate off the test thread (it blocks while parked)."""
        outcome = {}

        def run():
            try:
                outcome["value"] = driver.evaluate("trigger_dialog()")
            except Exception as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, outcome

    def _script(self, driver, dialog):
        target_id = driver.create_target()
        page = driver._pages[target_id]
        page.scripted_dialog = dialog
        return page

    def test_listener_registered_on_every_target(self, driver):
        target_id = driver.create_target()
        page = driver._pages[target_id]
        assert len(page.dialog_handlers) == 1

    def test_must_respond_parks_and_agent_answer_unblocks(self, driver):
        from tests.waiting import wait_until
        dialog = FakeDialog(type="prompt", message="name?", default_value="def")
        self._script(driver, dialog)
        thread, outcome = self._trigger_async(driver)

        # The dialog is parked and visible even though the driver thread is blocked inside evaluate —
        # pending_dialogs bypasses the command queue by design, or this query could never answer.
        parked = wait_until(lambda: driver.pending_dialogs() or None, timeout=5, what="parked dialog")
        assert parked[0].type == "prompt" and parked[0].message == "name?"
        assert parked[0].default_prompt == "def"
        assert "value" not in outcome, "the evaluate must stay blocked behind its dialog"

        driver.respond_to_dialog(parked[0].dialog_id, accept=True, prompt_text="typed-in")
        wait_until(lambda: outcome.get("value"), timeout=5, what="unblocked evaluate")
        assert dialog.answered == ("accept", "typed-in")
        assert driver.pending_dialogs() == []  # the handler retired the entry after answering
        thread.join(timeout=5)

    def test_respond_dismiss(self, driver):
        from tests.waiting import wait_until
        dialog = FakeDialog(type="confirm", message="proceed?")
        self._script(driver, dialog)
        thread, outcome = self._trigger_async(driver)
        parked = wait_until(lambda: driver.pending_dialogs() or None, timeout=5)
        driver.respond_to_dialog(parked[0].dialog_id, accept=False)
        wait_until(lambda: outcome.get("value"), timeout=5)
        assert dialog.answered == ("dismiss", None)
        thread.join(timeout=5)

    def test_auto_dismiss_never_parks(self, fake_camoufox_module):
        driver = self._policy_driver(fake_camoufox_module, "auto_dismiss")
        try:
            dialog = FakeDialog(type="alert", message="hi")
            self._script(driver, dialog)
            value = driver.evaluate("trigger_dialog()")  # returns inline — no parking at all
            assert value.startswith("after-dialog:")
            assert dialog.answered == ("dismiss", None)
            assert driver.pending_dialogs() == []
        finally:
            driver.stop()

    def test_auto_accept_prompt_supplies_the_default_value(self, fake_camoufox_module):
        driver = self._policy_driver(fake_camoufox_module, "auto_accept")
        try:
            dialog = FakeDialog(type="prompt", message="name?", default_value="the-default")
            self._script(driver, dialog)
            driver.evaluate("trigger_dialog()")
            assert dialog.answered == ("accept", "the-default")
        finally:
            driver.stop()

    def test_watchdog_dismisses_after_the_timeout(self, fake_camoufox_module):
        from tests.waiting import wait_until
        driver = self._policy_driver(fake_camoufox_module, "must_respond", timeout_s=0.5)
        try:
            dialog = FakeDialog(type="confirm", message="proceed?")
            self._script(driver, dialog)
            thread, outcome = self._trigger_async(driver)
            wait_until(lambda: driver.pending_dialogs() or None, timeout=5)
            # Nobody answers: the watchdog must — the page cannot stay frozen forever.
            wait_until(lambda: outcome.get("value"), timeout=5, what="watchdog release")
            assert dialog.answered == ("dismiss", None)
            thread.join(timeout=5)
        finally:
            driver.stop()

    def test_respond_unknown_id_errors_naming_the_known(self, driver):
        from tests.waiting import wait_until
        dialog = FakeDialog(type="alert")
        self._script(driver, dialog)
        thread, outcome = self._trigger_async(driver)
        parked = wait_until(lambda: driver.pending_dialogs() or None, timeout=5)
        with pytest.raises(DriverError, match="not pending"):
            driver.respond_to_dialog("cf-d-999", accept=True)
        try:
            driver.respond_to_dialog("cf-d-999", accept=True)
        except DriverError as exc:
            assert parked[0].dialog_id in str(exc)  # the error names the candidates, like the supervisor
        driver.respond_to_dialog(parked[0].dialog_id, accept=True)  # cleanup: release the handler
        wait_until(lambda: outcome.get("value"), timeout=5)
        thread.join(timeout=5)

    def test_first_resolver_wins(self, driver):
        from tests.waiting import wait_until
        dialog = FakeDialog(type="confirm")
        self._script(driver, dialog)
        thread, outcome = self._trigger_async(driver)
        parked = wait_until(lambda: driver.pending_dialogs() or None, timeout=5)
        driver.respond_to_dialog(parked[0].dialog_id, accept=True)
        wait_until(lambda: outcome.get("value"), timeout=5)
        assert dialog.answered == ("accept", None)
        with pytest.raises(DriverError):
            driver.respond_to_dialog(parked[0].dialog_id, accept=False)  # too late — already resolved
        thread.join(timeout=5)

    def test_stop_releases_a_parked_dialog(self, driver):
        """A parked handler blocks the driver thread; without the release, teardown would hang
        behind it. stop() must unwind the park first."""
        from tests.waiting import wait_until
        dialog = FakeDialog(type="alert")
        self._script(driver, dialog)
        thread, outcome = self._trigger_async(driver)
        wait_until(lambda: driver.pending_dialogs() or None, timeout=5)
        driver.stop()
        wait_until(lambda: outcome.get("value") or outcome.get("error"), timeout=8, what="stop release")
        assert dialog.answered == ("dismiss", None)  # stop resolves with dismiss
        thread.join(timeout=5)

    def test_beforeunload_passes_through(self, driver):
        from tests.waiting import wait_until
        dialog = FakeDialog(type="beforeunload", message="leave?")
        self._script(driver, dialog)
        thread, outcome = self._trigger_async(driver)
        parked = wait_until(lambda: driver.pending_dialogs() or None, timeout=5)
        assert parked[0].type == "beforeunload"
        driver.respond_to_dialog(parked[0].dialog_id, accept=True)  # accept = allow the navigation
        wait_until(lambda: outcome.get("value"), timeout=5)
        thread.join(timeout=5)


class TestFrameTree:
    def test_single_main_frame(self, driver):
        target_id = driver.create_target()
        page = driver._pages[target_id]
        main = FakeFrame("https://example.com", name="")
        page.frames = [main]
        tree = driver.frame_tree()
        assert len(tree) == 1
        assert tree[0]["is_main"] is True and tree[0]["depth"] == 0
        assert tree[0]["parent_frame_id"] is None
        assert tree[0]["url"] == "https://example.com"

    def test_nested_frames_carry_parent_links_and_depth(self, driver):
        target_id = driver.create_target()
        page = driver._pages[target_id]
        main = FakeFrame("https://example.com")
        child = FakeFrame("https://frame.example", name="ad", parent_frame=main)
        grandchild = FakeFrame("https://deep.example", parent_frame=child)
        page.frames = [main, child, grandchild]
        tree = driver.frame_tree()
        by_url = {f["url"]: f for f in tree}
        assert by_url["https://frame.example"]["parent_frame_id"] == by_url["https://example.com"]["frame_id"]
        assert by_url["https://deep.example"]["depth"] == 2
        assert by_url["https://frame.example"]["name"] == "ad"
        assert by_url["https://example.com"]["is_main"] is True
        assert by_url["https://frame.example"]["is_main"] is False

    def test_frame_ids_are_stable_while_the_frame_lives(self, driver):
        target_id = driver.create_target()
        page = driver._pages[target_id]
        main = FakeFrame("https://example.com")
        child = FakeFrame("https://frame.example", parent_frame=main)
        page.frames = [main, child]
        first = {f["url"]: f["frame_id"] for f in driver.frame_tree()}
        second = {f["url"]: f["frame_id"] for f in driver.frame_tree()}
        assert first == second

    def test_detached_frames_drop_out_and_their_ids_are_forgotten(self, driver):
        target_id = driver.create_target()
        page = driver._pages[target_id]
        main = FakeFrame("https://example.com")
        child = FakeFrame("https://frame.example", parent_frame=main)
        page.frames = [main, child]
        first_child_id = {f["url"]: f["frame_id"] for f in driver.frame_tree()}["https://frame.example"]
        page.frames = [main]  # the iframe navigated away / was removed
        assert [f["url"] for f in driver.frame_tree()] == ["https://example.com"]
        page.frames = [main, child]  # even the same object coming back mints fresh — the old id died
        second_child_id = {f["url"]: f["frame_id"] for f in driver.frame_tree()}["https://frame.example"]
        assert second_child_id != first_child_id

    def test_frame_tree_requires_an_attached_target(self, driver):
        with pytest.raises(DriverError):
            driver.frame_tree()


class TestTimeout:
    def test_a_wedged_operation_times_out_as_driver_error(self, driver, fake_camoufox_module):
        target_id = driver.create_target()
        page = driver._pages[target_id]
        gate = threading.Event()
        page.gate = gate
        try:
            with pytest.raises(DriverError, match="timed out"):
                driver.evaluate("1", timeout=0.5)
            # The driver thread is still busy in the wedged call, but once released it must
            # answer again: a timeout forfeits the result, not the driver.
        finally:
            gate.set()
        assert driver.evaluate("2", timeout=5.0) == "evaluated:2"


def test_driver_is_abc_conformant(driver):
    assert isinstance(driver, BrowserDriver)


def test_dialog_and_frame_surface_is_implemented(driver):
    """Slice 3: the camoufox backend implements the dialog/frame surface the ABC documents —
    the detailed behavior contracts live in TestDialogCapture / TestFrameTree."""
    assert driver.pending_dialogs() == []  # implemented: an empty park, not a NotImplementedError
    target_id = driver.create_target()
    driver._pages[target_id].frames = []
    assert driver.frame_tree() == []


def test_cdp_driver_keeps_the_surface_unimplemented():
    """The CDP backend deliberately does NOT implement dialogs/frames: on CDP browsers the surface
    is owned by browser.supervisor.CDPSupervisor (see the ABC's comment block) — a half-capture in
    the driver would double-consume events the supervisor already handles correctly."""
    from browser.driver_cdp import CDPDriver
    driver = CDPDriver("ws://127.0.0.1:1/unused")  # never started: the surface raises before any I/O
    with pytest.raises(NotImplementedError):
        driver.pending_dialogs()
    with pytest.raises(NotImplementedError):
        driver.respond_to_dialog("d-1", accept=True)
    with pytest.raises(NotImplementedError):
        driver.frame_tree()
