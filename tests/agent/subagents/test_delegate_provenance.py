"""Provenance of delegation briefs: what a lead read from other chats, memory, private files or secrets is
traced into the brief it writes for a sub-agent, and reported, withheld or refused per
``delegation.provenance``."""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.subagents import provenance
from agent.subagents.spawn import delegate_task

OTHER_CHAT = ("Priya said the launch moves to the ninth because the vendor contract was not signed "
              "and legal wants another review of clause four before anyone commits")
PASSAGE = "the launch moves to the ninth because the vendor contract was not signed"


def _agent(home: Path | None = None):
    return SimpleNamespace(_delegate_depth=0,
                           persistence=SimpleNamespace(scope=SimpleNamespace(profile_dir=home)) if home else None)


@pytest.fixture(autouse=True)
def _fresh_settings():
    provenance.clear_settings_cache()
    yield
    provenance.clear_settings_cache()


def _config(mode: str, **extra):
    return patch("agent.subagents.config._load_config", return_value={"provenance": {"mode": mode, **extra}})


def _search_result() -> str:
    # session_search answers JSON; its escaped newlines must not glue the words together.
    return json.dumps({"results": [{"session": "telegram:priya", "snippet": OTHER_CHAT + "\nnext line"}]})


def test_warn_reports_text_from_another_chat_and_leaves_the_brief_alone():
    lead = _agent()
    with _config("warn"):
        provenance.observe_tool_result(lead, "session_search", {"query": "launch"}, _search_result())
        tasks = [{"goal": "Draft the status update", "context": f"Background: {PASSAGE}. Keep it short."}]
        report = provenance.review_tasks(lead, tasks)
    assert report["mode"] == "warn"
    assert report["tasks"] == [{"task": 0, "sources": {"other chat": 1}, "action": "passed unchanged"}]
    assert tasks[0]["context"] == f"Background: {PASSAGE}. Keep it short."


def test_a_few_shared_words_are_not_a_crossing():
    lead = _agent()
    with _config("warn"):
        provenance.observe_tool_result(lead, "session_search", {}, _search_result())
        assert provenance.review_tasks(lead, [{"goal": "Check whether the vendor contract was signed"}]) is None


def test_withhold_replaces_the_passage_and_masks_a_registered_secret():
    from agent.redact import clear_vault_redaction_values, register_vault_redaction_value

    lead = _agent()
    register_vault_redaction_value("vault-value-7f3a9c2e1b8d4a6f")
    try:
        with _config("withhold"):
            provenance.observe_tool_result(lead, "session_search", {}, _search_result())
            tasks = [{"goal": "Summarise", "context": f"{PASSAGE}. Token: vault-value-7f3a9c2e1b8d4a6f"}]
            report = provenance.review_tasks(lead, tasks)
    finally:
        clear_vault_redaction_values()
    context = tasks[0]["context"]
    assert "[withheld: other chat]" in context and "vendor contract" not in context
    assert "vault-value-7f3a9c2e1b8d4a6f" not in context
    assert report["tasks"][0]["sources"] == {"other chat": 1, "secret": 1}


def test_memory_entries_are_traced_from_the_leads_own_profile(tmp_path):
    (tmp_path / "memories").mkdir()
    (tmp_path / "memories" / "USER.md").write_text(
        "The user's sister is moving to Lisbon in March and does not want anyone told yet\n", encoding="utf-8")
    lead = _agent(tmp_path)
    with _config("warn"):
        report = provenance.review_tasks(
            lead, [{"goal": "Plan the trip", "context": "her sister is moving to Lisbon in March and does not want"}])
    assert report["tasks"][0]["sources"] == {"memory": 1}


def test_a_file_read_outside_the_workspace_is_private(tmp_path, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setattr(provenance, "_workspace", lambda agent: workspace.resolve())
    lead = _agent()
    text = "Payroll export for March with every salary and bank account number listed below in full"
    with _config("warn"):
        provenance.observe_tool_result(lead, "read_file", {"path": str(tmp_path / "payroll.txt")}, text)
        provenance.observe_tool_result(lead, "read_file", {"path": "src/app.py"},
                                       "def handler(request): return the response object to the caller unchanged")
        report = provenance.review_tasks(lead, [
            {"goal": "Fix the handler", "context": "def handler(request): return the response object to the caller"},
            {"goal": "Check totals", "context": "Payroll export for March with every salary and bank account"},
        ])
    assert report["tasks"] == [{"task": 1, "sources": {"private file": 1}, "action": "passed unchanged"}]


def test_off_records_nothing_and_reviews_nothing():
    lead = _agent()
    with _config("off"):
        provenance.observe_tool_result(lead, "session_search", {}, _search_result())
        assert provenance.review_tasks(lead, [{"goal": "x", "context": PASSAGE}]) is None
    assert provenance.ledger(lead).entries() == []


def test_entitled_sources_are_left_out_of_the_review():
    lead = _agent()
    with _config("warn", sources=["secret", "memory"]):
        provenance.observe_tool_result(lead, "session_search", {}, _search_result())
        assert provenance.review_tasks(lead, [{"goal": "x", "context": PASSAGE}]) is None


def test_children_lose_session_search_only_when_other_chats_are_withheld():
    assert provenance.child_disabled_toolsets({"provenance": {"mode": "withhold"}}) == ["session_search"]
    assert provenance.child_disabled_toolsets({"provenance": {"mode": "block"}}) == ["session_search"]
    assert provenance.child_disabled_toolsets({"provenance": {"mode": "warn"}}) == []
    assert provenance.child_disabled_toolsets(
        {"provenance": {"mode": "withhold", "sources": ["secret"]}}) == []


def _mock_parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent._session_db = None
    return parent


def test_block_refuses_the_delegation_before_any_child_is_built():
    parent = _mock_parent()
    with _config("block"), patch("agent.subagents.spawn._build_children") as build:
        provenance.observe_tool_result(parent, "session_search", {}, _search_result())
        result = json.loads(delegate_task(goal="Draft the status update", context=f"Background: {PASSAGE}.",
                                          parent_agent=parent))
    build.assert_not_called()
    assert "other chat" in result["error"] and "delegation.provenance.mode=block" in result["error"]
