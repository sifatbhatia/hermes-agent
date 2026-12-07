"""Per-bot persistent browser identities (``browser.per_bot_profile`` / ``browser.user_data_dir``).

The behavior contract:

* the default is one persistent ``<HERMES_HOME>/browser`` per Hermes profile, including the default
  profile, so every session and restart reuses the same cookie/login jar;
* an explicit ``browser.user_data_dir`` wins over the per-bot default, keeping its historical
  ``~`` / relative-path semantics;
* ``browser.per_bot_profile: false`` restores the exact legacy ephemeral launcher call;
* sessions expose the owning profile and browser profile dir;
* Chromium launches reuse the existing shared-profile launcher path, so same-profile sessions
  serialize on the launcher's cross-process lock while different profiles use different dirs.

Everything here runs the real config/session layer with the launcher mocked at its seam; the
launcher's own cross-process locking has dedicated tests in ``test_browser_launcher_shared_*``.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from browser import session as bs
from browser import session_cloud as sc
from hermes_constants import hermes_home_key


def _write_config(home: Path, browser: dict | None = None) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(json.dumps({"browser": browser or {}}), encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_caches(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(tmp_path / "managed"))
    sc.reset_caches()
    for name in ("_active_sessions", "_session_last_activity", "_session_owner_homes", "_cleanup_failures"):
        monkeypatch.setattr(bs, name, {})
    yield
    sc.reset_caches()


def _profile_home(tmp_path: Path, name: str, browser: dict | None = None) -> Path:
    home = tmp_path / "profiles" / name
    _write_config(home, browser)
    return home


def test_default_is_a_persistent_browser_dir_under_the_active_profile(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(home)
    sc.reset_caches()
    assert sc.user_data_dir() == str(home / "browser")
    assert sc.per_bot_profile() is True


def test_explicit_user_data_dir_wins_over_per_bot_default(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(home, {"user_data_dir": str(tmp_path / "mine")})
    sc.reset_caches()
    assert sc.user_data_dir() == str(tmp_path / "mine")


def test_relative_and_tilde_overrides_keep_their_historical_semantics(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    # os.path.expanduser is Windows-sensitive; the expansion itself is stdlib behavior, so pin
    # expanduser directly rather than faking the host OS.
    monkeypatch.setattr("os.path.expanduser", lambda value: str(tmp_path / "user" / "pin")
                        if value == "~/pin" else value)
    _write_config(home, {"user_data_dir": "~/pin"})
    sc.reset_caches()
    assert sc.user_data_dir() == str(tmp_path / "user" / "pin")
    _write_config(home, {"user_data_dir": "pin"})
    sc.reset_caches()
    assert sc.user_data_dir() == str(home / "pin")


def test_knob_off_restores_the_legacy_ephemeral_launcher_call(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(home, {"per_bot_profile": False})
    sc.reset_caches()
    monkeypatch.setattr("bots.desktop.runtime.published_env", dict)
    monkeypatch.setattr("bots.desktop.runtime.tool_placement", lambda: "gateway")
    calls = []

    def launch(key, **kwargs):
        calls.append((key, kwargs))
        return SimpleNamespace(cdp_url="ws://127.0.0.1:1/devtools/browser/x", pid=1), None

    monkeypatch.setattr("browser.launcher.launch_chromium", launch)
    info = bs._create_chromium_session("task-a")

    assert calls == [("task-a", {})], "knob off must be byte-identical to the legacy ephemeral call"
    assert info["shared_profile"] is False
    assert info["browser_profile_dir"] == ""


def test_default_per_bot_profile_uses_the_shared_profile_launcher_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(home)
    sc.reset_caches()
    monkeypatch.setattr("bots.desktop.runtime.published_env", dict)
    monkeypatch.setattr("bots.desktop.runtime.tool_placement", lambda: "gateway")
    calls = []

    def launch(key, **kwargs):
        calls.append((key, kwargs))
        return SimpleNamespace(cdp_url="ws://127.0.0.1:1/devtools/browser/x", pid=1), None

    monkeypatch.setattr("browser.launcher.launch_chromium", launch)
    info = bs._create_chromium_session("task-a")

    assert calls == [(f"profile:{home / 'browser'}", {"user_data_dir": str(home / "browser"),
                                                       "ephemeral": False})]
    assert info["shared_profile"] is True
    assert info["browser_profile_dir"] == str(home / "browser")


def test_sessions_expose_owner_profile_home_key_and_browser_profile_dir(tmp_path, monkeypatch):
    a = _profile_home(tmp_path, "alpha")
    b = _profile_home(tmp_path, "beta")
    monkeypatch.setattr("bots.desktop.runtime.published_env", dict)
    monkeypatch.setattr("bots.desktop.runtime.tool_placement", lambda: "gateway")
    monkeypatch.setattr("browser.session_lifecycle.start_cleanup_thread", lambda: None)
    monkeypatch.setattr("browser.session_lifecycle.update_session_activity", lambda key: None)
    monkeypatch.setattr("browser.session_cdp.get_cdp_override", lambda: "")
    monkeypatch.setattr("browser.session_cloud.get_cloud_provider", lambda: None)

    def launch(key, **kwargs):
        return SimpleNamespace(cdp_url=f"ws://127.0.0.1:1/devtools/browser/{key}", pid=1), None

    monkeypatch.setattr("browser.launcher.launch_chromium", launch)
    info_a = bs._publish("task-a", bs._session_record("h", "ws://a", {"local": True}), hermes_home_key(a))
    info_b = bs._publish("task-b", bs._session_record("h", "ws://b", {"local": True}), hermes_home_key(b))

    assert info_a["owner_profile"] == "alpha" and info_a["home_key"] == hermes_home_key(a)
    assert info_b["owner_profile"] == "beta" and info_b["home_key"] == hermes_home_key(b)
    assert info_a["home_key"] != info_b["home_key"]
    assert info_a["browser_profile_dir"] == ""


def test_two_profiles_resolve_two_dirs_and_launch_in_parallel(tmp_path, monkeypatch):
    """Different bots get different launcher keys and never share one lock/launch call."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    a = _profile_home(tmp_path, "alpha")
    b = _profile_home(tmp_path, "beta")
    barrier = threading.Barrier(2)
    seen = []

    def in_profile(home: Path) -> None:
        token = set_hermes_home_override(str(home))
        try:
            sc.reset_caches()
            monkeypatch.setattr("bots.desktop.runtime.published_env", dict)
            monkeypatch.setattr("bots.desktop.runtime.tool_placement", lambda: "gateway")
            from browser import launcher
            key, kwargs, shared = bs._launch_target("task")
            assert key == f"profile:{home / 'browser'}" and shared is True
            with launcher._key_lock(key):
                # Different dirs => different locks; both threads reach the barrier.
                barrier.wait(timeout=5)
                seen.append(key)
        finally:
            reset_hermes_home_override(token)

    threads = [threading.Thread(target=in_profile, args=(a,)),
               threading.Thread(target=in_profile, args=(b,))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(seen) == sorted([f"profile:{a / 'browser'}", f"profile:{b / 'browser'}"])


def test_hybrid_sidecar_does_not_get_the_per_bot_default(tmp_path, monkeypatch):
    """The private-URL sidecar must not carry the bot's cookie jar to an internal host."""
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(home)
    sc.reset_caches()
    monkeypatch.setattr("bots.desktop.runtime.published_env", dict)
    assert bs._launch_target("task::local") == ("task::local", {}, False)


def test_bot_desktop_profile_dir_stays_the_screen_identity(tmp_path, monkeypatch):
    """The dock/agent identity must not move to the new <home>/browser default."""
    from browser import desktop_profile
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write_config(home)
    monkeypatch.setattr("browser.desktop_profile.runtime.state_dir", lambda: tmp_path / "bot-desktop")
    sc.reset_caches()
    assert desktop_profile.profile_dir() == tmp_path / "bot-desktop" / "browser-profile"
