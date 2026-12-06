"""Invariant tests for the branch-probe TTL cache in tui_gateway.git_probe.

Every session resume, sidebar open and cwd row probed ``git branch`` uncached — one or
two subprocess spawns per call. The cache must serve repeat reads within the positive
TTL, re-probe after it, and cache "not a repo" negatives for the longer negative TTL.
"""

import time

import pytest

from tui_gateway import git_probe


@pytest.fixture(autouse=True)
def _clear_branch_cache():
    with git_probe._branch_cache_lock:
        git_probe._branch_cache.clear()
    yield
    with git_probe._branch_cache_lock:
        git_probe._branch_cache.clear()


def _counting_run_git(spawns, answer="main"):
    def _run(cwd, *args):
        spawns.append((cwd, args))
        return answer
    return _run


def test_repeat_reads_spawn_once(monkeypatch):
    spawns = []
    monkeypatch.setattr(git_probe, "run_git", _counting_run_git(spawns))
    assert git_probe.branch("/x") == "main"
    assert git_probe.branch("/x") == "main"
    assert len(spawns) == 1


def test_positive_entry_expires(monkeypatch):
    spawns = []
    monkeypatch.setattr(git_probe, "run_git", _counting_run_git(spawns))
    clock = [time.monotonic()]
    monkeypatch.setattr(git_probe.time, "monotonic", lambda: clock[0])
    git_probe.branch("/x")
    clock[0] += git_probe._BRANCH_POS_TTL + 1
    git_probe.branch("/x")
    assert len(spawns) == 2


def test_negative_result_uses_negative_ttl(monkeypatch):
    """A non-repo cwd is not re-probed on every resume either — it gets the longer TTL."""
    spawns = []
    monkeypatch.setattr(git_probe, "run_git", _counting_run_git(spawns, answer=""))
    clock = [time.monotonic()]
    monkeypatch.setattr(git_probe.time, "monotonic", lambda: clock[0])
    # An empty answer probes twice per round: ``branch --show-current`` then the rev-parse fallback.
    probes = lambda: sum(1 for _, args in spawns if args[:1] == ("branch",))
    assert git_probe.branch("/not-a-repo") == ""
    clock[0] += git_probe._BRANCH_POS_TTL + 1  # past the positive TTL…
    git_probe.branch("/not-a-repo")
    assert probes() == 1  # …still cached: negatives live longer
    clock[0] += git_probe._NEG_TTL
    git_probe.branch("/not-a-repo")
    assert probes() == 2


def test_distinct_cwds_probe_independently(monkeypatch):
    spawns = []
    monkeypatch.setattr(git_probe, "run_git", _counting_run_git(spawns))
    git_probe.branch("/a")
    git_probe.branch("/b")
    git_probe.branch("/a")
    assert len(spawns) == 2


def test_empty_cwd_never_probes(monkeypatch):
    spawns = []
    monkeypatch.setattr(git_probe, "run_git", _counting_run_git(spawns))
    assert git_probe.branch("") == ""
    assert spawns == []
