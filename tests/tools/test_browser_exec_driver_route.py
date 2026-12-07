"""Routing tests for the browser_exec transport seam (driver-backed Camoufox sessions).

The seam: ``_export_session_cdp`` detects a camoufox session (features.camoufox, no cdp_url) and
marks the route driver-backed; ``browser_exec`` then executes in-process through
``browser.driver_exec`` instead of spawning the harness CLI. These tests pin both directions:
camoufox never spawns a subprocess, and a CDP-carrying session never touches the driver path.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from browser.driver import BrowserDriver, DriverError, TargetInfo
from browser.driver_exec import run_exec
from tools import browser_use_cli as bu_cli


class _MiniDriver(BrowserDriver):
    """Smallest live driver for the route tests: one blank page, real evaluate-through-js."""

    def __init__(self):
        self.pages = {}
        self.current = None
        self._seq = 0
        self.alive = True

    def start(self): pass

    def stop(self): self.alive = False

    def is_alive(self): return self.alive

    def list_targets(self):
        return [TargetInfo(target_id=t, type="page", url=u, title="") for t, u in self.pages.items()]

    def create_target(self, url="about:blank"):
        self._seq += 1
        tid = f"t{self._seq}"
        self.pages[tid] = url
        self.current = tid
        return tid

    def close_target(self, target_id):
        self.pages.pop(target_id, None)
        if self.current == target_id:
            self.current = None

    def attach(self, target_id):
        if target_id not in self.pages:
            raise DriverError("unknown target")
        self.current = target_id

    def activate_target(self, target_id): pass

    def navigate(self, url, *, timeout=None):
        self.pages[self.current] = url

    def evaluate(self, expression, *, timeout=None):
        if "location.href" in expression:
            return json.dumps({"url": self.pages.get(self.current, ""), "title": "", "w": 1,
                               "h": 1, "sx": 0, "sy": 0, "pw": 1, "ph": 1})
        return None

    def insert_text(self, text, *, timeout=None): pass

    def click(self, x, y, *, button="left", click_count=1, timeout=None): pass

    def press_key(self, key, *, modifiers=0, timeout=None): pass

    def scroll(self, x, y, dx, dy, *, timeout=None): pass

    def set_input_files(self, selector, files, *, timeout=None): pass

    def screenshot(self, *, fmt="png", full_page=False, timeout=None): return b"png"

    def get_cookies(self, *, timeout=None): return []


@pytest.fixture
def route_env(monkeypatch, tmp_path):
    """Neutral browser_exec routing: no cloud, no CDP override, no real profile, no fencing."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(bu_cli, "_find_cli", lambda: ["fake-cli"])
    monkeypatch.setattr(bu_cli, "_base_subprocess_env", dict)
    monkeypatch.setattr("browser.session_cdp.get_cdp_override", lambda: "")
    monkeypatch.setattr("browser.session_cdp.get_cdp_override_raw", lambda: "")
    monkeypatch.setattr("browser.session_cloud.get_cloud_provider", lambda: None)
    monkeypatch.setattr("browser.session_real_profile.real_profile_cdp", lambda: (None, None))
    monkeypatch.setattr("browser.session.run_fenced", lambda _features, fn: fn())
    monkeypatch.setattr("agent.redact.redact_sensitive_text", lambda text, force=False: text)
    # No subprocess may spawn in these tests unless explicitly expected.
    monkeypatch.setattr(bu_cli, "_run_cli_killing_process_group",
                        lambda *a, **kw: pytest.fail("a driver-backed exec must not spawn the harness CLI"))
    return tmp_path


def _camoufox_session(name="cf-test"):
    return {"session_name": name, "cdp_url": None, "features": {"local": True, "camoufox": True}}


class TestDriverBackedRoute:
    def test_camoufox_session_runs_in_process_with_result_parity(self, route_env, monkeypatch, tmp_path):
        monkeypatch.setattr("browser.session.get_session_info",
                            lambda key: _camoufox_session())
        driver = _MiniDriver()
        monkeypatch.setattr("browser.session_camoufox.get_driver", lambda name: driver)

        result = json.loads(bu_cli.browser_exec(
            'new_tab("https://example.com")\nprint("the-url-is", js("location.href"))',
            session="stealth", task_id="t"))

        assert result["success"] is True, result
        assert result["exit_code"] == 0
        assert "the-url-is" in result["output"]
        assert result.get("session") == "stealth"
        assert "workspace" in result  # the workspace contract holds on the in-process path too

    def test_camoufox_exec_error_surfaces_as_failed_result_not_crash(self, route_env, monkeypatch):
        monkeypatch.setattr("browser.session.get_session_info",
                            lambda key: _camoufox_session())
        monkeypatch.setattr("browser.session_camoufox.get_driver", lambda name: _MiniDriver())
        result = json.loads(bu_cli.browser_exec('cdp("Page.navigate", url="https://x")', task_id="t"))
        assert result["success"] is False
        assert "speaks no CDP" in result["stderr"]

    def test_missing_driver_is_an_honest_error(self, route_env, monkeypatch):
        monkeypatch.setattr("browser.session.get_session_info",
                            lambda key: _camoufox_session())
        monkeypatch.setattr("browser.session_camoufox.get_driver", lambda name: None)
        result = json.loads(bu_cli.browser_exec("print(1)", task_id="t"))
        assert "error" in result or result.get("success") is False
        assert "gone" in json.dumps(result).lower()

    def test_exec_registers_the_task_driver_association(self, route_env, monkeypatch):
        """browser_dialog finds the task's browser through this: the exec dispatch is where
        task and driver meet, so it is where the association is written."""
        monkeypatch.setattr("browser.session.get_session_info",
                            lambda key: _camoufox_session())
        driver = _MiniDriver()
        monkeypatch.setattr("browser.session_camoufox.get_driver", lambda name: driver)
        registered = {}
        monkeypatch.setattr("browser.session_camoufox.register_task_driver",
                            lambda task_id, d: registered.update({task_id: d}))
        bu_cli.browser_exec("print(1)", task_id="task-abc")
        assert registered.get("task-abc") is driver


class TestCdpRouteUnchanged:
    def test_cdp_session_still_spawns_the_subprocess(self, route_env, monkeypatch):
        """Regression guard: a session carrying a cdp_url never enters the driver path."""
        session = {"session_name": "h-test", "cdp_url": "ws://127.0.0.1:9222/devtools/browser/x",
                   "features": {"local": True}}
        monkeypatch.setattr("browser.session.get_session_info", lambda key: session)
        monkeypatch.setattr("browser.session_camoufox.get_driver",
                            lambda name: pytest.fail("a CDP session must not touch the driver registry"))
        spawned = {}

        class Proc:
            returncode = 0
            stdout = "subprocess-output"
            stderr = ""

        def fake_run(cmd, code, env, timeout):
            spawned["env"] = dict(env)
            return Proc()

        monkeypatch.setattr(bu_cli, "_run_cli_killing_process_group", fake_run)
        monkeypatch.setattr(bu_cli, "_own_harness_daemon", lambda env: False)
        monkeypatch.setattr(bu_cli, "_attach_vault_supervisor", lambda env, task_id: None)
        monkeypatch.setattr(bu_cli, "_record_driven_tab", lambda env, task_id: None)
        result = json.loads(bu_cli.browser_exec("print(1)", task_id="t"))
        assert result["success"] is True
        assert result["output"] == "subprocess-output"
        assert "_HERMES_BU_DRIVER_SESSION" not in spawned["env"]
        assert spawned["env"].get("BU_CDP_WS") == "ws://127.0.0.1:9222/devtools/browser/x"
