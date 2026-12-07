"""Tests for the Camoufox engine (``browser.engine: camoufox``) in the browser session layer.

Mirrors ``tests/browser/test_browser_lightpanda.py``: engine resolution, factory selection in
``_create_local_session``, backend liveness and teardown — all with the driver launch monkeypatched,
so no camoufox install or browser is needed.
"""

import threading
from unittest.mock import MagicMock, patch

import pytest
from bots.desktop import placement
from browser import launcher
from browser import session as bs
from browser import session_camoufox as cf
from browser import session_cdp as bs_cdp
from browser import session_cloud as bs_cloud
from browser import session_lifecycle as lifecycle


@pytest.fixture(autouse=True)
def _clean_engine_cache():
    bs_cloud.reset_caches()
    yield
    bs_cloud.reset_caches()


class _FakeDriver:
    """A stand-in CamoufoxDriver for the registry paths (never starts a thread)."""

    def __init__(self, alive=True):
        self._alive = alive
        self.stopped = False

    def start(self):
        self._alive = True

    def is_alive(self):
        return self._alive

    def stop(self):
        self.stopped = True
        self._alive = False


class TestGetBrowserEngine:
    def test_config_camoufox(self):
        cfg = {"browser": {"engine": "camoufox"}}
        with patch("hermes_cli.config_effective.load_user_config_effective", return_value=cfg):
            assert bs_cloud.get_browser_engine() == "camoufox"

    def test_using_camoufox_engine_predicate(self):
        cfg = {"browser": {"engine": "camoufox"}}
        with patch("hermes_cli.config_effective.load_user_config_effective", return_value=cfg):
            assert cf.using_camoufox_engine() is True
        bs_cloud.reset_caches()  # engine resolution is memoized per home; the config changed
        cfg = {"browser": {"engine": "lightpanda"}}
        with patch("hermes_cli.config_effective.load_user_config_effective", return_value=cfg):
            assert cf.using_camoufox_engine() is False

    def test_backend_name_labels_camoufox(self):
        cfg = {"browser": {"engine": "camoufox"}}
        with patch("hermes_cli.config_effective.load_user_config_effective", return_value=cfg):
            assert bs_cloud.browser_backend_name() == "camoufox"


class TestCamoufoxSessionCreation:
    def _local(self, monkeypatch, engine):
        monkeypatch.setattr("browser.session_real_profile.real_profile_cdp", lambda: (None, None))
        monkeypatch.setattr(bs_cloud, "get_browser_engine", lambda: engine)
        monkeypatch.setattr("bots.desktop.runtime.tool_placement", lambda: placement.GATEWAY)
        monkeypatch.setattr(launcher, "chromium_ready", lambda: (False, "Chromium browser is missing."))
        monkeypatch.setattr(bs_cloud, "is_headed_mode", lambda: False)

    def test_camoufox_local_mode_does_not_require_chromium(self, monkeypatch):
        self._local(monkeypatch, "camoufox")
        launched = []
        monkeypatch.setattr(cf, "launch_camoufox",
                            lambda name, **kw: launched.append((name, kw)) or (_FakeDriver(), None))
        monkeypatch.setattr(launcher, "launch_chromium",
                            lambda *a, **kw: pytest.fail("Camoufox must not launch Chromium"))
        info = bs._create_local_session("task-1")
        assert info["features"] == {"local": True, "camoufox": True}
        assert info["cdp_url"] is None  # camoufox speaks no CDP — documented downstream breakage
        assert launched and launched[0][1].get("headless") is True

    def test_camoufox_launch_error_surfaces(self, monkeypatch):
        self._local(monkeypatch, "camoufox")
        monkeypatch.setattr(cf, "launch_camoufox", lambda name, **kw: (None, "no camoufox package"))
        with pytest.raises(RuntimeError, match="no camoufox package"):
            bs._create_local_session("task-1")

    def test_chromium_default_unaffected(self, monkeypatch):
        self._local(monkeypatch, "auto")
        with pytest.raises(RuntimeError, match="Chromium browser is missing"):
            bs._create_local_session("task-1")

    def test_launch_camoufox_without_package_reports_install_hint(self, monkeypatch):
        monkeypatch.setattr(cf, "camoufox_available", lambda: False)
        driver, err = cf.launch_camoufox("cf-test")
        assert driver is None and err and "camoufox" in err and "browser.engine" in err


class TestCamoufoxRegistry:
    def test_launch_registers_and_stop_releases(self, monkeypatch):
        monkeypatch.setattr(cf, "camoufox_available", lambda: True)
        fake = _FakeDriver()
        monkeypatch.setattr(cf, "CamoufoxDriver", lambda **kw: fake)
        driver, err = cf.launch_camoufox("cf-reg")
        assert err is None and driver is fake
        assert cf.get_driver("cf-reg") is fake
        cf.stop_camoufox("cf-reg")
        assert fake.stopped is True
        assert cf.get_driver("cf-reg") is None

    def test_stop_all(self, monkeypatch):
        fake_a, fake_b = _FakeDriver(), _FakeDriver()
        with cf._drivers_lock:
            cf._drivers["cf-a"] = fake_a
            cf._drivers["cf-b"] = fake_b
        cf.stop_all_camoufox()
        assert fake_a.stopped and fake_b.stopped
        with cf._drivers_lock:
            assert not cf._drivers


class TestBackendDeadAndTeardown:
    def test_backend_dead_follows_driver_liveness(self):
        info = {"session_name": "cf-x", "features": {"local": True, "camoufox": True}}
        with cf._drivers_lock:
            cf._drivers["cf-x"] = _FakeDriver(alive=True)
        try:
            assert bs._backend_dead(info) is False
            with cf._drivers_lock:
                cf._drivers["cf-x"] = _FakeDriver(alive=False)
            assert bs._backend_dead(info) is True
            with cf._drivers_lock:
                cf._drivers.pop("cf-x")
            assert bs._backend_dead(info) is True  # registry loss means the driver is gone
        finally:
            with cf._drivers_lock:
                cf._drivers.pop("cf-x", None)

    def test_release_session_backend_stops_the_driver(self, monkeypatch):
        stopped = []
        monkeypatch.setattr(cf, "stop_camoufox", lambda name: stopped.append(name))
        lifecycle.release_session_backend("task-1", {
            "session_name": "cf-rel", "cdp_url": None, "features": {"local": True, "camoufox": True}})
        assert stopped == ["cf-rel"]


class TestEngineOverride:
    def test_hybrid_local_sidecar_uses_camoufox_even_with_cloud_provider(self, monkeypatch):
        mock_provider = MagicMock()
        launched = []
        monkeypatch.setattr(bs, "_active_sessions", {})
        monkeypatch.setattr(lifecycle, "start_cleanup_thread", lambda: None)
        monkeypatch.setattr(lifecycle, "update_session_activity", lambda key: None)
        monkeypatch.setattr(bs_cloud, "get_cloud_provider", lambda: mock_provider)
        monkeypatch.setattr(bs_cdp, "get_cdp_override", lambda: "")
        monkeypatch.setattr(bs_cloud, "get_browser_engine", lambda: "camoufox")
        monkeypatch.setattr(bs_cloud, "is_headed_mode", lambda: False)
        monkeypatch.setattr(cf, "launch_camoufox",
                            lambda name, **kw: launched.append(name) or (_FakeDriver(), None))

        info = bs.get_session_info("task::local")

        assert len(launched) == 1
        assert info["features"]["camoufox"] is True
        mock_provider.create_session.assert_not_called()
        with bs._cleanup_lock:
            bs._active_sessions.pop("task::local", None)


class TestRealProfileConflict:
    def test_camoufox_engine_refuses_real_profile_like_lightpanda(self, monkeypatch):
        monkeypatch.setattr(bs_cloud, "use_real_profile", lambda: True)
        monkeypatch.setattr(bs_cloud, "get_browser_engine", lambda: "camoufox")
        from browser.session_real_profile import real_profile_cdp
        cdp, err = real_profile_cdp()
        assert cdp is None and err and "camoufox" in err and "cannot load a real Chromium profile" in err
