"""Invariant tests for the display-path MCP config cache in tools.mcp.discovery.

``get_mcp_status`` is asked for the configured-server list once per gateway session
resume, and ``_load_mcp_config`` re-parses the profile's .env, re-interpolates and
re-validates every server entry on each call. The display path caches per owner home
inside the registry's probe TTL — while connect/spawn/reconcile keep reading fresh
(they never touch this cache), and runtime state merges live regardless.
"""

import time

import pytest

from tools.mcp import discovery


@pytest.fixture(autouse=True)
def _clear_display_cache():
    with discovery._mcp_config_display_lock:
        discovery._mcp_config_display_cache.clear()
    yield
    with discovery._mcp_config_display_lock:
        discovery._mcp_config_display_cache.clear()


def _counting_load(loads, value=None):
    def _load():
        loads.append(1)
        return dict(value if value is not None else {"srv": {"url": "http://127.0.0.1:1/mcp"}})
    return _load


def test_repeat_status_reads_load_config_once(monkeypatch):
    loads = []
    monkeypatch.setattr(discovery._config, "_load_mcp_config", _counting_load(loads))
    discovery.get_mcp_status()
    discovery.get_mcp_status()
    assert len(loads) == 1


def test_display_cache_expires_with_ttl(monkeypatch):
    loads = []
    monkeypatch.setattr(discovery._config, "_load_mcp_config", _counting_load(loads))
    clock = [time.monotonic()]
    monkeypatch.setattr(discovery.time, "monotonic", lambda: clock[0])
    discovery.get_mcp_status()
    clock[0] += discovery._MCP_CONFIG_DISPLAY_TTL + 1
    discovery.get_mcp_status()
    assert len(loads) == 2


def test_epoch_bump_drops_display_cache(monkeypatch):
    """An MCP management action (which bumps the check_fn epoch) shows on the next status read."""
    from tools import registry

    loads = []
    monkeypatch.setattr(discovery._config, "_load_mcp_config", _counting_load(loads))
    discovery.get_mcp_status()
    registry.invalidate_check_fn_cache()
    discovery.get_mcp_status()
    assert len(loads) == 2


def test_caller_supplied_config_never_touches_cache(monkeypatch):
    """Connect/spawn callers pass ``configured`` explicitly or load directly — the display
    cache must not swallow their fresh reads."""
    loads = []
    monkeypatch.setattr(discovery._config, "_load_mcp_config", _counting_load(loads))
    discovery.get_mcp_status(configured={"srv": {"url": "http://127.0.0.1:1/mcp"}})
    assert loads == []
    assert not discovery._mcp_config_display_cache


def test_runtime_state_still_merges_fresh(monkeypatch):
    """A cached config must not freeze runtime truth: a server that connects mid-TTL
    reports connected on the very next status read."""
    loads = []
    monkeypatch.setattr(discovery._config, "_load_mcp_config", _counting_load(loads))
    first = discovery.get_mcp_status()
    assert first and first[0]["status"] != "connected"

    class _LiveServer:
        session = object()
        _registered_tool_names = ["x"]
        _sampling = False
        _park_reason = None
        _tools = {}

    server_key = discovery._server_key("srv")
    assert server_key not in discovery._core._servers  # starts unconnected
    with discovery._core._lock:
        discovery._core._servers[server_key] = _LiveServer()
    try:
        second = discovery.get_mcp_status()
    finally:
        with discovery._core._lock:
            discovery._core._servers.pop(server_key, None)
    assert len(loads) == 1  # still inside the TTL — the CONFIG was served from cache
    assert second[0]["status"] == "connected"
    assert second[0]["connected"] is True
