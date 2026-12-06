"""Invariant tests for the per-profile skills scan cache in hermes_cli.banner.

A multiplex gateway binds a routed home per profile; before the per-home cache the
launch-home memo was bypassed there, so EVERY session inventory re-walked the whole
skills tree. The cache must key per home (profiles never alias), expire by TTL, and
drop on an explicit reload (clear_skills_cache).
"""

import time
from unittest.mock import patch

import pytest

_MOCK_SKILLS = [
    {"name": "skill-a", "description": "A skill", "category": "tools"},
]


@pytest.fixture(autouse=True)
def _reset_caches():
    from hermes_cli.banner import reset_available_skills_caches
    reset_available_skills_caches()
    yield
    reset_available_skills_caches()


def _scan_counting(counts, skills=None):
    def _scan():
        counts.append(1)
        return list(skills if skills is not None else _MOCK_SKILLS)
    return _scan


def test_routed_profile_scan_is_cached_within_ttl(tmp_path):
    """Two inventory reads for the same routed home pay ONE tree walk inside the TTL."""
    from hermes_cli import banner
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home = tmp_path / "home"
    home.mkdir()
    token = set_hermes_home_override(str(home))
    try:
        calls = []
        with patch("tools.skills_tool.find_all_skills", side_effect=_scan_counting(calls)):
            first = banner.get_available_skills()
            second = banner.get_available_skills()
        assert first == second == {"tools": ["skill-a"]}
        assert len(calls) == 1
    finally:
        reset_hermes_home_override(token)


def test_routed_profiles_never_alias(tmp_path):
    """Two routed homes get independent scans — never one profile's skills in another's banner."""
    from hermes_cli import banner
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home_a, home_b = tmp_path / "a", tmp_path / "b"
    home_a.mkdir()
    home_b.mkdir()

    def scan_for(label):
        def _scan():
            return [{"name": f"skill-{label}", "description": "", "category": "tools"}]
        return _scan

    token = set_hermes_home_override(str(home_a))
    try:
        with patch("tools.skills_tool.find_all_skills", side_effect=scan_for("a")):
            assert banner.get_available_skills() == {"tools": ["skill-a"]}
    finally:
        reset_hermes_home_override(token)

    token = set_hermes_home_override(str(home_b))
    try:
        # The cached answer for home A must not leak into home B even without a new scan.
        with patch("tools.skills_tool.find_all_skills", side_effect=scan_for("b")):
            assert banner.get_available_skills() == {"tools": ["skill-b"]}
    finally:
        reset_hermes_home_override(token)


def test_clear_skills_cache_drops_profile_memo(tmp_path):
    """An explicit reload never waits out the TTL."""
    from hermes_cli import banner
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.skills_tool import clear_skills_cache

    home = tmp_path / "home"
    home.mkdir()
    token = set_hermes_home_override(str(home))
    try:
        calls = []
        with patch("tools.skills_tool.find_all_skills", side_effect=_scan_counting(calls)):
            banner.get_available_skills()
            clear_skills_cache()
            banner.get_available_skills()
        assert len(calls) == 2
    finally:
        reset_hermes_home_override(token)


def test_profile_memo_expires_with_ttl(tmp_path, monkeypatch):
    """After the TTL the next inventory re-scans (a hand-installed skill shows up)."""
    from hermes_cli import banner
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home = tmp_path / "home"
    home.mkdir()
    token = set_hermes_home_override(str(home))
    try:
        calls = []
        clock = [time.monotonic()]
        monkeypatch.setattr(banner.time, "monotonic", lambda: clock[0])
        with patch("tools.skills_tool.find_all_skills", side_effect=_scan_counting(calls)):
            banner.get_available_skills()
            clock[0] += banner._AVAILABLE_SKILLS_HOME_TTL + 1
            banner.get_available_skills()
        assert len(calls) == 2
    finally:
        reset_hermes_home_override(token)


def test_launch_home_memo_path_unchanged():
    """No override: the launch-home memo still serves repeat reads with one scan."""
    from hermes_cli import banner

    calls = []
    with patch("tools.skills_tool.find_all_skills", side_effect=_scan_counting(calls)):
        first = banner.get_available_skills()
        second = banner.get_available_skills()
    assert first == second == {"tools": ["skill-a"]}
    assert len(calls) == 1
