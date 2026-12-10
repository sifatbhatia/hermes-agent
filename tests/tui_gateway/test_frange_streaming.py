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


def test_translator_streams_reasoning_tools_steps_browser_subagents_and_text_from_jsonrpc_envelope(tmp_path) -> None:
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
