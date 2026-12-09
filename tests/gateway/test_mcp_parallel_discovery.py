import asyncio
import threading
import time
import types
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from unittest.mock import patch

import pytest

_TEST_HOME: ContextVar[str] = ContextVar("_TEST_HOME", default="")


@pytest.mark.asyncio
async def test_multiplex_mcp_discovery_runs_concurrently_with_isolated_contexts(tmp_path):
    from gateway.run import _discover_gateway_mcp_tools

    profiles = [(f"p{i}", tmp_path / f"p{i}") for i in range(6)]
    seen_homes: list[str] = []
    active = 0
    max_active = 0
    lock = threading.Lock()

    @contextmanager
    def fake_scope(profile_home: Path):
        tok = _TEST_HOME.set(str(profile_home))
        try:
            yield
        finally:
            _TEST_HOME.reset(tok)

    def fake_discover():
        nonlocal active, max_active
        home = _TEST_HOME.get()
        with lock:
            active += 1
            max_active = max(max_active, active)
            seen_homes.append(home)
        time.sleep(0.08)
        with lock:
            active -= 1
        return []

    cfg = types.SimpleNamespace(multiplex_profiles=True)
    with (
        patch("gateway.run._multiplex_profile_homes", return_value=profiles),
        patch("gateway.run._profile_runtime_scope", side_effect=fake_scope),
        patch("tools.mcp.manager.discover_mcp_tools", side_effect=fake_discover),
    ):
        t0 = time.monotonic()
        await _discover_gateway_mcp_tools(cfg)
        elapsed = time.monotonic() - t0

    assert set(seen_homes) == {str(p) for _, p in profiles}
    assert max_active >= 2, f"expected parallel discovery, got max_active={max_active}"
    assert elapsed < 0.40, f"expected parallel speedup (<0.40s), took {elapsed:.2f}s"
