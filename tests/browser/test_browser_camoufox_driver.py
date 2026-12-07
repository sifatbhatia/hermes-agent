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

    def _record(self, method, *args):
        self.calls.append((method, threading.get_ident(), args))
        if self.gate is not None:
            self.gate.wait(timeout=30)  # a real page call blocking on the browser

    def evaluate(self, expression):
        self._record("evaluate")
        if expression == "throw()":
            raise RuntimeError("playwright-js-error")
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


def test_dialog_and_frame_surface_is_explicitly_unimplemented(driver):
    with pytest.raises(NotImplementedError):
        driver.pending_dialogs()
    with pytest.raises(NotImplementedError):
        driver.respond_to_dialog("d-1", accept=True)
    with pytest.raises(NotImplementedError):
        driver.frame_tree()
