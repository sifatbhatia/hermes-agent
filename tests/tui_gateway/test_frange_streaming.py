"""Tests for native Interfrange real-time event streaming (FanoutTransport, AguiTurnTranslator, PushHub)."""

from __future__ import annotations

import json
import time

from tui_gateway.frange.agui import AguiTurnTranslator
from tui_gateway.frange.push_sse import FrangePushHub
from tui_gateway.frange.state import (
    FrangeEventTransport,
    _on_frame_learn,
    get_fences,
    get_tool_result,
)
from tui_gateway.transport import FanoutTransport


def _rpc_event(
    event_type: str,
    session_id: str,
    payload: dict | None = None,
    *,
    admission_id: str = "adm-1",
    execution_generation: int | None = None,
    revision: int | None = None,
) -> dict:
    params: dict = {
        "type": event_type,
        "session_id": session_id,
        "admission_id": admission_id,
        "payload": payload or {},
    }
    if execution_generation is not None:
        params["execution_generation"] = execution_generation
    if revision is not None:
        params["revision"] = revision
    return {"jsonrpc": "2.0", "method": "event", "params": params}


def test_fanout_keeps_frange_transport_attached_across_many_frames() -> None:
    """FrangeEventTransport.write() must return True; otherwise FanoutTransport._drain prunes it on frame 1."""
    transport = FrangeEventTransport()
    seen: list[dict] = []
    off = transport.on_frame(seen.append)
    fanout = FanoutTransport(transport)
    try:
        for i in range(6):
            fanout.write(_rpc_event("message.delta", "s1", {"text": f"tok-{i} "}))
        deadline = time.time() + 3.0
        while len(seen) < 6 and time.time() < deadline:
            time.sleep(0.02)
        assert len(seen) == 6
        assert fanout.contains(transport)
    finally:
        off()


def test_translator_streams_reasoning_tools_steps_browser_subagents_and_text_from_jsonrpc_envelope(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    snap = tmp_path / "shot.jpg"
    snap.write_bytes(b"JPEG")
    tr = AguiTurnTranslator("sess-1", "adm-1", base_id="b1")
    all_events: list[dict] = []

    frames = [
        _rpc_event("agent.step", "sess-1", {"iteration": 1}),
        _rpc_event("status.update", "sess-1", {"kind": "status", "text": "Inspecting page"}),
        _rpc_event("reasoning.delta", "sess-1", {"text": "Let me check the site."}),
        # Different admission_id must be ignored
        _rpc_event("message.delta", "sess-1", {"text": "WRONG TURN"}, admission_id="adm-other"),
        _rpc_event("tool.start", "sess-1", {"tool_id": "t1", "name": "browser_exec", "args": {"code": "# Open docs\nnew_tab('https://example.com')"}}),
        _rpc_event("tool.complete", "sess-1", {
            "tool_id": "t1",
            "name": "browser_exec",
            "summary": "ok",
            "result": {"success": True, "output": "loaded", "live_browser": {"session_id": "sess-1", "url": "https://example.com", "title": "Example", "success": True, "snapshot_path": str(snap)}},
        }),
        _rpc_event("subagent.start", "sess-1", {"subagent_id": "sub-9", "goal": "Check logs"}),
        _rpc_event("subagent.complete", "sess-1", {"subagent_id": "sub-9", "status": "completed", "summary": "All clean"}),
        _rpc_event("clarify.request", "sess-1", {"prompt_id": "p-1", "question": "Proceed?"}, execution_generation=4),
        _rpc_event("clarify.settled", "sess-1", {"prompt_id": "p-1"}),
        _rpc_event("session.usage", "sess-1", {"usage": {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 800}}),
        _rpc_event("message.delta", "sess-1", {"text": "Done! "}),
        _rpc_event("message.delta", "sess-1", {"text": "Here is the answer."}),
        _rpc_event("message.complete", "sess-1", {"model": "gpt-6.2-sol", "provider": "openai-codex"}),
    ]

    done = False
    failed = None
    for f in frames:
        evs, is_done, err = tr.handle_frame(f)
        all_events.extend(evs)
        if is_done:
            done = True
            failed = err

    assert done is True
    assert failed is None
    types = [e["type"] for e in all_events]
    assert "STEP_STARTED" in types
    assert "STEP_FINISHED" in types
    assert "REASONING_MESSAGE_START" in types
    assert "REASONING_MESSAGE_CONTENT" in types
    assert "REASONING_MESSAGE_END" in types
    assert "TOOL_CALL_START" in types
    assert "TOOL_CALL_ARGS" in types
    assert "TOOL_CALL_END" in types
    assert "TOOL_CALL_RESULT" in types
    assert "TEXT_MESSAGE_START" in types
    assert "TEXT_MESSAGE_CONTENT" in types
    assert "TEXT_MESSAGE_END" in types

    # Text after tools must have advanced to a new segment (m1), never reusing m0
    text_starts = [e["messageId"] for e in all_events if e["type"] == "TEXT_MESSAGE_START"]
    assert text_starts == ["b1-m1"]
    text_body = "".join(e["delta"] for e in all_events if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert text_body == "Done! Here is the answer."
    assert "WRONG TURN" not in text_body

    # Live browser start + settled cards emitted
    browser_cards = [e for e in all_events if e["type"] == "ACTIVITY_SNAPSHOT" and e.get("activityType") == "hermes-browser-live"]
    assert len(browser_cards) == 2
    assert browser_cards[0]["content"]["active"] is True
    assert browser_cards[1]["content"]["active"] is False
    assert browser_cards[1]["content"]["url"] == "https://example.com"

    # Subagent + clarify prompt + status events emitted
    custom_names = [e["name"] for e in all_events if e["type"] == "CUSTOM"]
    assert "hermes.status" in custom_names
    assert "hermes.subagent" in custom_names
    assert "hermes.request.settled" in custom_names
    tool_names = [e["toolCallName"] for e in all_events if e["type"] == "TOOL_CALL_START"]
    assert "hermes_browser_exec" in tool_names
    assert "hermes_delegated_agent" in tool_names
    assert "hermes_prompt_clarify" in tool_names

    # Stored tool result & usage captured
    assert get_tool_result("sess-1", "t1") == "ok"
    assert tr.usage["input_tokens"] == 1000
    assert tr.model_name == "gpt-6.2-sol"


def test_translator_does_not_duplicate_text_before_ui_spec_fence() -> None:
    tr = AguiTurnTranslator("sess-ui", "adm-ui", base_id="u1")
    spec = json.dumps({"version": "1", "title": "Status", "root": "r", "elements": {"r": {"type": "Text", "props": {"text": "OK"}}}})
    deltas = [
        "Intro sentence.\n",
        "```ui-spec\n",
        spec + "\n",
        "```\n",
        "Outro sentence.",
    ]
    out: list[dict] = []
    for d in deltas:
        evs, _, _ = tr.handle_frame(_rpc_event("message.delta", "sess-ui", {"text": d}, admission_id="adm-ui"))
        out.extend(evs)
    evs, done, _ = tr.handle_frame(_rpc_event("message.complete", "sess-ui", {}, admission_id="adm-ui"))
    out.extend(evs)
    assert done is True

    text_chunks = [e["delta"] for e in out if e["type"] == "TEXT_MESSAGE_CONTENT"]
    joined = "".join(text_chunks)
    assert joined.count("Intro sentence.") == 1
    assert joined.count("Outro sentence.") == 1
    assert "ui-spec" not in joined
    cards = [e for e in out if e["type"] == "ACTIVITY_SNAPSHOT" and e.get("activityType") == "open-generative-ui"]
    assert len(cards) == 1


def test_on_frame_learn_unwraps_jsonrpc_fences() -> None:
    sid = "sess-fence-test"
    _on_frame_learn(_rpc_event("message.start", sid, {}, revision=7, execution_generation=3))
    assert get_fences(sid) == (7, 3)


def test_push_hub_accepts_dict_jsonrpc_global_events() -> None:
    hub = FrangePushHub()
    invalidated: list[str] = []
    hub.on_invalidate(invalidated.append)
    hub._handle_frame({"jsonrpc": "2.0", "method": "event", "params": {"type": "sessions.changed", "session_id": "", "payload": {}}})
    assert invalidated == ["sessions"]


def test_translator_emits_interim_assistant_commentary_between_tools() -> None:
    tr = AguiTurnTranslator("sess-int", "adm-int", base_id="i1")
    out: list[dict] = []
    for f in [
        _rpc_event("tool.start", "sess-int", {"tool_id": "t1", "name": "read_file", "args": {"path": "a.md"}}, admission_id="adm-int"),
        _rpc_event("tool.complete", "sess-int", {"tool_id": "t1", "name": "read_file", "summary": "ok"}, admission_id="adm-int"),
        _rpc_event("message.interim", "sess-int", {"text": "yes, he already has the repo.", "already_streamed": False}, admission_id="adm-int"),
        _rpc_event("tool.start", "sess-int", {"tool_id": "t2", "name": "patch", "args": {}}, admission_id="adm-int"),
        _rpc_event("tool.complete", "sess-int", {"tool_id": "t2", "name": "patch", "summary": "patched"}, admission_id="adm-int"),
        _rpc_event("message.delta", "sess-int", {"text": "fixed and pushed."}, admission_id="adm-int"),
        _rpc_event("message.complete", "sess-int", {}, admission_id="adm-int"),
    ]:
        evs, _, _ = tr.handle_frame(f)
        out.extend(evs)

    starts = [e["messageId"] for e in out if e["type"] == "TEXT_MESSAGE_START"]
    deltas = [e["delta"] for e in out if e["type"] == "TEXT_MESSAGE_CONTENT"]
    assert len(starts) == 2
    assert starts[0] != starts[1]
    assert "yes, he already has the repo." in deltas
    assert "fixed and pushed." in deltas


def test_history_cleans_timestamps_raw_image_paths_steers_machinery_and_preserves_reasoning() -> None:
    from tui_gateway.frange.routes_threads import to_agui_messages

    raw_user = (
        "[Thu 2026-12-10 12:37:01 PST] such a good touch\n\n"
        "[Image attached at: C:\\Users\\sifat\\AppData\\Local\\hermes\\cache\\documents\\native-inputs\\abc\\upload_qhgfwb_y.png]\n"
        "[screenshot]\n"
        "upload_qhgfwb_y.png\n\n"
        "[Companion app] You are chatting inside Interfrange."
    )
    steer_user = (
        "[OUT-OF-BAND USER MESSAGE — a direct message from the user]\n"
        "make sure not to install npm\n"
        "[/OUT-OF-BAND USER MESSAGE]"
    )
    rows = [
        {"row_id": 1, "role": "user", "text": raw_user, "timestamp": 100.0},
        {"row_id": 2, "role": "user", "text": steer_user, "display_kind": "steer", "timestamp": 101.0},
        {"row_id": 3, "role": "user", "text": "[IMPORTANT: Background process proc_1 completed normally (exit code 0)]\noutput...", "display_kind": "process_complete", "timestamp": 102.0},
        {"row_id": 4, "role": "assistant", "reasoning_content": "Thinking deeply about this", "text": "Done!", "timestamp": 103.0},
    ]
    msgs = to_agui_messages(rows, "sess-clean")
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "such a good touch\n\n[User attached image: upload_qhgfwb_y.png]"
    assert msgs[1]["role"] == "user"
    assert msgs[1]["content"] == "make sure not to install npm"
    assert msgs[2]["role"] == "system"
    assert msgs[2]["tone"] == "machinery"
    assert msgs[2]["summary"] == "Background process finished"
    assert msgs[3]["role"] == "reasoning"
    assert msgs[3]["content"] == "Thinking deeply about this"
    assert msgs[4]["role"] == "assistant"
    assert msgs[4]["content"] == "Done!"


def test_room_shaping_and_event_projection_matches_client_contract() -> None:
    from tui_gateway.frange.routes_rooms import project_presence, project_room_events, shape_room

    room = {
        "room_id": "room-1",
        "name": "Friends",
        "authority_gateway_id": "gw-1",
        "authority_epoch": 2,
        "revision": 3,
        "created_at": 1000,
        "updated_at": 1010,
        "latest_seq": 2,
        "members": [{"member_id": "chloe", "profile": "chloe", "handle": "chloe", "display_name": "Chloe"}],
    }
    driver = {"working": True, "blocked": False, "counts": {"running": 1}, "member_activity": [{"member_id": "chloe", "status": "running", "tool": "web_search"}]}
    shaped = shape_room(room, driver)
    assert shaped["roomId"] == "room-1"
    assert shaped["state"] == "running"
    assert shaped["members"][0]["displayName"] == "Chloe"

    events = [
        {"room_id": "room-1", "seq": 1, "event_id": "e1", "kind": "message.user", "created_at": 1001, "payload": {"thread_id": "room-1", "text": "hey all", "attachments": [{"attachment_id": "att1", "name": "pic.png", "mime": "image/png", "size": 42}]}},
        {"room_id": "room-1", "seq": 2, "event_id": "e2", "kind": "message.member", "created_at": 1002, "actor": {"kind": "member", "id": "chloe"}, "payload": {"member_id": "chloe", "thread_id": "room-1", "text": "heyyy", "round_index": 0}},
        {"room_id": "room-1", "seq": 3, "event_id": "e3", "kind": "turn.tools", "created_at": 1003, "payload": {"message_event_id": "e2", "tools": [{"name": "web_search", "status": "ok", "duration_s": 0.4}]}},
    ]
    rows = project_room_events(events, room)
    assert len(rows) == 2
    assert rows[0]["role"] == "user"
    assert rows[0]["attachments"][0]["mediaUrl"].startswith("frange-media:rm_")
    assert rows[1]["role"] == "assistant"
    assert rows[1]["speaker"]["displayName"] == "Chloe"
    assert rows[1]["toolRecords"] == [{"name": "web_search", "status": "ok", "duration_s": 0.4}]

    presence = project_presence(driver, room)
    assert len(presence) == 1
    assert "Chloe" in presence[0]["label"]


def test_thinking_delta_stays_separate_from_reasoning_content() -> None:
    tr = AguiTurnTranslator("sess-th", "adm-th", base_id="th1")
    out: list[dict] = []
    for f in [
        _rpc_event("thinking.delta", "sess-th", {"text": "(¬‿¬) brainstorming..."}, admission_id="adm-th"),
        _rpc_event("reasoning.delta", "sess-th", {"text": "Investigating skill and project"}, admission_id="adm-th"),
        _rpc_event("thinking.delta", "sess-th", {"text": "(ᵔ_ᵔ) reasoning..."}, admission_id="adm-th"),
        _rpc_event("message.delta", "sess-th", {"text": "All set."}, admission_id="adm-th"),
        _rpc_event("message.complete", "sess-th", {}, admission_id="adm-th"),
    ]:
        evs, _, _ = tr.handle_frame(f)
        out.extend(evs)

    thinking = [e["value"]["text"] for e in out if e["type"] == "CUSTOM" and e.get("name") == "hermes.thinking"]
    reasoning = "".join(e["delta"] for e in out if e["type"] == "REASONING_MESSAGE_CONTENT")
    assert thinking == ["(¬‿¬) brainstorming...", "(ᵔ_ᵔ) reasoning..."]
    assert reasoning == "Investigating skill and project"
    assert "brainstorming" not in reasoning


def test_kanban_and_provider_routes_reject_path_traversal() -> None:
    from starlette.testclient import TestClient
    from tui_gateway.frange.app import create_frange_app

    app, _hub = create_frange_app(runner=None, token="tok-sec", port=8787)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer tok-sec"}

    r_kb = client.get("/api/automation/kanban/tasks/..foo/t1", headers=hdr)
    assert r_kb.status_code == 400
    r_kb2 = client.get("/api/automation/kanban/tasks/..%2Fetc/t1", headers=hdr)
    assert r_kb2.status_code in (400, 404)
    r_prov = client.get("/api/providers/custom?profile=../default", headers=hdr)
    assert r_prov.status_code == 400
    r_fb = client.get("/api/providers/fallback?profile=../../secret", headers=hdr)
    assert r_fb.status_code == 400


