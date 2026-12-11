"""Unit tests for native Photon 2.0 (Beta) adapter (REST v1 + Socket.IO, full iMessage OpenAPI contract)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from gateway.config import PlatformConfig
from gateway.platforms.event import MessageType
from plugins.platforms.photon import adapter as photon_adapter
from plugins.platforms.photon import v2_adapter


class _FakeResp:
    def __init__(self, status_code: int = 202, data: Any = None, content: bytes = b"", headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.content = content
        self.headers = headers or {"x-request-id": "req-test"}
        self.text = json.dumps(self._data) if isinstance(self._data, dict) else ""

    def json(self) -> Any:
        return self._data


class _FakeHttp:
    def __init__(self, responder):
        self.is_closed = False
        self.calls: list[dict[str, Any]] = []
        self._responder = responder

    async def get(self, url, *, headers=None, params=None, follow_redirects=True):
        call = {"method": "GET", "url": url, "headers": headers, "params": params}
        self.calls.append(call)
        return self._responder(call)

    async def post(self, url, *, headers=None, params=None, json=None, content=None):
        call = {"method": "POST", "url": url, "headers": headers, "params": params, "json": json, "content": content}
        self.calls.append(call)
        return self._responder(call)

    async def aclose(self):
        self.is_closed = True


def test_is_photon_v2_detection_and_factory_routing(monkeypatch) -> None:
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_01m9hskfzpexzvk7n0px6gqp83")
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_test_secret")
    monkeypatch.delenv("PHOTON_PROJECT_SECRET", raising=False)

    assert v2_adapter.is_photon_v2() is True
    assert photon_adapter.validate_config(PlatformConfig(enabled=True)) is True
    assert photon_adapter._env_enablement()["project_id"] == "pho_prj_01m9hskfzpexzvk7n0px6gqp83"
    assert isinstance(photon_adapter._build_adapter(PlatformConfig(enabled=True)), v2_adapter.PhotonV2Adapter)

    # Photon 1.0 keeps using the v1 sidecar adapter
    monkeypatch.setenv("PHOTON_PROJECT_ID", "bb5bd277-ffcd-4634-aa84-ad5b91f556a2")
    monkeypatch.setenv("PHOTON_PROJECT_SECRET", "legacy-secret")
    monkeypatch.delenv("PHOTON_API_KEY", raising=False)
    assert v2_adapter.is_photon_v2() is False
    assert isinstance(photon_adapter._build_adapter(PlatformConfig(enabled=True)), photon_adapter.PhotonAdapter)


def test_multipart_related_attachment_encoding() -> None:
    payload = b"\x89PNG\r\n\x1a\nhello"
    body, ctype = v2_adapter._build_multipart_related(payload, content_type="image/png", filename="snap.png")
    assert ctype.startswith("multipart/related; boundary=photon-part-")
    boundary = ctype.split("boundary=")[1].encode()
    parts = body.split(b"--" + boundary)
    assert len(parts) == 4
    meta = json.loads(parts[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n").decode("utf-8"))
    assert meta == {"contentType": "image/png", "sizeBytes": len(payload), "filename": "snap.png"}
    assert parts[2].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n") == payload


def test_v2_dm_flat_replies_typing_read_receipts_voice_and_attachments(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("plugins.platforms.photon.v2_adapter.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_01m9hskfzpexzvk7n0px6gqp83")
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_test_key")
    monkeypatch.setenv("PHOTON_ALLOWED_USERS", "+14072057374")
    monkeypatch.setenv("PHOTON_READ_RECEIPTS", "true")

    ad = v2_adapter.PhotonV2Adapter(PlatformConfig(enabled=True))
    received: list[Any] = []

    async def _capture(ev):
        received.append(ev)

    ad.set_message_handler(_capture)

    def _respond(call: dict[str, Any]) -> _FakeResp:
        url = call["url"]
        if url.endswith("/attachments"):
            return _FakeResp(201, {"id": "pho_att_uploaded_1"})
        if url.endswith("/read"):
            return _FakeResp(202, {})
        if "/messages/pho_msg_parent" in url:
            return _FakeResp(200, {"id": "pho_msg_parent", "content": {"type": "text", "format": "plain", "text": "Earlier message"}})
        if url.endswith("/attachments/pho_att_in1"):
            return _FakeResp(200, {"id": "pho_att_in1", "filename": "voice.m4a", "contentType": "audio/mp4"})
        if url.endswith("/attachments/pho_att_in1/content"):
            return _FakeResp(200, content=b"FAKEAUDIO", headers={"content-type": "audio/mp4"})
        return _FakeResp(202, {"id": "pho_msg_out_1", "status": "accepted"})

    fake_http = _FakeHttp(_respond)
    ad._http = fake_http  # type: ignore[assignment]

    # 1. Inbound swipe-to-reply voice + text group bubble -> resolves parent text, caches voice, marks space read with ?actorId=
    async def _run_inbound():
        ev = {
            "id": "evt_1",
            "type": "message.received",
            "data": {
                "object": {
                    "id": "pho_msg_1",
                    "status": "received",
                    "platform": "imessage",
                    "parentMessageId": "pho_msg_parent",
                    "createdAt": "2026-12-10T21:40:00Z",
                    "sentBy": {"id": "pho_usr_human", "kind": "human", "handle": "+14072057374", "firstName": "Sifat"},
                    "receivedBy": {"id": "pho_usr_agent", "kind": "agent", "handle": "+16283166196"},
                    "space": {"id": "pho_spc_1", "kind": "direct", "platform": "imessage"},
                    "content": {
                        "type": "group",
                        "parts": [
                            {"type": "text", "format": "plain", "text": "listen to this"},
                            {"type": "voice", "attachmentId": "pho_att_in1"},
                        ],
                    },
                }
            },
        }
        await ad._handle_event(ev)
        await asyncio.sleep(0.05)  # allow async read-receipt task to execute

    asyncio.run(_run_inbound())
    assert len(received) == 1
    assert received[0].text == "listen to this"
    assert received[0].message_type == MessageType.VOICE
    assert received[0].reply_to_text == "Earlier message"
    assert len(received[0].media_urls) == 1 and Path(received[0].media_urls[0]).is_file()

    # Verify exact OpenAPI read receipt call: POST .../spaces/pho_spc_1/read?actorId=pho_usr_agent (no JSON body)
    read_calls = [c for c in fake_http.calls if c["url"].endswith("/spaces/pho_spc_1/read")]
    assert len(read_calls) == 1
    assert read_calls[0]["params"] == {"actorId": "pho_usr_agent"}
    assert read_calls[0]["json"] is None

    # 2. Live typing indicator via SendTypingContent (active: true, then stop active: false)
    asyncio.run(ad.send_typing("pho_spc_1"))
    asyncio.run(ad.stop_typing("pho_spc_1"))
    typing_calls = [c for c in fake_http.calls if (c.get("json") or {}).get("content", {}).get("type") == "typing"]
    assert [c["json"]["content"]["active"] for c in typing_calls] == [True, False]

    # 3. Flat DM text reply (no parentMessageId sub-thread arrow)
    res = asyncio.run(ad.send("pho_spc_1", "**Hello** Sifat!", reply_to="pho_msg_1"))
    assert res.success is True
    text_call = [c for c in fake_http.calls if (c.get("json") or {}).get("content", {}).get("type") == "text"][-1]
    assert "parentMessageId" not in text_call["json"]
    assert text_call["json"]["content"] == {"type": "text", "format": "plain", "text": "Hello Sifat!"}

    # 4. Native outbound voice note (type: "voice")
    audio_file = tmp_path / "reply.m4a"
    audio_file.write_bytes(b"M4ADATA")
    vres = asyncio.run(ad.send_voice("pho_spc_1", str(audio_file)))
    assert vres.success is True
    voice_call = [c for c in fake_http.calls if (c.get("json") or {}).get("content", {}).get("type") == "voice"][-1]
    assert voice_call["json"]["content"] == {"type": "voice", "attachmentId": "pho_att_uploaded_1"}

    # 5. Reaction (forces parentMessageId even in DM)
    rres = asyncio.run(ad.send_reaction("pho_spc_1", "pho_msg_1", "❤️"))
    assert rres.success is True
    react_call = [c for c in fake_http.calls if (c.get("json") or {}).get("content", {}).get("type") == "reaction"][-1]
    assert react_call["json"]["parentMessageId"] == "pho_msg_1"
    assert react_call["json"]["content"] == {"type": "reaction", "reaction": "❤️"}


def test_photon_env_keys_never_inherit_into_bot_profiles() -> None:
    from hermes_cli.profile_inherit import is_inheritable_env_key

    for key in ("PHOTON_PROJECT_ID", "PHOTON_API_KEY", "PHOTON_PROJECT_SECRET", "PHOTON_AGENT_HANDLE", "SPECTRUM_PROJECT_ID"):
        assert is_inheritable_env_key(key) is False
    assert is_inheritable_env_key("OPENROUTER_API_KEY") is True


def test_v2_clarify_session_key_fallback_and_poll_vote_resolution(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("plugins.platforms.photon.v2_adapter.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_01m9hskfzpexzvk7n0px6gqp83")
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_test_key")

    ad = v2_adapter.PhotonV2Adapter(PlatformConfig(enabled=True))
    ad._space_senders["pho_spc_1"] = "pho_usr_agent"
    received: list[Any] = []
    awaited: list[str] = []

    async def _capture(ev):
        received.append(ev)

    ad.set_message_handler(_capture)
    monkeypatch.setattr("approval.clarify_gateway.mark_awaiting_text", lambda cid: awaited.append(cid))

    poll_fail = {"flag": True}

    def _respond(call: dict[str, Any]) -> _FakeResp:
        body = call.get("json") or {}
        if body.get("content", {}).get("type") == "poll":
            if poll_fail["flag"]:
                return _FakeResp(422, {"code": "UNSUPPORTED_CONTENT", "detail": "polls unsupported on Beta"})
            return _FakeResp(202, {"id": "pho_msg_poll_1"})
        return _FakeResp(202, {"id": "pho_msg_txt_1"})

    fake_http = _FakeHttp(_respond)
    ad._http = fake_http  # type: ignore[assignment]

    # 1. Poll fails -> must accept session_key, mark_awaiting_text, and fall back to numbered text
    res = asyncio.run(
        ad.send_clarify("pho_spc_1", "Pick one?", ["Alpha", "Beta"], "clr_1", session_key="agent:main:photon:dm:pho_spc_1")
    )
    assert res.success is True
    assert "clr_1" in awaited
    txt_calls = [c for c in fake_http.calls if (c.get("json") or {}).get("content", {}).get("type") == "text"]
    assert len(txt_calls) == 1
    assert "Alpha" in txt_calls[0]["json"]["content"]["text"]

    # 2. Poll succeeds -> caches options so inbound poll.vote resolves to choice text
    poll_fail["flag"] = False
    res2 = asyncio.run(
        ad.send_clarify("pho_spc_1", "Pick again?", ["Red", "Blue"], "clr_2", session_key="agent:main:photon:dm:pho_spc_1")
    )
    assert res2.success is True
    assert "clr_2" in awaited

    vote_ev = {
        "id": "evt_vote_1",
        "type": "message.received",
        "data": {
            "object": {
                "id": "pho_msg_vote_1",
                "status": "received",
                "parentMessageId": "pho_msg_poll_1",
                "sentBy": {"id": "pho_usr_human", "kind": "human", "handle": "+14072057374"},
                "receivedBy": {"id": "pho_usr_agent", "kind": "agent", "handle": "+16283166196"},
                "space": {"id": "pho_spc_1", "kind": "direct"},
                "content": {"type": "poll.vote", "optionIds": ["opt_2"]},
            }
        },
    }
    asyncio.run(ad._handle_event(vote_ev))
    assert len(received) == 1
    assert received[0].text == "Blue"


def test_v2_inbound_reactions_and_richlink_suppression(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("plugins.platforms.photon.v2_adapter.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_01m9hskfzpexzvk7n0px6gqp83")
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_test_key")

    ad = v2_adapter.PhotonV2Adapter(PlatformConfig(enabled=True))
    received: list[Any] = []
    hook_events: list[dict[str, Any]] = []

    async def _capture(ev):
        received.append(ev)

    async def _capture_hook(ctx):
        hook_events.append(ctx)

    ad.set_message_handler(_capture)
    ad.set_reaction_handler(_capture_hook)
    ad._remember_sent_id("pho_msg_ours")
    ad._cache_msg_text("pho_msg_ours", "Our prior reply")

    def _respond(call: dict[str, Any]) -> _FakeResp:
        url = call["url"]
        if url.endswith("/attachments/pho_att_preview"):
            return _FakeResp(200, {"id": "pho_att_preview", "filename": "preview.pluginPayloadAttachment", "contentType": "image/png"})
        return _FakeResp(202, {})

    ad._http = _FakeHttp(_respond)  # type: ignore[assignment]

    def _mk(mid: str, content: dict[str, Any], parent: str | None = None) -> dict[str, Any]:
        obj: dict[str, Any] = {
            "id": mid,
            "status": "received",
            "sentBy": {"id": "pho_usr_h", "kind": "human", "handle": "+14072057374"},
            "receivedBy": {"id": "pho_usr_a", "kind": "agent", "handle": "+16283166196"},
            "space": {"id": "pho_spc_1", "kind": "direct"},
            "content": content,
        }
        if parent:
            obj["parentMessageId"] = parent
        return {"id": f"evt_{mid}", "type": "message.received", "data": {"object": obj}}

    # Reaction to someone else's message -> fires hook, does NOT trigger LLM turn
    asyncio.run(ad._handle_event(_mk("pho_m_r1", {"type": "reaction", "reaction": "😂"}, parent="pho_msg_other")))
    assert len(hook_events) == 1 and hook_events[0]["event_name"] == "reaction:added"
    assert len(received) == 0

    # Reaction to OUR sent message -> fires hook AND forwards with reply_to_is_own_message=True
    asyncio.run(ad._handle_event(_mk("pho_m_r2", {"type": "reaction", "reaction": "❤️"}, parent="pho_msg_ours")))
    assert len(hook_events) == 2
    assert len(received) == 1
    assert received[0].text == "reaction:added:❤️"
    assert received[0].reply_to_is_own_message is True
    assert received[0].reply_to_text == "Our prior reply"

    # URL message followed by .pluginPayloadAttachment preview -> preview suppressed
    asyncio.run(ad._handle_event(_mk("pho_m_u1", {"type": "text", "format": "plain", "text": "check https://example.com"})))
    asyncio.run(ad._handle_event(_mk("pho_m_u2", {"type": "attachment", "attachmentId": "pho_att_preview"})))
    assert len(received) == 2  # reaction + URL text; preview dropped


def test_v2_standalone_send_accepts_media_tuples_and_target_ref_syntax(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("plugins.platforms.photon.v2_adapter.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_01m9hskfzpexzvk7n0px6gqp83")
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_test_key")

    v2_adapter._save_space_meta({"pho_spc_11319d7rmaha2a06gzw2vv52va": "pho_usr_agent"}, {"pho_spc_11319d7rmaha2a06gzw2vv52va": "direct"})
    note = tmp_path / "brief.m4a"
    note.write_bytes(b"AUDIO")
    secret = tmp_path / ".env"
    secret.write_text("SECRET=1", encoding="utf-8")

    fake_http = _FakeHttp(
        lambda c: _FakeResp(201, {"id": "pho_att_1"}) if c["url"].endswith("/attachments") else _FakeResp(202, {"id": "pho_msg_1"})
    )

    async def _ensure_fake(self):
        return fake_http

    monkeypatch.setattr(v2_adapter.PhotonV2Adapter, "_ensure_http", _ensure_fake)
    res = asyncio.run(
        v2_adapter.standalone_send_v2(
            PlatformConfig(enabled=True),
            "pho_spc_11319d7rmaha2a06gzw2vv52va",
            "Morning brief",
            media_files=[(str(note), True), (str(secret), False)],
        )
    )
    assert res["success"] is True
    # Only brief.m4a uploaded as voice; .env was refused by validate_media_delivery_path
    uploads = [c for c in fake_http.calls if c["url"].endswith("/attachments")]
    assert len(uploads) == 1
    voice_msgs = [c for c in fake_http.calls if (c.get("json") or {}).get("content", {}).get("type") == "voice"]
    assert len(voice_msgs) == 1

    # pho_spc_... target syntax passes validation
    assert photon_adapter._SEND_DM_GUID_RE.match("pho_spc_11319d7rmaha2a06gzw2vv52va") is not None
    assert photon_adapter._SEND_DM_GUID_RE.match("any;-;+14072057374") is not None

