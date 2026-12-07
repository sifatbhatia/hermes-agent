"""Tests for ``browser.driver_exec`` — the in-process browser-harness transport over a driver.

The fake driver is an in-memory BrowserDriver: a page model (url/title/readyState/DOM-ish answers)
plus a scriptable evaluate handler, recording every driver-level call. What the tests pin is the
HELPER semantics the model depends on — the same contracts browser-harness documents — not the
wire: tab reuse, attach state across calls, input mapping, print capture, fresh namespaces, and
the honest errors for everything CDP-shaped.
"""

from __future__ import annotations

import json
import re
import threading

import pytest

from browser.driver import BrowserDriver, DriverError, TargetInfo
from browser.driver_exec import run_exec


class FakePage:
    def __init__(self, url="about:blank", title=""):
        self.url = url
        self.title = title
        self.ready_state = "complete"


class FakeDriver(BrowserDriver):
    """In-memory driver: scriptable evaluation, recorded operations, a live page set."""

    def __init__(self):
        self.pages: dict[str, FakePage] = {}
        self.current: str | None = None
        self._seq = 0
        self.calls: list[tuple] = []  # (method, args...) driver-level operations in arrival order
        self.eval_handlers: list[tuple[str, object]] = []  # (substring, value or exception-or-"raise:return")
        self.screenshot_bytes = b"png-bytes"
        self.network_idle = True
        self.started = True

    # ── driver interface ──
    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def is_alive(self):
        return self.started

    def list_targets(self):
        return [TargetInfo(target_id=tid, type="page", url=p.url, title=p.title)
                for tid, p in self.pages.items()]

    def create_target(self, url="about:blank"):
        self._seq += 1
        tid = f"t{self._seq}"
        self.pages[tid] = FakePage(url=url if url != "about:blank" else "about:blank")
        self.current = tid
        self.calls.append(("create_target", url, tid))
        return tid

    def close_target(self, target_id):
        if target_id not in self.pages:
            raise DriverError(f"unknown target {target_id!r}")
        self.calls.append(("close_target", target_id))
        del self.pages[target_id]
        if self.current == target_id:
            self.current = None

    def attach(self, target_id):
        if target_id not in self.pages:
            raise DriverError(f"unknown or closed target {target_id!r}")
        self.calls.append(("attach", target_id))
        self.current = target_id

    def activate_target(self, target_id):
        self.calls.append(("activate_target", target_id))

    def _page(self):
        if self.current is None or self.current not in self.pages:
            raise DriverError("no target is attached; create_target or attach first")
        return self.pages[self.current]

    def navigate(self, url, *, timeout=None):
        self._page().url = url
        self.calls.append(("navigate", url))

    def evaluate(self, expression, *, timeout=None):
        page = self._page()
        self.calls.append(("evaluate", expression))
        for substr, answer in list(self.eval_handlers):
            if substr in expression:
                if isinstance(answer, Exception):
                    raise answer
                if callable(answer):
                    return answer(expression)
                return answer
        if "location.href" in expression:  # the page_info JSON.stringify read
            return json.dumps({"url": page.url, "title": page.title, "w": 1280, "h": 720,
                               "sx": 0, "sy": 0, "pw": 1280, "ph": 2000})
        if "document.readyState" in expression:
            return page.ready_state
        if "document.title" in expression:
            return None  # the horse marker write/erase: fire-and-forget
        if "navigator.userAgent" in expression:
            return "Mozilla/5.0 (Windows NT 10.0)"
        return None

    def insert_text(self, text, *, timeout=None):
        self.calls.append(("insert_text", text))

    def click(self, x, y, *, button="left", click_count=1, timeout=None):
        self.calls.append(("click", x, y, button, click_count))

    def press_key(self, key, *, modifiers=0, timeout=None):
        self.calls.append(("press_key", key, modifiers))

    def scroll(self, x, y, dx, dy, *, timeout=None):
        self.calls.append(("scroll", x, y, dx, dy))

    def set_input_files(self, selector, files, *, timeout=None):
        self.calls.append(("set_input_files", selector, list(files)))

    def screenshot(self, *, fmt="png", full_page=False, timeout=None):
        self.calls.append(("screenshot", fmt, full_page))
        return self.screenshot_bytes

    def get_cookies(self, *, timeout=None):
        return []

    def wait_network_idle(self, timeout=10.0):
        self.calls.append(("wait_network_idle", timeout))
        return self.network_idle

    def pending_dialogs(self):
        return list(getattr(self, "parked", []))

    def respond_to_dialog(self, dialog_id, *, accept, prompt_text=None):
        self.calls.append(("respond_to_dialog", dialog_id, accept, prompt_text))
        self.parked = [d for d in getattr(self, "parked", []) if d.dialog_id != dialog_id]


@pytest.fixture
def driver():
    return FakeDriver()


def run(driver, code, **kw):
    kw.setdefault("timeout_s", 20)
    return run_exec(driver, code, **kw)


class TestNamespaceContract:
    def test_print_capture_and_preimports(self, driver, tmp_path):
        outcome = run(driver, 'print("hello", 1+1)\nprint(json.dumps({"a": math.floor(1.9)}))',
                      workspace=str(tmp_path))
        assert outcome.returncode == 0
        assert outcome.stdout == "hello 2\n{\"a\": 1}\n"

    def test_print_to_stderr_lands_in_stderr(self, driver):
        outcome = run(driver, 'import sys\nprint("oops", file=sys.stderr)\nprint("out")')
        assert outcome.stdout == "out\n"
        assert outcome.stderr == "oops\n"

    def test_namespace_is_fresh_across_calls(self, driver):
        assert run(driver, "x = 41").returncode == 0
        outcome = run(driver, "print(x)")
        assert outcome.returncode == 1
        assert "NameError" in outcome.stderr

    def test_exception_is_traceback_on_stderr_exit_1(self, driver):
        outcome = run(driver, "raise ValueError('boom')")
        assert outcome.returncode == 1
        assert "ValueError: boom" in outcome.stderr
        assert "Traceback" in outcome.stderr

    def test_system_exit_zero_is_success_nonzero_fails(self, driver):
        assert run(driver, "import sys; sys.exit(0)").returncode == 0
        outcome = run(driver, "import sys; sys.exit(3)")
        assert outcome.returncode == 1

    def test_workspace_env_visible_during_exec_and_restored(self, driver, tmp_path, monkeypatch):
        import os
        monkeypatch.delenv("BH_AGENT_WORKSPACE", raising=False)
        outcome = run(driver, 'import os\nprint(os.environ.get("BH_AGENT_WORKSPACE"))',
                      workspace=str(tmp_path))
        assert str(tmp_path) in outcome.stdout
        assert "BH_AGENT_WORKSPACE" not in os.environ

    def test_agent_helpers_injected(self, driver, tmp_path):
        (tmp_path / "agent_helpers.py").write_text("def answer():\n    return 42\n")
        outcome = run(driver, "print(answer())", workspace=str(tmp_path))
        assert outcome.returncode == 0 and outcome.stdout == "42\n"

    def test_a_timeout_reports_timed_out_with_partial_output(self, driver):
        outcome = run(driver, 'print("before")\nwait(30)', timeout_s=0.5)
        assert outcome.timed_out is True
        assert "before" in outcome.stdout


class TestJavaScript:
    def test_js_returns_evaluated_value(self, driver):
        driver.eval_handlers.append(("1+1", 2))
        outcome = run(driver, 'print(js("1+1"))')
        assert outcome.stdout == "2\n"

    def test_illegal_return_retries_wrapped(self, driver):
        def illegal_unless_wrapped(expression):
            if expression.startswith("(function()"):
                return 1  # the retry, wrapped, evaluates fine
            raise DriverError("Uncaught SyntaxError: Illegal return statement")

        driver.eval_handlers.append(("const x = 1; return x", illegal_unless_wrapped))
        outcome = run(driver, 'print(js("const x = 1; return x"))')
        assert outcome.returncode == 0
        assert outcome.stdout == "1\n"
        exprs = [c[1] for c in driver.calls if c[0] == "evaluate"]
        assert any("(function(){const x = 1; return x})()" in e for e in exprs)

    def test_js_error_is_runtime_error_with_expression(self, driver):
        driver.eval_handlers.append(("broken(", DriverError("Uncaught ReferenceError: zzz is not defined")))
        outcome = run(driver, 'js("broken(")')
        assert outcome.returncode == 1
        assert "JavaScript evaluation failed" in outcome.stderr
        assert "zzz is not defined" in outcome.stderr

    def test_page_info_shape(self, driver):
        driver.create_target("https://example.com")
        outcome = run(driver, "print(page_info())")
        info = json.loads(outcome.stdout.strip().replace("'", '"'))
        assert info["url"] == "https://example.com"
        assert info["w"] == 1280 and info["ph"] == 2000

    def test_page_info_returns_the_dialog_branch_while_one_is_parked(self, driver):
        """Harness parity: a parked dialog freezes the page's JS thread, so page_info must answer
        {"dialog": ...} — never attempt the evaluate that would hang."""
        from browser.driver import DialogInfo
        driver.create_target("https://example.com")
        driver.parked = [DialogInfo(dialog_id="cf-d-1", type="confirm", message="proceed?",
                                    default_prompt="")]
        outcome = run(driver, "print(page_info())")
        assert outcome.returncode == 0
        info = json.loads(outcome.stdout.strip().replace("'", '"'))
        assert info == {"dialog": {"id": "cf-d-1", "type": "confirm", "message": "proceed?",
                                   "defaultPrompt": ""}}
        # The frozen-page evaluate must not even be attempted while the dialog is up.
        exprs = [c[1] for c in driver.calls if c[0] == "evaluate"]
        assert not any("location.href" in e for e in exprs)

    def test_page_info_tolerates_a_driver_without_dialog_support(self, driver):
        """The ABC's dialog surface is optional: a backend still raising NotImplementedError
        (the CDP driver) must not break page_info — it just never takes the dialog branch."""
        def no_support():
            raise NotImplementedError("not ported behind the driver interface")

        driver.pending_dialogs = no_support  # instance shadow: the CDP driver's shape
        driver.create_target("https://example.com")
        outcome = run(driver, "print(page_info()['url'])")
        assert outcome.returncode == 0
        assert "https://example.com" in outcome.stdout

    def test_exec_starts_during_a_parked_dialog_without_touching_the_queue(self, driver):
        """The discovery path: while a dialog is parked every marshalled driver call queues behind
        the dialog-blocked operation, so the exec-startup attach verification must short-circuit —
        or even page_info could never reach its dialog branch. Proven live on the real browser."""
        import threading
        from browser.driver import DialogInfo
        driver.create_target("https://example.com")
        driver.parked = [DialogInfo(dialog_id="cf-d-1", type="alert", message="hi")]
        hang = threading.Event()  # never set: any marshalled driver call would block forever
        original_list = driver.list_targets

        def wedged_list_targets():
            hang.wait(timeout=30)
            return original_list()

        driver.list_targets = wedged_list_targets
        outcome = run(driver, "print(page_info()['dialog']['type'])", timeout_s=5)
        assert outcome.returncode == 0
        assert outcome.stdout.strip() == "alert"  # reached user code because nothing marshalled


class TestTabs:
    def test_first_exec_attaches_or_creates(self, driver):
        run(driver, "print(current_tab())")
        assert driver.current is not None  # a tab exists and is attached after any exec

    def test_tab_state_persists_across_calls(self, driver):
        run(driver, 'new_tab("https://example.com")')
        created = driver.current
        outcome = run(driver, "print(current_tab()['targetId'])")
        assert outcome.stdout.strip() == created

    def test_new_tab_reuses_blank_current_tab(self, driver):
        driver.create_target("about:blank")
        tid = driver.current
        before = len([c for c in driver.calls if c[0] == "create_target"])
        run(driver, 'new_tab("https://example.com")')
        creates = [c for c in driver.calls if c[0] == "create_target"]
        assert len(creates) == before, "a blank current tab must be reused, not leaked"
        assert driver.pages[tid].url == "https://example.com"

    def test_new_tab_creates_when_current_is_navigated(self, driver):
        driver.create_target("about:blank")
        driver.pages[driver.current].url = "https://occupied.example"
        before = len(driver.pages)
        run(driver, 'new_tab("https://example.com")')
        assert len(driver.pages) == before + 1

    def test_switch_tab_attaches_and_moves_current(self, driver):
        run(driver, 't1 = new_tab("https://a.example")\nt2 = new_tab("https://b.example")')
        tabs = driver.list_targets()
        first = tabs[0].target_id
        outcome = run(driver, f'switch_tab("{first}")\nprint(current_tab()["url"])')
        assert "https://a.example" in outcome.stdout
        assert ("attach", first) in driver.calls

    def test_switch_to_unknown_tab_errors_honestly(self, driver):
        outcome = run(driver, 'switch_tab("nope")')
        assert outcome.returncode == 1
        assert "no such tab" in outcome.stderr

    def test_close_current_tab_clears_state_and_next_exec_recovers(self, driver):
        run(driver, 'new_tab("https://a.example")')
        victim = driver.current
        outcome = run(driver, "close_tab()")
        assert outcome.returncode == 0, outcome.stderr
        assert victim not in driver.pages
        # The next exec re-attaches (or creates) instead of dying on the stale id.
        outcome2 = run(driver, "print(current_tab()['targetId'])")
        assert outcome2.returncode == 0

    def test_list_tabs_shape(self, driver):
        run(driver, 'new_tab("https://a.example")')
        outcome = run(driver, "print([(t['targetId'], t['url']) for t in list_tabs()])")
        assert "https://a.example" in outcome.stdout


class TestInput:
    def test_click_at_xy_maps_coords_button_clicks(self, driver):
        run(driver, "click_at_xy(10, 20, button='middle', clicks=2)")
        assert ("click", 10, 20, "middle", 2) in driver.calls

    def test_type_text(self, driver):
        run(driver, 'type_text("hello")')
        assert ("insert_text", "hello") in driver.calls

    def test_press_key_passthrough(self, driver):
        run(driver, 'press_key("Enter")\npress_key("a", modifiers=2)')
        assert ("press_key", "Enter", 0) in driver.calls
        assert ("press_key", "a", 2) in driver.calls

    def test_scroll_maps_dx_dy(self, driver):
        run(driver, "scroll(5, 6, dy=-300, dx=10)")
        assert ("scroll", 5, 6, 10, -300) in driver.calls

    def test_fill_input_sequence(self, driver):
        driver.eval_handlers.append(("querySelector", True))  # focus probe finds the element
        run(driver, 'fill_input("#login", "hi")')
        keys = [c for c in driver.calls if c[0] == "press_key"]
        # select-all chord (Ctrl on this fake's Windows UA), Backspace clear, then per-character typing
        assert keys[0] == ("press_key", "a", 2)
        assert keys[1] == ("press_key", "Backspace", 0)
        assert [c[1] for c in keys[2:]] == ["h", "i"]
        exprs = [c[1] for c in driver.calls if c[0] == "evaluate"]
        assert any("dispatchEvent(new Event('input'" in e for e in exprs)

    def test_fill_input_missing_element_raises(self, driver):
        driver.eval_handlers.append(("querySelector", False))
        outcome = run(driver, 'fill_input("#nope", "hi")')
        assert outcome.returncode == 1
        assert "element not found" in outcome.stderr

    def test_upload_file(self, driver):
        run(driver, 'upload_file("#f", "/tmp/a.png")')
        assert ("set_input_files", "#f", ["/tmp/a.png"]) in driver.calls


class TestVisualAndWaits:
    def test_capture_screenshot_writes_bytes(self, driver, tmp_path):
        target = tmp_path / "shot.png"
        outcome = run(driver, f'print(capture_screenshot(r"{target}"))')
        assert outcome.returncode == 0
        assert target.read_bytes() == b"png-bytes"
        assert str(target) in outcome.stdout  # the printed path is what browser_exec scans for

    def test_wait_for_load_true_when_complete(self, driver):
        outcome = run(driver, "print(wait_for_load(timeout=1))")
        assert outcome.stdout == "True\n"

    def test_wait_for_element_found(self, driver):
        driver.eval_handlers.append(("querySelector", True))
        outcome = run(driver, 'print(wait_for_element("#x", timeout=1))')
        assert outcome.stdout == "True\n"

    def test_wait_for_network_idle_passthrough(self, driver):
        outcome = run(driver, "print(wait_for_network_idle(timeout=2))")
        assert outcome.stdout == "True\n"
        assert ("wait_network_idle", 2) in driver.calls


class TestHonestErrors:
    """What cannot map raises a RuntimeError naming the limitation — never a silent lie."""

    @pytest.mark.parametrize("call, needle", [
        ('cdp("Page.navigate", url="https://x")', "speaks no CDP"),
        ('drain_events()', "no CDP event stream"),
        ('iframe_target("x")', "iframe"),
        ('js("1", target_id="t1")', "iframe"),
        ('start_recording()', "recording"),
    ])
    def test_unmappable_surface_errors_honestly(self, driver, call, needle):
        outcome = run(driver, call)
        assert outcome.returncode == 1
        assert needle.lower() in outcome.stderr.lower()
        assert "RuntimeError" in outcome.stderr


class TestExecThreading:
    def test_exec_runs_off_the_calling_thread(self, driver):
        main_ident = threading.get_ident()
        outcome = run(driver, f"import threading\nprint(threading.get_ident() == {main_ident})")
        assert outcome.stdout.strip() == "False"
