"""Unit tests for native Photon 2.0 (Beta) adapter (REST + Socket.IO, zero Node sidecar)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.photon import adapter as photon_adapter
from plugins.platforms.photon import v2_adapter


def test_is_photon_v2_detection_and_factory_routing(monkeypatch) -> None:
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_01m9hskfzpexzvk7n0px6gqp83")
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_test_secret")
    monkeypatch.delenv("PHOTON_PROJECT_SECRET", raising=False)

    assert v2_adapter.is_photon_v2() is True
    assert photon_adapter.validate_config(PlatformConfig(enabled=True)) is True
    assert photon_adapter._env_enablement()["project_id"] == "pho_prj_01m9hskfzpexzvk7n0px6gqp83"
    assert isinstance(photon_adapter._build_adapter(PlatformConfig(enabled=True)), v2_adapter.PhotonV2Adapter)

    # Photon 1.0 (non-pho_prj_ id + project_secret) keeps using the v1 adapter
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
    assert len(parts) == 4  # preamble, json meta, binary payload, epilogue
    meta_part = parts[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
    meta = json.loads(meta_part.decode("utf-8"))
    assert meta == {"contentType": "image/png", "sizeBytes": len(payload), "filename": "snap.png"}
    bin_part = parts[2].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
    assert bin_part == payload


def test_v2_inbound_message_filters_and_dispatches_and_replies(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("plugins.platforms.photon.v2_adapter.get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_01m9hskfzpexzvk7n0px6gqp83")
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_test_key")
    monkeypatch.setenv("PHOTON_ALLOWED_USERS", "+14155551234")
    monkeypatch.setenv("PHOTON_READ_RECEIPTS", "false")

    ad = v2_adapter.PhotonV2Adapter(PlatformConfig(enabled=True))
    received: list[Any] = []

    async def _capture(ev):
        received.append(ev)

    ad.set_message_handler(_capture)

    # 1. Human inbound message -> accepted, remembers space->senderId
    inbound = {
        "id": "evt_1",
        "type": "message.received",
        "data": {
            "object": {
                "id": "pho_msg_1",
                "status": "received",
                "platform": "imessage",
                "createdAt": "2026-12-10T21:40:00Z",
                "sentBy": {"id": "pho_usr_human", "kind": "human", "handle": "+14155551234", "firstName": "Sifat"},
                "receivedBy": {"id": "pho_usr_agent", "kind": "agent", "handle": "+16283167665"},
                "space": {"id": "pho_spc_1", "kind": "direct", "platform": "imessage"},
                "content": {"type": "text", "format": "plain", "text": "hey hermes"},
            }
        },
    }
    asyncio.run(ad._handle_event(inbound))
    assert len(received) == 1
    assert received[0].text == "hey hermes"
    assert received[0].source.chat_id == "pho_spc_1"
    assert received[0].source.user_id == "+14155551234"
    assert ad._space_senders["pho_spc_1"] == "pho_usr_agent"

    # 2. Duplicate message id -> ignored
    asyncio.run(ad._handle_event(inbound))
    assert len(received) == 1

    # 3. Unauthorized sender -> ignored
    unauth = json.loads(json.dumps(inbound))
    unauth["id"] = "evt_2"
    unauth["data"]["object"]["id"] = "pho_msg_2"
    unauth["data"]["object"]["sentBy"]["handle"] = "+19995550000"
    asyncio.run(ad._handle_event(unauth))
    assert len(received) == 1

    # 4. Agent self-message -> ignored
    self_msg = json.loads(json.dumps(inbound))
    self_msg["id"] = "evt_3"
    self_msg["data"]["object"]["id"] = "pho_msg_3"
    self_msg["data"]["object"]["sentBy"]["kind"] = "agent"
    asyncio.run(ad._handle_event(self_msg))
    assert len(received) == 1

    # 5. Outbound reply posts to /v1/projects/{id}/messages with Bearer + Photon-Version + Idempotency-Key
    sent_calls: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 202
        headers = {"x-request-id": "req-123"}

        def json(self):
            return {"id": "pho_msg_reply_1", "status": "accepted"}

    class _FakeHttp:
        is_closed = False

        async def post(self, url, *, headers=None, json=None, content=None):
            sent_calls.append({"url": url, "headers": headers, "json": json, "content": content})
            return _FakeResp()

    ad._http = _FakeHttp()  # type: ignore[assignment]
    res = asyncio.run(ad.send("pho_spc_1", "**Hello** from Hermes!", reply_to="pho_msg_1"))
    assert res.success is True
    assert res.message_id == "pho_msg_reply_1"
    assert len(sent_calls) == 1
    call = sent_calls[0]
    assert call["url"] == "https://api.photon.codes/v1/projects/pho_prj_01m9hskfzpexzvk7n0px6gqp83/messages"
    assert call["headers"]["Authorization"] == "Bearer pho_sk_test_key"
    assert call["headers"]["Photon-Version"] == "2026-07-01"
    assert call["headers"]["Idempotency-Key"]
    assert call["json"]["spaceId"] == "pho_spc_1"
    assert call["json"]["senderId"] == "pho_usr_agent"
    assert call["json"]["parentMessageId"] == "pho_msg_1"
    assert call["json"]["content"] == {"type": "text", "format": "plain", "text": "Hello from Hermes!"}


def test_photon_env_keys_never_inherit_into_bot_profiles() -> None:
    from hermes_cli.profile_inherit import is_inheritable_env_key

    for key in ("PHOTON_PROJECT_ID", "PHOTON_API_KEY", "PHOTON_PROJECT_SECRET", "PHOTON_AGENT_HANDLE", "SPECTRUM_PROJECT_ID"):
        assert is_inheritable_env_key(key) is False
    assert is_inheritable_env_key("OPENROUTER_API_KEY") is True
