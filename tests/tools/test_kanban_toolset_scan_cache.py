"""Invariant tests for the per-profile scan cache in tools.kanban_tools.

The profile-toolset scan expands every platform's composite toolset — probing credential
stores under file locks — and ran on every check_fn probe, the dominant measured cost of
a gateway session resume. The cache must serve repeat probes within the TTL, drop early
when the check_fn epoch is bumped (explicit reconfiguration), and never cache the
context-dependent halves of the gate (those live in ``_visible``, not the scan).
"""

import time
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _clear_scan_cache():
    from tools import kanban_tools
    kanban_tools._kanban_toolset_scan_cache.clear()
    yield
    kanban_tools._kanban_toolset_scan_cache.clear()


def _scan_once(calls, value=False):
    def _scan(requested):
        calls.append(requested)
        return value
    return _scan


def test_scan_result_cached_within_ttl():
    """Repeat probes inside the TTL run the platform expansion once."""
    from tools import kanban_tools

    calls = []
    with patch.object(kanban_tools, "_scan_profile_kanban_toolset", side_effect=_scan_once(calls, True)):
        assert kanban_tools._profile_has_kanban_toolset() is True
        assert kanban_tools._profile_has_kanban_toolset() is True
    assert len(calls) == 1


def test_false_scan_result_is_cached_too():
    """The hot path — a profile WITHOUT the kanban toolset — must cache its False as well."""
    from tools import kanban_tools

    calls = []
    with patch.object(kanban_tools, "_scan_profile_kanban_toolset", side_effect=_scan_once(calls, False)):
        assert kanban_tools._profile_has_kanban_toolset() is False
        assert kanban_tools._profile_has_kanban_toolset() is False
    assert len(calls) == 1


def test_epoch_bump_drops_cached_verdict():
    """A reconfiguration (invalidate_check_fn_cache) must be visible on the next probe."""
    from tools import kanban_tools
    from tools import registry

    calls = []
    with patch.object(kanban_tools, "_scan_profile_kanban_toolset", side_effect=_scan_once(calls, False)):
        assert kanban_tools._profile_has_kanban_toolset() is False
        registry.invalidate_check_fn_cache()
        assert kanban_tools._profile_has_kanban_toolset() is False
    assert len(calls) == 2


def test_cache_expires_with_ttl(monkeypatch):
    """A config edit made outside any invalidation path still shows once the TTL lapses."""
    from tools import kanban_tools

    calls = []
    clock = [time.monotonic()]
    monkeypatch.setattr(kanban_tools.time, "monotonic", lambda: clock[0])
    with patch.object(kanban_tools, "_scan_profile_kanban_toolset", side_effect=_scan_once(calls, True)):
        kanban_tools._profile_has_kanban_toolset()
        clock[0] += kanban_tools._KANBAN_TOOLSET_SCAN_TTL + 1
        kanban_tools._profile_has_kanban_toolset()
    assert len(calls) == 2


def test_explicit_kanban_request_never_reads_cache():
    """Schema assembly naming kanban explicitly short-circuits True without touching the scan."""
    from tools import kanban_tools
    from tools.kanban_toolset_context import scoped_kanban_toolset_selection

    calls = []
    with patch.object(kanban_tools, "_scan_profile_kanban_toolset", side_effect=_scan_once(calls)):
        with scoped_kanban_toolset_selection(["kanban"]):
            assert kanban_tools._profile_has_kanban_toolset() is True
    assert calls == []


def test_requested_true_false_cached_under_separate_keys():
    """``requested`` False (schema assembly) and None (offer-time discovery) take different scan
    paths, so one must never serve the other's cached verdict."""
    from tools import kanban_tools
    from tools.kanban_toolset_context import scoped_kanban_toolset_selection

    calls = []
    with patch.object(kanban_tools, "_scan_profile_kanban_toolset", side_effect=_scan_once(calls, True)):
        kanban_tools._profile_has_kanban_toolset()  # requested None
        with scoped_kanban_toolset_selection([]):
            kanban_tools._profile_has_kanban_toolset()  # requested False
    assert len(calls) == 2
    assert set(calls) == {None, False}
