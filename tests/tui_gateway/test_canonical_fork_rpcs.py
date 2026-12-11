"""Behavior contracts for the fork-backlog canonical RPCs: ``kanban.*``, the expanded
``cron.manage`` (get/update/duplicate/run + profile scoping) and ``groups.react``.

Every test runs against a fully isolated temp HERMES_HOME: the kanban SQLite store, each
profile's cron ``jobs.json`` and the hosted-room store all resolve under ``tmp_path`` — nothing
here may touch the real ``~/.hermes``.
"""

from __future__ import annotations

import json

import pytest

import tui_gateway.server as srv
from tui_gateway import methods_groups


@pytest.fixture
def home(tmp_path, monkeypatch):
    class DurableRunStore:
        durable = True

    path = tmp_path / ".hermes"
    path.mkdir()
    (path / "profiles" / "ops").mkdir(parents=True)
    (path / "profiles" / "ops" / "config.yaml").write_text("{}\n")  # identity marker: local roster
    monkeypatch.setenv("HERMES_HOME", str(path))
    monkeypatch.setattr(srv, "_run_idempotency_store", DurableRunStore(), raising=False)
    methods_groups.stop_hosted_room_service(timeout=1.0)
    methods_groups.start_hosted_room_service()
    yield path
    methods_groups.stop_hosted_room_service(timeout=1.0)


def _result(envelope):
    assert "error" not in envelope, envelope
    return envelope["result"]


def _error(envelope):
    assert "error" in envelope, envelope
    return envelope["error"]


# ── kanban.* ──────────────────────────────────────────────────────────────────────────────────


def test_kanban_create_get_list_roundtrip(home):
    created = _result(srv._methods["kanban.create"](1, {
        "title": "Write the spec", "body": "full body text", "priority": 4, "assignee": "default",
    }))
    task_id = created["task_id"]
    assert created["board"] == "default"
    assert created["task"]["status"] in ("ready", "running")
    # Claim/run internals are dispatcher-owned and never cross the wire facade.
    for private in ("claim_lock", "claim_expires", "worker_pid", "current_run_id"):
        assert private not in created["task"]

    detail = _result(srv._methods["kanban.get"](2, {"task_id": task_id}))
    assert detail["task"]["body"] == "full body text"
    assert detail["task"]["priority"] == 4
    assert detail["parents"] == [] and detail["children"] == []
    assert detail["runs"] == [] and detail["comments"] == []

    listed = _result(srv._methods["kanban.list"](3, {}))
    assert listed["count"] == 1
    assert listed["tasks"][0]["id"] == task_id

    boards = _result(srv._methods["kanban.boards"](4, {}))
    default_board = next(b for b in boards["boards"] if b["slug"] == "default")
    assert default_board["is_current"] is True
    assert boards["current"] == "default"
    assert default_board["total"] == 1


def test_kanban_pipeline_enforces_dependency_invariants(home):
    created = _result(srv._methods["kanban.create"](1, {"tasks": [
        {"ref": "first", "title": "Step one"},
        {"ref": "second", "title": "Step two", "parents": ["first"]},
        {"ref": "third", "title": "Step three", "parents": ["second"]},
    ]}))
    ids = created["task_ids"]
    assert len(ids) == 3 and created["tasks"][1]["status"] == "todo"

    second = _result(srv._methods["kanban.get"](2, {"task_id": ids[1]}))
    assert second["parents"] == [ids[0]]  # the sibling ref resolved to the minted id
    first = _result(srv._methods["kanban.get"](3, {"task_id": ids[0]}))
    assert first["children"] == [ids[1]]
    # Kernel invariant: a task whose parent is not done stays `todo`, not `ready`.
    assert first["task"]["status"] == "ready"
    assert second["task"]["status"] == "todo"


def test_kanban_mutate_fenced_actions(home):
    task_id = _result(srv._methods["kanban.create"](1, {"title": "mutable"}))["task_id"]

    edited = _result(srv._methods["kanban.mutate"](2, {
        "task_id": task_id, "action": "edit", "title": "renamed", "priority": 7}))
    assert edited["success"] is True
    assert edited["task"]["title"] == "renamed" and edited["task"]["priority"] == 7

    commented = _result(srv._methods["kanban.mutate"](3, {
        "task_id": task_id, "action": "comment", "text": "looking into it"}))
    assert commented["success"] is True
    detail = _result(srv._methods["kanban.get"](4, {"task_id": task_id}))
    assert [c["body"] for c in detail["comments"]] == ["looking into it"]

    assigned = _result(srv._methods["kanban.mutate"](5, {
        "task_id": task_id, "action": "assign", "assignee": "ops"}))
    assert assigned["task"]["assignee"] == "ops"

    blocked = _result(srv._methods["kanban.mutate"](6, {
        "task_id": task_id, "action": "block", "kind": "needs_input", "reason": "waiting on specs"}))
    assert blocked["task"]["status"] == "blocked"
    unblocked = _result(srv._methods["kanban.mutate"](7, {"task_id": task_id, "action": "unblock"}))
    assert unblocked["task"]["status"] != "blocked"

    archived = _result(srv._methods["kanban.mutate"](8, {"task_id": task_id, "action": "archive"}))
    assert archived["task"]["status"] == "archived"
    # Archived tasks leave the default listing but remain reachable by id.
    assert _result(srv._methods["kanban.list"](9, {}))["count"] == 0
    assert _result(srv._methods["kanban.get"](10, {"task_id": task_id}))["task"]["id"] == task_id


def test_kanban_errors_are_fenced_and_typed(home):
    err = _error(srv._methods["kanban.get"](1, {"task_id": "t_missing"}))
    assert err["code"] == 4404
    err = _error(srv._methods["kanban.list"](2, {"board": "no-such-board"}))
    assert err["code"] == 4404 and "board" in err["message"]
    task_id = _result(srv._methods["kanban.create"](3, {"title": "x"}))["task_id"]
    # The fence: anything outside the action vocabulary is a client error, never a raw passthrough.
    err = _error(srv._methods["kanban.mutate"](4, {"task_id": task_id, "action": "run"}))
    assert err["code"] == 4400
    err = _error(srv._methods["kanban.mutate"](5, {"task_id": task_id, "action": "delete"})
    )
    assert err["code"] == 4400
    err = _error(srv._methods["kanban.create"](6, {"title": "  "}))
    assert err["code"] == 4400


# ── cron.manage ───────────────────────────────────────────────────────────────────────────────


def test_cron_get_returns_full_prompt(home):
    long_prompt = "x" * 400  # well beyond the 100-char list preview
    _result(srv._methods["cron.manage"](1, {
        "action": "add", "name": "briefing", "schedule": "30m", "prompt": long_prompt}))

    listed = _result(srv._methods["cron.manage"](2, {"action": "list"}))
    preview = listed["jobs"][0]["prompt_preview"]
    assert len(preview) < len(long_prompt)

    got = _result(srv._methods["cron.manage"](3, {"action": "get", "name": "briefing"}))
    assert got["success"] is True
    assert got["job"]["prompt"] == long_prompt  # the whole point of get: no truncation
    assert got["job"]["schedule"] == "every 30m"

    missing = _result(srv._methods["cron.manage"](4, {"action": "get", "name": "nope"}))
    assert missing["success"] is False and "not found" in missing["error"].lower()


def test_cron_update_and_duplicate(home):
    _result(srv._methods["cron.manage"](1, {
        "action": "add", "name": "original", "schedule": "30m", "prompt": "first prompt"}))

    updated = _result(srv._methods["cron.manage"](2, {
        "action": "update", "name": "original", "schedule": "2h", "prompt": "second prompt"}))
    assert updated["success"] is True
    assert updated["job"]["schedule"] == "every 120m"
    assert updated["job"]["prompt"] == "second prompt"

    dup = _result(srv._methods["cron.manage"](3, {
        "action": "duplicate", "name": "original", "new_name": "the-copy"}))
    assert dup["success"] is True
    assert dup["job"]["name"] == "the-copy"
    assert dup["job"]["schedule"] == "every 120m"
    assert dup["duplicated_from"]

    got = _result(srv._methods["cron.manage"](4, {"action": "get", "name": "the-copy"}))
    assert got["job"]["prompt"] == "second prompt"
    # The copy is its own job: an independent id and a fresh run state.
    original = _result(srv._methods["cron.manage"](5, {"action": "get", "name": "original"}))
    assert got["job"]["job_id"] != original["job"]["job_id"]

    listed = _result(srv._methods["cron.manage"](6, {"action": "list"}))
    assert len(listed["jobs"]) == 2


def test_cron_run_missing_job_is_a_clean_refusal(home):
    """``run`` is wired end-to-end; a missing job refuses without firing anything."""
    result = _result(srv._methods["cron.manage"](1, {"action": "run", "name": "ghost-job"}))
    assert result.get("success") is False
    assert "not found" in str(result.get("error") or "").lower() or "ghost" in str(result.get("error") or "").lower()


def test_cron_profile_scoping_reaches_the_profiles_own_store(home):
    """A host-scoped ``profile`` resolves THAT profile's cron store; ``scoped`` is the proof."""
    added = _result(srv._methods["cron.manage"](1, {
        "action": "add", "name": "ops-only", "schedule": "1h", "prompt": "ops prompt", "profile": "ops"}))
    assert added.get("success") is True

    scoped_list = _result(srv._methods["cron.manage"](2, {"action": "list", "profile": "ops"}))
    assert scoped_list.get("scoped") == "ops"
    assert [j["name"] for j in scoped_list["jobs"]] == ["ops-only"]

    scoped_get = _result(srv._methods["cron.manage"](3, {"action": "get", "name": "ops-only", "profile": "ops"}))
    assert scoped_get.get("scoped") == "ops"
    assert scoped_get["job"]["prompt"] == "ops prompt"

    # The launch profile's store is untouched by the scoped write.
    default_list = _result(srv._methods["cron.manage"](4, {"action": "list"}))
    assert all(j["name"] != "ops-only" for j in default_list["jobs"])

    # On-disk proof: the job lives in the secondary home's store, not the launch one's.
    ops_store = home / "profiles" / "ops" / "cron" / "jobs.json"
    assert ops_store.is_file()
    ops_jobs = json.loads(ops_store.read_text(encoding="utf-8"))
    rows = ops_jobs.get("jobs") if isinstance(ops_jobs, dict) else ops_jobs
    assert any(j.get("name") == "ops-only" for j in rows)


# ── groups.react ──────────────────────────────────────────────────────────────────────────────


def _create_room(room_id="room-react"):
    return _result(srv._methods["groups.create"](1, {
        "room_id": room_id,
        "name": "Reaction room",
        "members": [
            {"member_id": "default", "profile": "default", "handle": "hermes"},
            {"member_id": "ops", "profile": "ops", "handle": "ops"},
        ],
        "authority_gateway_id": "gateway-a",
    }))["room"]


def _send_message(room_id, event_id, text="hello"):
    return _result(srv._methods["groups.send"](2, {
        "room_id": room_id, "event_id": event_id,
        "payload": {"thread_id": room_id, "text": text},
    }))["event"]


def test_groups_react_append_retract_and_idempotency(home):
    room = _create_room()
    target = _send_message(room["room_id"], "msg-1")

    reacted = _result(srv._methods["groups.react"](3, {
        "room_id": room["room_id"], "target_event_id": target["event_id"], "emoji": "\U0001f44d"}))
    event = reacted["event"]
    assert event["kind"] == "message.reaction"
    assert event["payload"]["emoji"] == "\U0001f44d"
    assert event["payload"]["target_event_id"] == target["event_id"]
    assert event["actor"] == {"kind": "user", "id": "desktop"}  # server-owned, never client-picked
    assert reacted["retracted"] is False

    # A client-retried reaction (same idempotency key) returns the original event.
    first = _result(srv._methods["groups.react"](4, {
        "room_id": room["room_id"], "target_event_id": target["event_id"],
        "emoji": "\U0001f525", "event_id": "tap-1"}))
    retry = _result(srv._methods["groups.react"](5, {
        "room_id": room["room_id"], "target_event_id": target["event_id"],
        "emoji": "\U0001f525", "event_id": "tap-1"}))
    assert retry["event"]["event_id"] == first["event"]["event_id"]
    assert retry["event"]["seq"] == first["event"]["seq"]

    retracted = _result(srv._methods["groups.react"](6, {
        "room_id": room["room_id"], "target_event_id": target["event_id"], "emoji": ""}))
    assert retracted["retracted"] is True
    assert retracted["event"]["payload"]["emoji"] == ""

    # Re-reacting after a retraction is a NEW event — never an idempotent replay of the first
    # reaction, whose lower seq would lose to the retraction in the fold.
    again = _result(srv._methods["groups.react"](7, {
        "room_id": room["room_id"], "target_event_id": target["event_id"], "emoji": "\U0001f525"}))
    assert again["event"]["seq"] > retracted["event"]["seq"]


def test_groups_react_errors(home):
    room = _create_room("room-react-err")
    target = _send_message(room["room_id"], "msg-err")
    err = _error(srv._methods["groups.react"](3, {
        "room_id": room["room_id"], "target_event_id": "user:does-not-exist", "emoji": "\U0001f44d"}))
    assert err["code"] == 4127
    assert "not found" in err["message"]
    err = _error(srv._methods["groups.react"](4, {
        "room_id": "room-never-created", "target_event_id": target["event_id"], "emoji": "\U0001f44d"}))
    assert err["code"] in (4127, 5124)


def test_reactions_fold_latest_write_wins(home):
    from gateway.hosted_room_reactions import fold_reactions

    room = _create_room("room-fold")
    target = _send_message(room["room_id"], "msg-fold")

    def react(emoji, rid):
        return _result(srv._methods["groups.react"](rid, {
            "room_id": room["room_id"], "target_event_id": target["event_id"], "emoji": emoji}))

    react("\U0001f44d", 10)
    log = _result(srv._methods["groups.log"](11, {"room_id": room["room_id"], "since_seq": 0, "limit": 100}))
    folded = fold_reactions(log["events"])
    assert [r["emoji"] for r in folded[target["event_id"]]] == ["\U0001f44d"]

    react("", 12)  # retract
    log = _result(srv._methods["groups.log"](13, {"room_id": room["room_id"], "since_seq": 0, "limit": 100}))
    assert fold_reactions(log["events"]) == {}

    react("\U0001f389", 14)  # re-react after retracting
    log = _result(srv._methods["groups.log"](15, {"room_id": room["room_id"], "since_seq": 0, "limit": 100}))
    assert [r["emoji"] for r in fold_reactions(log["events"])[target["event_id"]]] == ["\U0001f389"]

    # A replacement emoji is the actor's one current reaction, not a second row.
    react("\U0001f680", 16)
    log = _result(srv._methods["groups.log"](17, {"room_id": room["room_id"], "since_seq": 0, "limit": 100}))
    assert [r["emoji"] for r in fold_reactions(log["events"])[target["event_id"]]] == ["\U0001f680"]


def test_room_transcript_projects_reactions_onto_rows(home):
    from tui_gateway.frange.routes_rooms import project_room_events

    room = _create_room("room-proj")
    target = _send_message(room["room_id"], "msg-proj", text="transcript me")
    _result(srv._methods["groups.react"](3, {
        "room_id": room["room_id"], "target_event_id": target["event_id"], "emoji": "\U0001f44d"}))

    log = _result(srv._methods["groups.log"](4, {"room_id": room["room_id"], "since_seq": 0, "limit": 100}))
    rows = project_room_events(log["events"], room)
    # No transcript row is emitted FOR the reaction event itself.
    assert not any(row.get("kind") == "message.reaction" for row in rows)
    user_rows = [row for row in rows if row.get("role") == "user"]
    assert len(user_rows) == 1
    reactions = user_rows[0].get("reactions")
    assert reactions and reactions[0]["emoji"] == "\U0001f44d"
    assert reactions[0]["actorKind"] == "user"
    assert reactions[0]["displayName"]

    # After a retraction the row renders bare again.
    _result(srv._methods["groups.react"](5, {
        "room_id": room["room_id"], "target_event_id": target["event_id"], "emoji": ""}))
    log = _result(srv._methods["groups.log"](6, {"room_id": room["room_id"], "since_seq": 0, "limit": 100}))
    rows = project_room_events(log["events"], room)
    user_rows = [row for row in rows if row.get("role") == "user"]
    assert not user_rows[0].get("reactions")


def test_reaction_events_survive_driver_log_replay(home):
    """``plan_next_task`` — the exact pure-fold replay the room driver runs — accepts a
    reaction-bearing log, and the reaction never becomes discussion input."""
    from gateway.hosted_room_discussion import plan_next_task

    room = _create_room("room-replay")
    target = _send_message(room["room_id"], "msg-replay")
    _result(srv._methods["groups.react"](3, {
        "room_id": room["room_id"], "target_event_id": target["event_id"], "emoji": "\U0001f44d"}))
    log = _result(srv._methods["groups.log"](4, {"room_id": room["room_id"], "since_seq": 0, "limit": 100}))
    assert any(e["kind"] == "message.reaction" for e in log["events"])

    state = _result(srv._methods["groups.state"](5, {"room_id": room["room_id"]}))
    # Must not raise DiscussionValidationError on the reaction event.
    decision = plan_next_task(state["room"], log["events"], local_profiles={"default", "ops"})
    assert decision is not None
    # The member prompt the planner derives quotes only message.user/member.content — a reaction
    # payload (target_event_id/emoji) never enters it.
    if getattr(decision, "task", None) is not None:
        prompt = str(getattr(decision.task, "prompt", "") or "")
        assert target["event_id"] not in prompt or "reaction" not in prompt.lower()
