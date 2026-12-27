"""Unit tests for native Interfrange companion gateway (tui_gateway/frange)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from starlette.testclient import TestClient

from tui_gateway.frange.app import create_frange_app
from tui_gateway.frange.presence import collect_bot_presence
from tui_gateway.frange.widgets import render_widget_card, split_cards_and_text


def test_turn_admission_and_recovery(tmp_path, monkeypatch):
    from tui_gateway.frange import agui, routes_threads, state

    monkeypatch.setenv("FRANGE_BRIDGE_DATA_DIR", str(tmp_path))
    registry = state.ThreadRegistry(tmp_path / "threads.json")
    registry.put({"threadId": "t", "sessionId": "s"})
    monkeypatch.setattr(state, "_REGISTRY", registry)
    transport = SimpleNamespace(on_frame=lambda callback: lambda: None)
    monkeypatch.setattr(agui, "get_transport", lambda: transport)
    submissions = []

    def find(**key):
        assert key["principal_id"] == "owner" and key["session_id"] == "s"
        if len(submissions) == 2:
            assert key["request_id"] == submissions[0]["submission_id"]
            return SimpleNamespace(admission_id="a")

    store = SimpleNamespace(admissions=SimpleNamespace(find=find))
    from threading import RLock
    from gateway.session_pending_controls import PendingControls

    controls = PendingControls(SimpleNamespace(lock=RLock()))
    for generation, prompt_id in [(9, "p"), (10, "next")]:
        controls.pending[prompt_id] = (None, {"kind": "approval", "prompt_id": prompt_id,
                                              "execution_generation": generation})
        controls.remote_responders[prompt_id] = lambda *_: None
    sessions = {"s": SimpleNamespace(controls=controls)}
    conn = SimpleNamespace(authority=SimpleNamespace(persistence=store, sessions=sessions), actor=SimpleNamespace(subject="owner"))
    monkeypatch.setattr(routes_threads, "ensure_authority_connection", lambda: (conn, transport))
    monkeypatch.setattr(agui, "ensure_authority_connection", lambda: (conn, transport))

    async def subscribe(*args, **kwargs):
        pass

    async def dispatch(method, params, **kwargs):
        assert params["session_id"] == "s"
        if method == "prompt.submit":
            submissions.append(params)
            if len(submissions) == 1:
                raise RuntimeError("rejected")
            return {"admission_id": "a", "status": "terminal"}
        assert method == "prompt.receipt" and params["admission_id"] == "a"
        return {"admission_id": "a", "status": "started", "execution_generation": 9}

    monkeypatch.setattr(agui, "ensure_subscribed", subscribe)
    monkeypatch.setattr(agui, "dispatch_rpc", dispatch)
    monkeypatch.setattr(routes_threads, "dispatch_rpc", dispatch)
    runner = SimpleNamespace(session_authority=SimpleNamespace(sessions={}), _profile_authorities={})
    app, _ = create_frange_app(runner=runner, token="tok", port=8788)
    body = {"threadId": "t", "runId": "r", "messages": [{"role": "user", "content": "hello"}]}
    with TestClient(app, headers={"Authorization": "Bearer tok"}) as client:
        rejected = client.post("/copilotkit", json=body).text
        assert "RUN_ERROR" in rejected and "RUN_STARTED" not in rejected
        accepted = client.post("/copilotkit", json=body).text
        assert "RUN_STARTED" in accepted and '"admissionId":"a"' in accepted
        assert len(submissions) == 2 and submissions[0] == submissions[1]
        replay = client.post("/copilotkit", json=body).text
        assert '"admissionId":"a"' in replay and "RUN_FINISHED" not in replay
        assert len(submissions) == 2
        status = client.post("/api/threads/open", json={
            "sessionId": "t", "statusOnly": True, "admissionId": "a",
        }).json()
        assert status["running"] and status["admissionId"] == "a"
        assert [p["prompt_id"] for p in status["prompts"]] == ["p"]
        assert controls.waiting_prompts(10)[0]["prompt_id"] == "next"


def test_recent_sessions_merge_live_picker_once(tmp_path, monkeypatch):
    monkeypatch.setenv("FRANGE_BRIDGE_DATA_DIR", str(tmp_path))
    calls = []

    async def dispatch(method, params):
        calls.append((method, params))
        if params.get("scope") == "stored":
            return {"sessions": [{"id": "s", "title": "Stored", "last_active_at": 1}]}
        return {"sessions": [{"id": "s", "running": True, "last_active_at": 5}]}

    monkeypatch.setattr("tui_gateway.frange.routes_core.dispatch_rpc", dispatch)
    runner = SimpleNamespace(session_authority=SimpleNamespace(sessions={}), _profile_authorities={})
    app, _ = create_frange_app(runner=runner, token="tok", port=8788)
    with TestClient(app, headers={"Authorization": "Bearer tok"}) as client:
        page = client.get("/api/sessions?limit=50").json()
        assert client.get("/api/sessions?limit=50").json() == page
    assert page["livePicker"] is True
    assert len(page["sessions"]) == 1
    row = page["sessions"][0]
    assert (row["title"], row["running"], row["last_active_at"]) == ("Stored", True, 5)
    assert len(calls) == 2
    assert ("session.list", {"limit": 200, "picker": True}) in calls


def test_collect_bot_presence_ranks_states_in_memory():
    auth_default = SimpleNamespace(
        profile_id="/home/hermes",
        sessions={"s1": SimpleNamespace(running=False, pending=[], pending_prompts=[])},
    )
    auth_devon = SimpleNamespace(
        profile_id="/home/hermes/profiles/devon",
        sessions={"s2": SimpleNamespace(running=True, pending=[], pending_prompts=[])},
    )
    auth_maya = SimpleNamespace(
        profile_id="/home/hermes/profiles/maya",
        sessions={"s3": SimpleNamespace(running=True, pending=[], pending_prompts=[{"id": "p1"}])},
    )
    runner = SimpleNamespace(
        session_authority=auth_default,
        _profile_authorities={"devon": auth_devon, "maya": auth_maya},
    )
    presence = collect_bot_presence(runner)
    assert presence["default"] == "idle"
    assert presence["devon"] == "working"
    assert presence["maya"] == "needsAnswer"


def test_widget_directive_and_fence_render_to_frange_cards(tmp_path: Path):
    widget_id = "w_test123456"
    sample = {
        "id": widget_id,
        "type": "metric",
        "revisions": [{
            "type": "metric",
            "v": 1,
            "id": widget_id,
            "title": "Jamie / website package",
            "items": [
                {"label": "Project fee", "value": {"value": 900, "format": "currency", "currency": "USD"}},
                {"label": "December start", "value": {"value": 637.5, "format": "currency", "currency": "USD"},
                 "delta": {"value": -0.2917, "good": "down", "period": "after credit"}},
            ],
        }],
    }
    (tmp_path / f"{widget_id}.json").write_text(json.dumps(sample), encoding="utf-8")

    # 1. Explicit ::widget{id="..."}
    pieces = split_cards_and_text(f'Here it is:\n\n::widget{{id="{widget_id}"}}\n\nDone.', widgets_dir=tmp_path)
    assert [p["kind"] for p in pieces] == ["text", "activity", "text"]
    assert pieces[1]["content"]["status"] == "ready"
    assert "Jamie / website package" in pieces[1]["content"]["html"]
    assert "$637.50" in pieces[1]["content"]["html"]

    # 2. Bare ::widget with fallback_widget_id
    pieces2 = split_cards_and_text("Look:\n::widget\nNice.", fallback_widget_id=widget_id, widgets_dir=tmp_path)
    assert [p["kind"] for p in pieces2] == ["text", "activity", "text"]
    assert "$900" in pieces2[1]["content"]["html"]

    # 3. Model puts widget JSON inside ```ui-spec
    fenced = '```ui-spec\n' + json.dumps(sample["revisions"][0]) + '\n```\n'
    pieces3 = split_cards_and_text(fenced, widgets_dir=tmp_path)
    assert len(pieces3) == 1 and pieces3[0]["kind"] == "activity"
    assert pieces3[0]["content"]["status"] == "ready"
    assert "Jamie / website package" in pieces3[0]["content"]["html"]

    # 4. Direct render_widget_card helper
    card = render_widget_card(sample)
    assert card["status"] == "ready"
    assert "--frange-bg" in card["css"]


def test_frange_app_auth_health_presence_and_copilotkit_info(tmp_path: Path, monkeypatch):
    from tui_gateway.frange import state

    registry = state.ThreadRegistry(tmp_path / "threads.json")
    registry.put({"threadId": "devon-thread", "sessionId": "s1", "profile": "devon"})
    monkeypatch.setattr(state, "_REGISTRY", registry)
    monkeypatch.setenv("FRANGE_BRIDGE_DATA_DIR", str(tmp_path))
    runner = SimpleNamespace(
        session_authority=SimpleNamespace(profile_id="/home/hermes", sessions={}),
        _profile_authorities={
            "devon": SimpleNamespace(
                profile_id="/home/hermes/profiles/devon",
                sessions={"s1": SimpleNamespace(running=True, pending=[], pending_prompts=[])},
            )
        },
    )
    app, hub = create_frange_app(runner=runner, token="secret-test-token", port=8788)
    client = TestClient(app)

    # /health is unauthenticated
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["native"] is True
    assert r_health.json()["push"] is True

    # Protected route requires bearer token
    assert client.get("/api/bots/presence").status_code == 401
    assert client.get("/api/bots/presence", headers={"Authorization": "Bearer wrong"}).status_code == 401

    headers = {"Authorization": "Bearer secret-test-token"}
    r_pres = client.get("/api/bots/presence", headers=headers)
    assert r_pres.status_code == 200
    assert r_pres.json()["presence"]["devon"] == "working"

    r_mach = client.get("/api/system/machines", headers=headers)
    assert r_mach.status_code == 200
    assert r_mach.json()["machines"][0]["native"] is True

    r_info = client.get("/copilotkit/info", headers=headers)
    assert r_info.status_code == 200
    assert r_info.json()["native"] is True

    r_threads = client.get("/api/threads", headers=headers)
    assert r_threads.status_code == 200
    assert any(t.get("profile") == "devon" and t.get("profileConnected") is True for t in r_threads.json()["threads"])
    hub.close()


def test_frange_media_routes_nonblocking_webp_dedup_range_and_uploads(tmp_path: Path, monkeypatch):
    import base64
    import threading
    from tui_gateway.frange import routes_media

    reg = routes_media.MediaRegistry(path=tmp_path / "media-registry.json")
    reg._cache_dir = tmp_path / "media-cache"
    monkeypatch.setattr(routes_media, "_MEDIA", reg)
    monkeypatch.setattr(routes_media, "is_allowed_media_path", lambda p: p.is_file())

    src = tmp_path / "sample.png"
    src.write_bytes(b"0123456789" * 20)
    entry = reg.register(str(src))
    assert entry is not None

    # Deduplicate concurrent lossless_webp transcodes for the same key
    calls = {"n": 0}
    gate = threading.Event()
    entered = threading.Event()

    def _fake_run(cmd, **_kw):
        calls["n"] += 1
        entered.set()
        gate.wait(timeout=3.0)
        Path(cmd[-1]).write_bytes(b"RIFFwebp")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(reg, "_resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(routes_media.subprocess, "run", _fake_run)

    results: list[Path | None] = []
    t1 = threading.Thread(target=lambda: results.append(reg.lossless_webp(src)))
    t2 = threading.Thread(target=lambda: results.append(reg.lossless_webp(src)))
    t1.start()
    assert entered.wait(timeout=2.0)
    t2.start()
    gate.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert calls["n"] == 1
    assert len(results) == 2 and results[0] == results[1] and results[0] is not None

    runner = SimpleNamespace(session_authority=SimpleNamespace(profile_id="/home/hermes", sessions={}), _profile_authorities={})
    app, hub = create_frange_app(runner=runner, token="tok", port=8788)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer tok"}

    # Range 206 + ETag 304 on /api/media/{id}
    r_range = client.get(f"/api/media/{entry['id']}", headers={**hdr, "Range": "bytes=0-9"})
    assert r_range.status_code == 206
    assert r_range.content == b"0123456789"
    etag = r_range.headers["etag"]
    r_304 = client.get(f"/api/media/{entry['id']}", headers={**hdr, "If-None-Match": etag})
    assert r_304.status_code == 304

    # /api/uploads stores and takes round-trip
    raw_up = b"hello upload bytes"
    r_up = client.post(
        "/api/uploads",
        headers=hdr,
        json={"name": "note.txt", "mimeType": "text/plain", "base64": base64.b64encode(raw_up).decode("ascii")},
    )
    assert r_up.status_code == 200
    uid = r_up.json()["id"]
    taken = routes_media.get_upload_store().take(uid)
    assert taken is not None and taken[0] == raw_up

    # Sidecar .meta.json handoff (for hermes-edge out-of-process uploads)
    import uuid as _uuid
    edge_uid = str(_uuid.uuid4())
    store = routes_media.get_upload_store()
    (store._dir / edge_uid).write_bytes(b"edge-bytes")
    (store._dir / f"{edge_uid}.meta.json").write_text(
        json.dumps({"name": "edge.bin", "mimeType": "application/octet-stream", "size": 10}),
        encoding="utf-8",
    )
    taken_edge = store.take(edge_uid)
    assert taken_edge is not None and taken_edge[0] == b"edge-bytes" and taken_edge[1]["name"] == "edge.bin"
    assert not (store._dir / f"{edge_uid}.meta.json").exists()

    # Phase 2 /api/internal/photon/inbound forwards to photon adapter._handle_event
    seen_events: list[dict] = []

    class _FakePhoton:
        async def _handle_event(self, ev):
            seen_events.append(ev)

    runner.adapters = {"photon": _FakePhoton()}
    r_ph = client.post("/api/internal/photon/inbound", headers=hdr, json={"event": {"id": "evt_edge_1", "type": "message.received"}})
    assert r_ph.status_code == 200 and r_ph.json()["ok"] is True
    assert len(seen_events) == 1 and seen_events[0]["id"] == "evt_edge_1"
    hub.close()



def test_media_registry_emits_full_metadata_urls(tmp_path: Path, monkeypatch):
    """frange-media: URLs must carry ?n=&t=&s= so clients render inline (regression: bare ids
    defaulted to application/octet-stream and every image/audio fell through to a file chip)."""
    from urllib.parse import parse_qs, urlparse
    from tui_gateway.frange import routes_media

    reg = routes_media.MediaRegistry(path=tmp_path / "media-registry.json")
    monkeypatch.setattr(routes_media, "is_allowed_media_path", lambda p: p.is_file())

    cases = {
        "photo.png": ("image/png", "image"),
        "voice.m4a": ("audio/mp4", "audio"),
        "clip.mov": ("video/quicktime", "file"),
        "spec.pdf": ("application/pdf", "file"),
        "report.docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "file"),
        "archive.zip": ("application/zip", "file"),
    }
    for fname, (expected_mime, expected_kind) in cases.items():
        f = tmp_path / fname
        f.write_bytes(b"x" * 100)
        entry = reg.register(str(f))
        assert entry is not None, fname
        assert entry["kind"] == expected_kind, fname
        url = entry["frangeUrl"]
        assert url.startswith("frange-media:"), url
        qs = parse_qs(urlparse(url.replace("frange-media:", "https://x/")).query)
        assert qs.get("t", [None])[0] == expected_mime, (fname, url)
        assert qs.get("n", [None])[0] == fname, (fname, url)
        assert qs.get("s", [None])[0] == "100", (fname, url)


def test_rewrite_agent_media_links_carry_metadata(tmp_path: Path, monkeypatch):
    from tui_gateway.frange import routes_media

    reg = routes_media.MediaRegistry(path=tmp_path / "media-registry.json")
    monkeypatch.setattr(routes_media, "_MEDIA", reg)
    monkeypatch.setattr(routes_media, "is_allowed_media_path", lambda p: p.is_file())

    img = tmp_path / "out.png"
    img.write_bytes(b"png-bytes")
    out = routes_media.rewrite_agent_media(f"Here you go:\nMEDIA:{img}\n")
    assert f"![out.png](frange-media:" in out
    assert "t=image" in out and "n=out.png" in out and "s=" in out

    doc = tmp_path / "notes.pdf"
    doc.write_bytes(b"pdf-bytes")
    out2 = routes_media.rewrite_agent_media(f"MEDIA:{doc}\n")
    assert "[notes.pdf](frange-media:" in out2 and "t=application" in out2


def test_clean_user_message_projects_sent_media_markdown(tmp_path: Path, monkeypatch):
    """Sent attachments must surface as frange-media markdown in user messages (both directions)."""
    from tui_gateway.frange import routes_media, routes_threads

    reg = routes_media.MediaRegistry(path=tmp_path / "media-registry.json")
    monkeypatch.setattr(routes_media, "_MEDIA", reg)
    monkeypatch.setattr(routes_media, "is_allowed_media_path", lambda p: p.is_file())

    img = tmp_path / "shot.png"
    img.write_bytes(b"img")
    pdf = tmp_path / "contract.pdf"
    pdf.write_bytes(b"pdf")

    # [Image attached at: <path>]
    out = routes_threads._clean_user_message(f"look at this\n[Image attached at: {img}]\n[screenshot]")
    assert "![shot.png](frange-media:" in out, out
    assert "[screenshot]" not in out and "Image attached at" not in out

    # [User attached image: x] (saved at <path>)
    out2 = routes_threads._clean_user_message(f"[User attached image: shot.png] (saved at {img})")
    assert "![shot.png](frange-media:" in out2, out2

    # Standalone @file: ref
    out3 = routes_threads._clean_user_message(f"review please\n@file:{pdf}")
    assert "[contract.pdf](frange-media:" in out3, out3

    # Attached Context block: refs extracted, content dump dropped
    ctx = f"hi\n\n--- Attached Context ---\n@file:{pdf} (123 tokens)\n<full file contents dumped here>\nmore junk"
    out4 = routes_threads._clean_user_message(ctx)
    assert "[contract.pdf](frange-media:" in out4, out4
    assert "full file contents" not in out4 and "Attached Context" not in out4

    # Missing file falls back to plain chip text, no frange-media link
    gone = str(tmp_path / "gone.png")
    out5 = routes_threads._clean_user_message(f"[User attached image: gone.png] (saved at {gone})")
    assert "frange-media:" not in out5
    assert "[User attached image: gone.png]" in out5


def test_clean_user_message_dedupes_double_stored_attachments(tmp_path: Path, monkeypatch):
    """Hermes stores one attachment as two markers (cache/images + native-inputs copies);
    the projection must emit the media line once, not twice."""
    from tui_gateway.frange import routes_media, routes_threads

    reg = routes_media.MediaRegistry(path=tmp_path / "media-registry.json")
    monkeypatch.setattr(routes_media, "_MEDIA", reg)
    monkeypatch.setattr(routes_media, "is_allowed_media_path", lambda p: p.is_file())

    img_a = tmp_path / "images" / "upload_x.png"
    img_b = tmp_path / "native-inputs" / "upload_x.png"
    img_a.parent.mkdir()
    img_b.parent.mkdir()
    img_a.write_bytes(b"same-bytes")
    img_b.write_bytes(b"same-bytes")

    text = f"what are these?\n\n[User attached image: upload_x.png] (saved at {img_a})\n\n[Image attached at: {img_b}]"
    out = routes_threads._clean_user_message(text)
    assert out.count("frange-media:") == 1, out


def test_paged_history_stops_at_compaction_and_keeps_tool_results(monkeypatch):
    from tui_gateway.frange import routes_threads as threads

    async def dispatch(method, params, profile):
        assert method == "session.transcript"
        assert params["limit"] == 60 and params["order"] == "latest"
        if params.get("cursor") == "older":
            return {"rows": [{"row_kind": "compaction"}, {"role": "user", "text": "old"}], "next_cursor": "past"}
        return {"rows": [{"role": "tool", "tool_call_id": "call", "text": "result"}], "next_cursor": "older"}

    monkeypatch.setattr(threads, "dispatch_rpc", dispatch)
    rows, cursor, _ = asyncio.run(threads._history_page("s", None, 60))
    call, result = threads.to_agui_messages(rows, "s")
    assert result["toolCallId"] == call["toolCalls"][0]["id"] == "call"
    older, cursor, _ = asyncio.run(threads._history_page("s", None, 60, cursor))
    assert cursor is None and older == [{"role": "user", "text": "old"}]


def test_paged_tool_results_survive_repeated_provider_ids(monkeypatch):
    from tui_gateway.frange import routes_threads as threads

    cache = {}
    monkeypatch.setattr(threads, "store_tool_results", lambda sid, mapping: cache.update(mapping))
    for text in ["new" * 400, "old" * 400]:
        row = threads._paged_row({"role": "tool", "tool_call_id": "repeat", "text": text})
        call, result = threads.to_agui_messages([row], "s", lazy_tools=True)
        assert result["toolCallId"] == call["toolCalls"][0]["id"]
    assert list(cache.values()) == ["new" * 400, "old" * 400]


def test_paged_widget_uses_prior_tool_only_in_same_turn(monkeypatch):
    from tui_gateway.frange import routes_threads as threads

    older = [{"role": "tool", "name": "widget", "text": "w_test123456"}]

    async def dispatch(method, params, profile):
        assert params["cursor"] == "older" and not params["inline_images"]
        return {"rows": older}

    monkeypatch.setattr(threads, "dispatch_rpc", dispatch)
    rows = [{"role": "assistant", "text": "::widget"}]
    assert asyncio.run(threads._preceding_widget("s", None, rows, "older")) == "w_test123456"
    older.append({"role": "user", "text": "next turn"})
    assert asyncio.run(threads._preceding_widget("s", None, rows, "older")) is None
