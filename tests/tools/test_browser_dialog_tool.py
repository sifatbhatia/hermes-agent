"""Tests for the ``browser_dialog`` tool routing.

Two backends can own a task's dialogs: the CDP supervisor (Chromium-family — the original path,
byte-for-byte preserved) and, since slice 3, a Camoufox driver's parked-dialog surface. The tool
must prefer the supervisor when both somehow exist, route to the driver when only it does, mirror
the supervisor's disambiguation semantics, and keep its honest no-browser error otherwise.
"""

from __future__ import annotations

import json

import pytest

from browser.driver import DialogInfo, DriverError
from tools import browser_dialog_tool as dialog_tool


class FakeDriver:
    """The driver's dialog surface, minimal: a parked list plus answer recording."""

    def __init__(self, dialogs=()):
        self.parked = list(dialogs)
        self.answers = []  # (dialog_id, accept, prompt_text)

    def is_alive(self):
        return True

    def pending_dialogs(self):
        return list(self.parked)

    def respond_to_dialog(self, dialog_id, *, accept, prompt_text=None):
        if all(d.dialog_id != dialog_id for d in self.parked):
            raise DriverError(f"dialog {dialog_id!r} is not pending (known: {sorted(d.dialog_id for d in self.parked)})")
        self.answers.append((dialog_id, accept, prompt_text))
        self.parked = [d for d in self.parked if d.dialog_id != dialog_id]


def _dialog(n, type="confirm", message="proceed?", default=""):
    return DialogInfo(dialog_id=f"cf-d-{n}", type=type, message=message, default_prompt=default)


@pytest.fixture
def no_supervisor(monkeypatch):
    """No CDP supervisor anywhere — the camoufox-only world."""
    monkeypatch.setattr(dialog_tool.SUPERVISOR_REGISTRY, "get", lambda task_id: None)


@pytest.fixture
def camoufox_route(monkeypatch, no_supervisor):
    """A task with a camoufox driver associated; returns a setter for the driver."""
    holder = {"driver": None}
    monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: holder["driver"])
    return holder


class TestSupervisorPathUnchanged:
    def test_supervisor_wins_when_present(self, monkeypatch):
        """Regression guard: a task with a CDP supervisor never falls through to the driver path."""
        calls = {}

        class FakeSupervisor:
            def respond_to_dialog(self, action, *, prompt_text=None, dialog_id=None):
                calls["args"] = (action, prompt_text, dialog_id)
                return {"ok": True, "dialog": {"id": "d-1"}}

        monkeypatch.setattr(dialog_tool.SUPERVISOR_REGISTRY, "get", lambda task_id: FakeSupervisor())
        monkeypatch.setattr("browser.session_camoufox.driver_for_task",
                            lambda task_id: pytest.fail("a supervised task must not touch the driver registry"))
        result = json.loads(dialog_tool.browser_dialog("accept", task_id="t"))
        assert result["success"] is True
        assert calls["args"] == ("accept", None, None)

    def test_supervisor_failure_shape_unchanged(self, monkeypatch):
        class FakeSupervisor:
            def respond_to_dialog(self, action, *, prompt_text=None, dialog_id=None):
                return {"ok": False, "error": "no dialog is currently open"}

        monkeypatch.setattr(dialog_tool.SUPERVISOR_REGISTRY, "get", lambda task_id: FakeSupervisor())
        result = json.loads(dialog_tool.browser_dialog("accept", task_id="t"))
        assert result == {"success": False, "error": "no dialog is currently open"}


class TestCamoufoxRoute:
    def test_single_dialog_answered_without_id(self, camoufox_route):
        camoufox_route["driver"] = FakeDriver([_dialog(1)])
        result = json.loads(dialog_tool.browser_dialog("accept", task_id="t"))
        assert result["success"] is True
        assert result["dialog"]["id"] == "cf-d-1"
        assert camoufox_route["driver"].answers == [("cf-d-1", True, "")]

    def test_prompt_text_reaches_the_driver(self, camoufox_route):
        camoufox_route["driver"] = FakeDriver([_dialog(1, type="prompt")])
        result = json.loads(dialog_tool.browser_dialog("accept", prompt_text="typed", task_id="t"))
        assert result["success"] is True
        assert camoufox_route["driver"].answers == [("cf-d-1", True, "typed")]

    def test_no_pending_dialog_is_an_honest_error(self, camoufox_route):
        camoufox_route["driver"] = FakeDriver([])
        result = json.loads(dialog_tool.browser_dialog("accept", task_id="t"))
        assert result["success"] is False
        assert "no dialog is currently open" in result["error"]

    def test_multiple_dialogs_require_disambiguation(self, camoufox_route):
        camoufox_route["driver"] = FakeDriver([_dialog(1), _dialog(2)])
        result = json.loads(dialog_tool.browser_dialog("dismiss", task_id="t"))
        assert result["success"] is False
        assert "specify dialog_id" in result["error"]
        assert "cf-d-1" in result["error"] and "cf-d-2" in result["error"]
        assert camoufox_route["driver"].answers == []  # nothing answered by accident

    def test_disambiguated_answer(self, camoufox_route):
        camoufox_route["driver"] = FakeDriver([_dialog(1), _dialog(2)])
        result = json.loads(dialog_tool.browser_dialog("dismiss", dialog_id="cf-d-2", task_id="t"))
        assert result["success"] is True
        assert camoufox_route["driver"].answers == [("cf-d-2", False, "")]

    def test_unknown_dialog_id_lists_the_known(self, camoufox_route):
        camoufox_route["driver"] = FakeDriver([_dialog(1)])
        result = json.loads(dialog_tool.browser_dialog("accept", dialog_id="cf-d-99", task_id="t"))
        assert result["success"] is False
        assert "not found" in result["error"] and "cf-d-1" in result["error"]

    def test_invalid_action_rejected(self, camoufox_route):
        camoufox_route["driver"] = FakeDriver([_dialog(1)])
        result = json.loads(dialog_tool.browser_dialog("maybe", task_id="t"))
        assert result["success"] is False
        assert "accept" in result["error"] and "dismiss" in result["error"]

    def test_driver_error_surfaces_as_failure_not_crash(self, camoufox_route):
        class RacyDriver(FakeDriver):
            def respond_to_dialog(self, dialog_id, *, accept, prompt_text=None):
                raise DriverError("dialog cf-d-1 is not pending (known: [])")  # the watchdog won the race

        camoufox_route["driver"] = RacyDriver([_dialog(1)])
        result = json.loads(dialog_tool.browser_dialog("accept", task_id="t"))
        assert result["success"] is False
        assert "not pending" in result["error"]


class TestNoBrowserAtAll:
    def test_honest_error_without_supervisor_or_driver(self, no_supervisor, monkeypatch):
        monkeypatch.setattr("browser.session_camoufox.driver_for_task", lambda task_id: None)
        result = json.loads(dialog_tool.browser_dialog("accept", task_id="t"))
        assert result["success"] is False
        assert "No CDP supervisor" in result["error"]


class TestAvailabilityGate:
    def test_gate_opens_for_camoufox_engine_without_cdp(self, monkeypatch):
        monkeypatch.setattr("tools.browser_cdp_tool._browser_cdp_check", lambda: False)
        monkeypatch.setattr("browser.session_camoufox.using_camoufox_engine", lambda: True)
        assert dialog_tool._browser_dialog_check() is True

    def test_gate_closed_without_cdp_or_camoufox(self, monkeypatch):
        monkeypatch.setattr("tools.browser_cdp_tool._browser_cdp_check", lambda: False)
        monkeypatch.setattr("browser.session_camoufox.using_camoufox_engine", lambda: False)
        assert dialog_tool._browser_dialog_check() is False

    def test_gate_open_on_cdp_regardless_of_engine(self, monkeypatch):
        monkeypatch.setattr("tools.browser_cdp_tool._browser_cdp_check", lambda: True)
        monkeypatch.setattr("browser.session_camoufox.using_camoufox_engine",
                            lambda: pytest.fail("a CDP yes must short-circuit the engine probe"))
        assert dialog_tool._browser_dialog_check() is True
