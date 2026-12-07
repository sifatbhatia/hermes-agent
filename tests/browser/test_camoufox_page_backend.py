"""Tests for ``browser.camoufox_page_backend`` and its vault integration seams.

The backend is the vault's eval/typing channel into a camoufox driver. What the tests pin:
the ABC contract (cheap side-effect-free probes, evaluate marshalling, promise-free values),
the one-adapter-per-driver identity the fill pin depends on, the typing pin's tab-move refusal,
the fallback ordering in ``_page_backend``/``_typing_channel`` (supervisor and plugin/preview
backends always win), and the secret-hygiene shape of every error the backend produces.
"""

from __future__ import annotations

import pytest

from browser.camoufox_page_backend import (
    CamoufoxPageBackend,
    backend_for_driver,
    camoufox_page_backend_for_task,
)


class FakeDriver:
    """A camoufox driver reduced to what the backend touches."""

    def __init__(self, current="cf-1", alive=True):
        self._current = current
        self.alive = alive
        self.evaluated = []
        self.typed = []
        self.eval_answer = None
        self.eval_error = None

    def is_alive(self):
        return self.alive

    def current_target_id(self):
        return self._current

    def evaluate(self, expression):
        self.evaluated.append(expression)
        if self.eval_error is not None:
            raise self.eval_error
        return self.eval_answer

    def insert_text(self, text, timeout=None):
        self.typed.append(text)


@pytest.fixture
def task_driver(monkeypatch):
    """Register a FakeDriver as a task's camoufox driver; returns (holder, driver)."""
    driver = FakeDriver()
    monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: driver)
    return driver


class TestContract:
    def test_has_page_true_when_alive_with_target(self, task_driver):
        backend = camoufox_page_backend_for_task("t")
        assert backend is not None
        assert backend.has_page("t") is True

    def test_has_page_false_without_target_or_driver(self, task_driver, monkeypatch):
        assert camoufox_page_backend_for_task("t").has_page("t") is True
        task_driver._current = None
        assert camoufox_page_backend_for_task("t") is None  # no probe hit, no backend offered
        monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: None)
        assert camoufox_page_backend_for_task("t") is None

    def test_has_page_false_for_dead_driver(self, task_driver):
        task_driver.alive = False
        assert camoufox_page_backend_for_task("t") is None

    def test_evaluate_marshals_and_returns_the_value(self, task_driver):
        task_driver.eval_answer = {"origin": "https://x.example"}
        backend = camoufox_page_backend_for_task("t")
        assert backend.evaluate("t", "1+1", secret=False) == {"origin": "https://x.example"}
        assert task_driver.evaluated == ["1+1"]

    def test_evaluate_raises_for_gone_driver(self, task_driver, monkeypatch):
        backend = camoufox_page_backend_for_task("t")
        monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: None)
        with pytest.raises(RuntimeError, match="gone"):
            backend.evaluate("t", "1+1", secret=False)

    def test_evaluate_raises_when_no_page_open(self, task_driver):
        backend = camoufox_page_backend_for_task("t")
        task_driver._current = None
        with pytest.raises(RuntimeError, match="no open page"):
            backend.evaluate("t", "1+1", secret=False)

    def test_backend_identity_is_stable_per_driver(self, task_driver):
        """The fill pin compares backend objects — a fresh adapter per call would read as a
        channel move and refuse every fill."""
        assert backend_for_driver(task_driver) is backend_for_driver(task_driver)
        assert camoufox_page_backend_for_task("t") is camoufox_page_backend_for_task("t")

    def test_name(self, task_driver):
        assert backend_for_driver(task_driver).name == "Camoufox"


class TestTypingPin:
    def test_insert_text_types_when_the_target_is_unchanged(self, task_driver):
        backend = backend_for_driver(task_driver)
        result = backend.insert_text("user@example.com", session_id="cf-1", document=None)
        assert result == {"ok": True}
        assert task_driver.typed == ["user@example.com"]

    def test_insert_text_refuses_after_a_tab_move(self, task_driver):
        """The pin refusal: a fill that started on one tab never types into another."""
        backend = backend_for_driver(task_driver)
        task_driver._current = "cf-2"  # the agent switched tabs since the inspection
        result = backend.insert_text("user@example.com", session_id="cf-1", document=None)
        assert result["ok"] is False
        assert result["code"] == "session_changed"
        assert task_driver.typed == []  # nothing typed into the wrong page

    def test_insert_text_error_carries_no_payload(self, task_driver):
        """Secret hygiene: a transport failure reports the operation, never the typed text."""
        class FailingDriver(FakeDriver):
            def insert_text(self, text, timeout=None):
                raise RuntimeError(f"wedged while typing {text}")  # even a leaky driver error…

        driver = FailingDriver()
        backend = CamoufoxPageBackend(driver)
        result = backend.insert_text("s3cret-value", session_id="cf-1", document=None)
        assert result["ok"] is False
        assert "s3cret-value" not in result["error"]  # …never reaches the refusal

    def test_pin_token_is_the_current_target(self, task_driver):
        assert backend_for_driver(task_driver).pin_token() == "cf-1"
        task_driver._current = None
        assert backend_for_driver(task_driver).pin_token() is None


class TestVaultSeams:
    """The fallback ordering: supervisor and plugin/preview channels always win; camoufox engages
    only when nothing else claims the task."""

    def test_page_backend_falls_back_to_camoufox(self, monkeypatch):
        driver = FakeDriver()
        monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: driver)
        monkeypatch.setattr("tools.browser_vault_preview.active_page", lambda: None)
        monkeypatch.setattr("agent.browser_page_registry.backend_for_task", lambda task_id: None)
        from tools.browser_vault_tool import _page_backend
        page = _page_backend("t")
        assert isinstance(page, CamoufoxPageBackend)

    def test_page_backend_prefers_plugin_and_preview(self, monkeypatch):
        monkeypatch.setattr("browser.session_camoufox.driver_for_task",
                            lambda task_id: pytest.fail("must not probe camoufox when a plugin claims the task"))

        class Plugin:
            pass

        plugin = Plugin()
        monkeypatch.setattr("agent.browser_page_registry.backend_for_task", lambda task_id: plugin)
        monkeypatch.setattr("tools.browser_vault_preview.active_page", lambda: plugin)
        from tools.browser_vault_tool import _page_backend
        assert _page_backend("t") is plugin

    def test_page_backend_none_without_any_channel(self, monkeypatch):
        monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: None)
        monkeypatch.setattr("tools.browser_vault_preview.active_page", lambda: None)
        monkeypatch.setattr("agent.browser_page_registry.backend_for_task", lambda task_id: None)
        from tools.browser_vault_tool import _page_backend
        assert _page_backend("t") is None

    def test_typing_channel_offers_camoufox_trusted_typing(self, monkeypatch):
        driver = FakeDriver()
        monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: driver)
        monkeypatch.setattr("tools.browser_vault_preview.active_page", lambda: None)
        monkeypatch.setattr("agent.browser_page_registry.backend_for_task", lambda task_id: None)
        from tools.browser_vault_tool import _typing_channel
        supervisor, insert_text, page_backend = _typing_channel("t")
        assert page_backend is supervisor  # the backend goes in the supervisor slot…
        assert callable(insert_text)       # …with its contract-shaped insert_text beside it
        assert isinstance(page_backend, CamoufoxPageBackend)

    def test_typing_channel_unchanged_for_plain_plugin(self, monkeypatch):
        """Regression guard: a plugin backend without trusted input keeps the JS-only path."""

        class PluginBackend:
            def evaluate(self, task_id, expression, *, secret):
                return None

        plugin = PluginBackend()
        monkeypatch.setattr("agent.browser_page_registry.backend_for_task", lambda task_id: plugin)
        monkeypatch.setattr("tools.browser_vault_preview.active_page", lambda: None)
        from tools.browser_vault_tool import _typing_channel
        supervisor, insert_text, page_backend = _typing_channel("t")
        assert supervisor is None and insert_text is None and page_backend is plugin
