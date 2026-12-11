"""Photon 2.0 (Beta) native Python platform adapter (REST + Socket.IO, zero Node sidecar).

Targets `https://api.photon.codes/v1` with Bearer `pho_sk_...` / `pho_ask_...` keys and
`Photon-Version: 2026-07-01`. Activated automatically by `plugins.platforms.photon.adapter`
when `PHOTON_PROJECT_ID` starts with `pho_prj_` or `PHOTON_API_KEY` is set.

Features:
- Real-time Socket.IO event stream (`/v1/projects/{id}/events/ws`) with durable atomic cursor
  checkpointing (`<hermes_home>/runtime/photon_v2_cursor.json`) and event deduplication
- Inbound text, attachments, voice notes (downloaded via `/attachments/{attId}/content` into
  Hermes's media cache for native vision & Whisper STT), threaded replies, and reactions
- Outbound text (markdown stripped cleanly with link preservation), images, video, audio,
  documents (`multipart/related` upload to `/attachments`), typing indicators, and read receipts
- Persistent `spaceId -> senderId` map so replies, cron deliveries, and standalone `hermes send`
  survive gateway restarts
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    HTTPX_AVAILABLE = False

try:
    import socketio
    SOCKETIO_AVAILABLE = True
except ImportError:
    socketio = None  # type: ignore[assignment]
    SOCKETIO_AVAILABLE = False

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import (
    extra_or_secret as _extra_or_secret,
    get_scoped_secret as _get_scoped_secret,
    send_error,
)
from gateway.platforms.base import (
    BasePlatformAdapter,
    SendResult,
    cache_audio_from_bytes,
    cache_document_from_bytes,
    cache_image_from_bytes,
)
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import (
    MessageDeduplicator,
    compile_mention_patterns,
    strip_markdown,
)
from gateway.session import SessionSource
from hermes_constants import get_hermes_home
from utils import atomic_json_write

logger = logging.getLogger(__name__)

PHOTON_V2_ORIGIN_DEFAULT = "https://api.photon.codes"
PHOTON_V2_API_VERSION = "2026-07-01"
_MAX_MESSAGE_LENGTH = 8000
_DEDUP_MAX_SIZE = 4000
_DEDUP_WINDOW_SECONDS = 48 * 3600
_TYPING_COOLDOWN_SECONDS = 5.0
_DEFAULT_MENTION_PATTERNS = [r"(?<![\w@])@?hermes\s+agent\b[,:\-]?", r"(?<![\w@])@?hermes\b[,:\-]?"]
_IMAGE_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_AUDIO_EXT_BY_MIME = {
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/aac": ".aac",
    "audio/caf": ".caf",
}


def is_photon_v2(project_id: Optional[str] = None, api_key: Optional[str] = None) -> bool:
    """True when credentials select Photon 2.0 Beta (`pho_prj_...` or `pho_sk_`/`pho_ask_`)."""
    pid = (project_id if project_id is not None else _get_scoped_secret("PHOTON_PROJECT_ID")) or ""
    key = (api_key if api_key is not None else (_get_scoped_secret("PHOTON_API_KEY") or _get_scoped_secret("PHOTON_API_TOKEN"))) or ""
    return pid.strip().startswith("pho_prj_") or key.strip().startswith(("pho_sk_", "pho_ask_"))


def load_v2_credentials(extra: Optional[dict[str, Any]] = None) -> tuple[str, str, str]:
    """Return ``(project_id, api_key, api_origin)`` for Photon 2.0."""
    ex = extra or {}
    project_id = str(_get_scoped_secret("PHOTON_PROJECT_ID") or ex.get("project_id") or "").strip()
    api_key = str(
        _get_scoped_secret("PHOTON_API_KEY")
        or _get_scoped_secret("PHOTON_API_TOKEN")
        or ex.get("api_key")
        or ""
    ).strip()
    origin = str(
        _get_scoped_secret("PHOTON_API_ORIGIN")
        or ex.get("api_origin")
        or PHOTON_V2_ORIGIN_DEFAULT
    ).strip().rstrip("/")
    return project_id, api_key, origin


def check_v2_requirements() -> bool:
    if not HTTPX_AVAILABLE:
        logger.warning("photon v2: httpx not installed")
        return False
    if not SOCKETIO_AVAILABLE:
        logger.warning("photon v2: python-socketio[asyncio_client] not installed")
        return False
    return True


def _cursor_path() -> Path:
    return get_hermes_home() / "runtime" / "photon_v2_cursor.json"


def _space_senders_path() -> Path:
    return get_hermes_home() / "runtime" / "photon_v2_spaces.json"


def _load_cursor() -> tuple[int, float]:
    p = _cursor_path()
    if not p.is_file():
        return 0, 0.0
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return int(data.get("seq") or 0), float(data.get("saved_at") or 0.0)
    except Exception:
        return 0, 0.0


def _save_cursor(seq: int) -> None:
    p = _cursor_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(p, {"seq": int(seq), "saved_at": time.time()})


def _load_space_senders() -> dict[str, str]:
    p = _space_senders_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
    except Exception:
        pass
    return {}


def _save_space_senders(mapping: dict[str, str]) -> None:
    p = _space_senders_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    # Keep bounded to the most recent 2048 spaces.
    if len(mapping) > 2048:
        keys = list(mapping.keys())[-2048:]
        mapping = {k: mapping[k] for k in keys}
    atomic_json_write(p, mapping)


def _normalize_handle(handle: str) -> str:
    h = (handle or "").strip()
    if "@" in h:
        return h.lower()
    digits = re.sub(r"[^\d+]", "", h)
    return digits or h.lower()


def _parse_allowed_handles(raw: Optional[str]) -> set[str]:
    if not raw:
        return set()
    return {_normalize_handle(part) for part in re.split(r"[,\s]+", raw) if part.strip()}


def _build_multipart_related(
    raw_bytes: bytes,
    *,
    content_type: str,
    filename: str,
) -> tuple[bytes, str]:
    """Encode a Photon 2.0 `POST /v1/projects/{id}/attachments` 2-part `multipart/related` body."""
    boundary = f"photon-part-{uuid.uuid4().hex}"
    meta_json = json.dumps(
        {
            "contentType": content_type,
            "sizeBytes": len(raw_bytes),
            "filename": filename,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n\r\n"
    ).encode("utf-8") + meta_json + (
        f"\r\n--{boundary}\r\n"
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + raw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/related; boundary={boundary}"


def _cache_downloaded_attachment(raw: bytes, *, mime: str, name: str, is_voice: bool = False) -> Optional[str]:
    low = (mime or "application/octet-stream").lower().split(";")[0].strip()
    suffix = Path(name).suffix if name else ""
    try:
        if low.startswith("image/"):
            ext = suffix or _IMAGE_EXT_BY_MIME.get(low, ".jpg")
            try:
                return cache_image_from_bytes(raw, ext)
            except ValueError:
                return cache_document_from_bytes(raw, name or f"image{ext}")
        if is_voice or low.startswith("audio/"):
            ext = suffix or _AUDIO_EXT_BY_MIME.get(low, ".m4a" if is_voice else ".mp3")
            return cache_audio_from_bytes(raw, ext)
        return cache_document_from_bytes(raw, name or "attachment.bin")
    except Exception as exc:
        logger.warning("[photon-v2] failed to cache attachment %s: %s", name, exc)
        return None


def _parse_iso_ts(raw: Any) -> datetime:
    if isinstance(raw, str) and raw:
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def _format_api_error(resp: Any) -> str:
    req_id = getattr(resp, "headers", {}).get("x-request-id") or ""
    detail = ""
    with contextlib.suppress(Exception):
        data = resp.json()
        if isinstance(data, dict):
            code = data.get("code") or ""
            msg = data.get("detail") or data.get("title") or data.get("message") or ""
            detail = f"{code}: {msg}".strip(": ")
    if not detail:
        detail = (getattr(resp, "text", "") or "")[:300]
    suffix = f" (requestId={req_id})" if req_id else ""
    return f"HTTP {getattr(resp, 'status_code', '?')} {detail}{suffix}".strip()


class PhotonV2Adapter(BasePlatformAdapter):
    """Native Python adapter for Photon 2.0 Beta (Socket.IO inbound + REST v1 outbound)."""

    MAX_MESSAGE_LENGTH = _MAX_MESSAGE_LENGTH
    SUPPORTS_MESSAGE_EDITING = False

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("photon"))
        extra = config.extra or {}
        self._project_id, self._api_key, self._api_origin = load_v2_credentials(extra)
        self._agent_handle = _normalize_handle(
            str(_extra_or_secret(extra, "agent_handle", "PHOTON_AGENT_HANDLE", "") or "")
        )
        allow_all_raw = str(_extra_or_secret(extra, "allow_all_users", "PHOTON_ALLOW_ALL_USERS", "false") or "false")
        self._allow_all_users = allow_all_raw.strip().lower() in ("1", "true", "yes", "on")
        self._allowed_handles = _parse_allowed_handles(
            str(_extra_or_secret(extra, "allowed_users", "PHOTON_ALLOWED_USERS", "") or "")
        )
        read_raw = str(_extra_or_secret(extra, "read_receipts", "PHOTON_READ_RECEIPTS", "true") or "true")
        self._read_receipts = read_raw.strip().lower() not in ("0", "false", "no", "off")
        mention_raw = str(_extra_or_secret(extra, "require_mention", "PHOTON_REQUIRE_MENTION", "false") or "false")
        self._require_mention = mention_raw.strip().lower() in ("1", "true", "yes", "on")
        self._mention_patterns = compile_mention_patterns(
            _extra_or_secret(extra, "mention_patterns", "PHOTON_MENTION_PATTERNS", None) or _DEFAULT_MENTION_PATTERNS,
            log_prefix="[photon-v2]",
        )
        self._dedup = MessageDeduplicator(max_size=_DEDUP_MAX_SIZE, ttl_seconds=_DEDUP_WINDOW_SECONDS)
        self._space_senders: dict[str, str] = _load_space_senders()
        self._space_kinds: dict[str, str] = {}
        self._last_typing_at: dict[str, float] = {}
        self._sent_message_ids: set[str] = set()
        self._http: Optional[httpx.AsyncClient] = None
        self._sio: Any = None
        self._deliveries: asyncio.Queue[tuple[dict[str, Any], int]] = asyncio.Queue(maxsize=128)
        self._worker_task: Optional[asyncio.Task[Any]] = None
        self._cursor, self._cursor_saved_at = _load_cursor()
        self._last_queued = self._cursor
        self._connected = False

    def _headers(self, *, idempotency_key: Optional[str] = None, content_type: Optional[str] = None) -> dict[str, str]:
        hdrs = {
            "Authorization": f"Bearer {self._api_key}",
            "Photon-Version": PHOTON_V2_API_VERSION,
        }
        if idempotency_key:
            hdrs["Idempotency-Key"] = idempotency_key
        if content_type:
            hdrs["Content-Type"] = content_type
        return hdrs

    def _api_url(self, path: str) -> str:
        return f"{self._api_origin}/v1{path}"

    async def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=30.0)
        return self._http

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not (self._project_id and self._api_key):
            logger.error("[photon-v2] Missing PHOTON_PROJECT_ID or PHOTON_API_KEY")
            return False
        if not check_v2_requirements():
            return False

        client = await self._ensure_http()
        # 1. Verify project credentials upfront via GET /v1/projects/{projectId}
        try:
            resp = await client.get(self._api_url(f"/projects/{self._project_id}"), headers=self._headers())
            if resp.status_code >= 400:
                logger.error("[photon-v2] Project auth check failed: %s", _format_api_error(resp))
                return False
            proj = resp.json() or {}
            logger.info("[photon-v2] Authenticated to project %r (%s)", proj.get("name"), self._project_id)
        except Exception as exc:
            logger.error("[photon-v2] Project connectivity check failed: %s", exc)
            return False

        # Warn if saved cursor is older than 7-day replay window
        if self._cursor > 0 and self._cursor_saved_at > 0 and (time.time() - self._cursor_saved_at) > 7 * 86400:
            logger.warning("[photon-v2] Saved cursor %d is older than 7 days; older events may no longer be replayable", self._cursor)

        # 2. Connect Socket.IO event stream
        sio = socketio.AsyncClient(reconnection=True, reconnection_delay=2, reconnection_delay_max=30, logger=False)
        self._sio = sio
        sub_ack = asyncio.Event()
        sub_error: list[str] = []

        @sio.event
        async def connect():
            ack_ev = asyncio.Event()

            def _on_sub(result: Any) -> None:
                if not isinstance(result, dict) or not result.get("ok"):
                    code = ((result or {}).get("error") or {}).get("code") if isinstance(result, dict) else "unknown"
                    logger.error("[photon-v2] Subscribe failed: %s", code)
                    sub_error.append(str(code))
                    ack_ev.set()
                    sub_ack.set()
                    return
                start_seq = int(result.get("startSeq") or 0)
                if self._cursor == 0 and start_seq > 0:
                    self._cursor = start_seq
                    self._last_queued = max(self._last_queued, start_seq)
                    with contextlib.suppress(OSError):
                        _save_cursor(start_seq)
                logger.info(
                    "[photon-v2] Subscribed to %s (apiVersion=%s, startSeq=%s)",
                    self._project_id,
                    result.get("apiVersion"),
                    self._cursor,
                )
                ack_ev.set()
                sub_ack.set()

            await sio.emit(
                "subscribe",
                {"startSeq": self._cursor, "apiVersion": PHOTON_V2_API_VERSION},
                callback=_on_sub,
            )
            try:
                await asyncio.wait_for(ack_ev.wait(), timeout=12.0)
            except asyncio.TimeoutError:
                logger.warning("[photon-v2] Subscribe timed out; disconnecting for reconnect")
                sub_error.append("subscribe_timeout")
                sub_ack.set()
                with contextlib.suppress(Exception):
                    await sio.disconnect()

        @sio.on("delivery")
        def _on_delivery(event: Any, metadata: Any = None) -> None:
            if not isinstance(event, dict):
                return
            seq = int((metadata or {}).get("seq") or 0) if isinstance(metadata, dict) else 0
            if seq and seq <= self._last_queued:
                return
            try:
                self._deliveries.put_nowait((event, seq))
                if seq:
                    self._last_queued = seq
            except asyncio.QueueFull:
                logger.warning("[photon-v2] Delivery queue full; dropping to reconnect from cursor %d", self._cursor)

        @sio.on("delivery_error")
        def _on_delivery_error(error: Any) -> None:
            code = error.get("code") if isinstance(error, dict) else str(error)
            logger.warning("[photon-v2] Delivery error: %s", code)

        @sio.event
        def connect_error(data: Any) -> None:
            logger.warning("[photon-v2] Socket.IO connect_error: %s", data)

        try:
            await sio.connect(
                self._api_origin,
                socketio_path=f"/v1/projects/{self._project_id}/events/ws",
                transports=["websocket"],
                headers={"Authorization": f"Bearer {self._api_key}"},
                wait_timeout=15,
            )
            await asyncio.wait_for(sub_ack.wait(), timeout=15.0)
            if sub_error:
                await self.disconnect()
                return False
        except Exception as exc:
            logger.error("[photon-v2] Failed to connect Socket.IO stream: %s", exc)
            await self.disconnect()
            return False

        self._connected = True
        self._running = True
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._delivery_worker(), name="photon-v2-worker")
        return True

    async def disconnect(self) -> None:
        self._connected = False
        self._running = False
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._worker_task
        self._worker_task = None
        if self._sio is not None:
            with contextlib.suppress(Exception):
                await self._sio.disconnect()
            self._sio = None
        if self._http is not None and not self._http.is_closed:
            with contextlib.suppress(Exception):
                await self._http.aclose()
            self._http = None

    async def _delivery_worker(self) -> None:
        while self._running:
            event, seq = await self._deliveries.get()
            if seq and seq <= self._cursor:
                continue
            try:
                await self._handle_event(event)
            except Exception:
                logger.exception("[photon-v2] Error handling event %s", event.get("id"))
            if seq and seq > self._cursor:
                self._cursor = seq
                with contextlib.suppress(OSError):
                    _save_cursor(seq)

    def _remember_space_sender(self, space_id: str, sender_id: str) -> None:
        if not space_id or not sender_id:
            return
        if self._space_senders.get(space_id) == sender_id:
            return
        self._space_senders[space_id] = sender_id
        with contextlib.suppress(OSError):
            _save_space_senders(self._space_senders)

    async def _download_attachment(self, attachment_id: str, *, filename: str = "", mime: str = "", is_voice: bool = False) -> Optional[str]:
        client = await self._ensure_http()
        url = self._api_url(f"/projects/{self._project_id}/attachments/{attachment_id}/content")
        for attempt in range(3):
            try:
                resp = await client.get(url, headers=self._headers(), follow_redirects=True)
                if resp.status_code == 200 and resp.content:
                    ctype = resp.headers.get("content-type") or mime or "application/octet-stream"
                    return _cache_downloaded_attachment(resp.content, mime=ctype, name=filename, is_voice=is_voice)
                if resp.status_code in (202, 409, 425, 503) and attempt < 2:
                    retry_after = float(resp.headers.get("retry-after") or 3.0)
                    await asyncio.sleep(min(retry_after, 6.0))
                    continue
                logger.warning("[photon-v2] Attachment download %s failed: %s", attachment_id, _format_api_error(resp))
                return None
            except Exception as exc:
                logger.warning("[photon-v2] Attachment download %s error: %s", attachment_id, exc)
                return None
        return None

    async def _mark_space_read(self, space_id: str, sender_id: str, message_id: str) -> None:
        if not self._read_receipts or not space_id:
            return
        try:
            client = await self._ensure_http()
            body = {"senderId": sender_id} if sender_id else {}
            await client.post(
                self._api_url(f"/projects/{self._project_id}/spaces/{space_id}/read"),
                headers=self._headers(idempotency_key=f"read:{message_id}"),
                json=body,
            )
        except Exception as exc:
            logger.debug("[photon-v2] markSpaceRead ignored for %s: %s", space_id, exc)

    def _sender_allowed(self, handle: str) -> bool:
        if self._allow_all_users:
            return True
        if not self._allowed_handles:
            # Shared lines already restrict senders on Photon's side; if no local allowlist is set, allow.
            return True
        return _normalize_handle(handle) in self._allowed_handles

    async def _extract_content(self, content: Any) -> tuple[str, list[str], list[str], MessageType]:
        """Extract ``(text, media_urls, media_types, message_type)`` from a Photon 2.0 content object."""
        if not isinstance(content, dict):
            return "", [], [], MessageType.TEXT
        ctype = str(content.get("type") or "").lower()
        if ctype == "text":
            return str(content.get("text") or ""), [], [], MessageType.TEXT
        if ctype in ("attachment", "image", "video", "audio", "voice", "file"):
            att = content.get("attachment") if isinstance(content.get("attachment"), dict) else content
            att_id = str(att.get("attachmentId") or att.get("id") or "").strip()
            mime = str(att.get("contentType") or att.get("mimeType") or "application/octet-stream")
            fname = str(att.get("filename") or att.get("name") or f"attachment-{att_id[:8]}")
            caption = str(content.get("caption") or content.get("text") or "").strip()
            is_voice = ctype == "voice" or bool(att.get("isVoice") or content.get("isVoice"))
            if att_id:
                cached = await self._download_attachment(att_id, filename=fname, mime=mime, is_voice=is_voice)
                if cached:
                    mtype = MessageType.VOICE if is_voice else (
                        MessageType.PHOTO if mime.startswith("image/") else (
                            MessageType.AUDIO if mime.startswith("audio/") else (
                                MessageType.VIDEO if mime.startswith("video/") else MessageType.DOCUMENT
                            )
                        )
                    )
                    return caption, [cached], [mime], mtype
            fallback = caption or f"[Photon attachment received: {fname}]"
            return fallback, [], [], MessageType.TEXT
        if ctype == "group":
            parts = content.get("parts") or content.get("items") or content.get("contents") or []
            texts: list[str] = []
            urls: list[str] = []
            mimes: list[str] = []
            mtype = MessageType.TEXT
            for part in parts:
                pt, pu, pm, pmt = await self._extract_content(part)
                if pt:
                    texts.append(pt)
                urls.extend(pu)
                mimes.extend(pm)
                if pmt != MessageType.TEXT and mtype == MessageType.TEXT:
                    mtype = pmt
            return "\n".join(texts), urls, mimes, mtype
        if ctype == "reaction":
            emoji = str(content.get("reaction") or content.get("emoji") or "").strip()
            return (f"reaction:added:{emoji}" if emoji else ""), [], [], MessageType.TEXT
        return "", [], [], MessageType.TEXT

    async def _handle_event(self, event: dict[str, Any]) -> None:
        ev_type = str(event.get("type") or "")
        if ev_type != "message.received":
            return
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        msg = data.get("object") if isinstance(data.get("object"), dict) else data
        if not isinstance(msg, dict):
            return

        msg_id = str(msg.get("id") or event.get("id") or "")
        if msg_id and self._dedup.is_duplicate(msg_id):
            return
        if msg_id and msg_id in self._sent_message_ids:
            return

        if msg.get("status") not in (None, "received"):
            return

        sent_by = msg.get("sentBy") if isinstance(msg.get("sentBy"), dict) else {}
        received_by = msg.get("receivedBy") if isinstance(msg.get("receivedBy"), dict) else {}
        space = msg.get("space") if isinstance(msg.get("space"), dict) else {}

        # Only answer human messages addressed to our agent line (never echo self or other agents).
        if sent_by.get("kind") != "human":
            return
        if received_by.get("kind") != "agent":
            return
        if sent_by.get("id") and sent_by.get("id") == received_by.get("id"):
            return

        agent_handle = _normalize_handle(str(received_by.get("handle") or ""))
        if self._agent_handle and agent_handle and agent_handle != self._agent_handle:
            return

        sender_handle = str(sent_by.get("handle") or sent_by.get("id") or "")
        if not self._sender_allowed(sender_handle):
            logger.info("[photon-v2] Ignoring unauthorized sender")
            return

        space_id = str(space.get("id") or "")
        agent_user_id = str(received_by.get("id") or "")
        if not space_id or not agent_user_id:
            return
        self._remember_space_sender(space_id, agent_user_id)

        content = msg.get("content")
        text, media_urls, media_types, mtype = await self._extract_content(content)
        if not text.strip() and not media_urls:
            return

        space_kind = str(space.get("kind") or "direct").lower()
        self._space_kinds[space_id] = space_kind
        chat_type = "group" if space_kind == "group" else "dm"
        if chat_type == "group" and self._require_mention:
            if not any(pat.search(text or "") for pat in self._mention_patterns):
                return

        # Mark read asynchronously so the sender sees "Read" promptly.
        asyncio.create_task(self._mark_space_read(space_id, agent_user_id, msg_id or uuid.uuid4().hex))

        sender_name = (
            " ".join(x for x in (sent_by.get("firstName"), sent_by.get("lastName")) if isinstance(x, str) and x.strip())
            or str(sent_by.get("displayName") or sender_handle)
        )
        source = SessionSource(
            platform=self.platform,
            chat_id=space_id,
            chat_name=str(space.get("name") or sender_name),
            chat_type=chat_type,
            user_id=sender_handle,
            user_name=sender_name,
        )
        parent_id = msg.get("parentMessageId")
        ev = MessageEvent(
            text=text,
            message_type=mtype,
            source=source,
            message_id=msg_id or None,
            reply_to_message_id=str(parent_id) if isinstance(parent_id, str) and parent_id else None,
            media_urls=media_urls,
            media_types=media_types,
            raw_message=event,
            timestamp=_parse_iso_ts(msg.get("createdAt")),
        )
        await self.handle_message(ev)

    async def _resolve_sender_id(self, space_id: str) -> Optional[str]:
        sender_id = self._space_senders.get(space_id)
        if sender_id:
            return sender_id
        # Fallback: ask Photon for the agent User matching PHOTON_AGENT_HANDLE (if configured).
        if not self._agent_handle:
            return None
        try:
            client = await self._ensure_http()
            resp = await client.post(
                self._api_url(f"/projects/{self._project_id}/users"),
                headers=self._headers(),
                json={"handle": self._agent_handle, "platform": "imessage"},
            )
            if resp.status_code < 400:
                u = resp.json() or {}
                uid = str(u.get("id") or "")
                if uid:
                    self._remember_space_sender(space_id, uid)
                    return uid
        except Exception as exc:
            logger.debug("[photon-v2] Could not resolve agent senderId: %s", exc)
        return None

    async def _send_content(
        self,
        chat_id: str,
        content: dict[str, Any],
        *,
        reply_to: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> SendResult:
        sender_id = await self._resolve_sender_id(chat_id)
        if not sender_id:
            return SendResult(success=False, error="No Photon agent senderId known for this space yet (user must text the line first, or set PHOTON_AGENT_HANDLE).")
        body: dict[str, Any] = {
            "spaceId": chat_id,
            "senderId": sender_id,
            "content": content,
        }
        # Only attach parentMessageId (inline iMessage thread reply) in group chats; in 1:1 DMs
        # send normal flat messages in the main conversation thread.
        if reply_to and self._space_kinds.get(chat_id) == "group":
            body["parentMessageId"] = reply_to
        key = idempotency_key or f"hermes-{uuid.uuid4().hex}"
        try:
            client = await self._ensure_http()
            resp = await client.post(
                self._api_url(f"/projects/{self._project_id}/messages"),
                headers=self._headers(idempotency_key=key),
                json=body,
            )
            if resp.status_code >= 400:
                err = _format_api_error(resp)
                logger.warning("[photon-v2] sendMessage failed: %s", err)
                return SendResult(success=False, error=err)
            data = resp.json() or {}
            mid = str(data.get("id") or "")
            if mid:
                self._sent_message_ids.add(mid)
                if len(self._sent_message_ids) > 2000:
                    self._sent_message_ids = set(list(self._sent_message_ids)[-1000:])
            return SendResult(success=True, message_id=mid or None)
        except Exception as exc:
            logger.warning("[photon-v2] sendMessage exception: %s", exc)
            return SendResult(success=False, error=str(exc))

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        clean = strip_markdown(content or "", keep_link_targets=True).strip()
        if not clean:
            return SendResult(success=True)
        chunks = self.truncate_message(clean, self.MAX_MESSAGE_LENGTH)
        last = SendResult(success=True)
        for idx, chunk in enumerate(chunks):
            last = await self._send_content(
                chat_id,
                {"type": "text", "format": "plain", "text": chunk},
                reply_to=reply_to if idx == 0 else None,
            )
            if not last.success:
                return last
        return last

    async def _upload_and_send_file(
        self,
        chat_id: str,
        file_path: str,
        *,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        path = Path(file_path)
        if not path.is_file():
            return SendResult(success=False, error=f"File not found: {file_path}")
        raw = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body, ctype = _build_multipart_related(raw, content_type=mime, filename=path.name)
        try:
            client = await self._ensure_http()
            resp = await client.post(
                self._api_url(f"/projects/{self._project_id}/attachments"),
                headers=self._headers(idempotency_key=f"att-{uuid.uuid4().hex}", content_type=ctype),
                content=body,
            )
            if resp.status_code >= 400:
                return SendResult(success=False, error=_format_api_error(resp))
            att = resp.json() or {}
            att_id = str(att.get("id") or att.get("attachmentId") or "")
            if not att_id:
                return SendResult(success=False, error="Photon uploadAttachment returned no attachment id")
        except Exception as exc:
            return SendResult(success=False, error=str(exc))

        res = await self._send_content(chat_id, {"type": "attachment", "attachmentId": att_id}, reply_to=reply_to)
        if res.success and caption and caption.strip():
            await self.send(chat_id, caption)
        return res

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        return await self._upload_and_send_file(chat_id, image_path, caption=caption, reply_to=reply_to)

    async def send_image(self, chat_id: str, image_url: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        if Path(image_url).is_file():
            return await self._upload_and_send_file(chat_id, image_url, caption=caption, reply_to=reply_to)
        text = f"{caption}\n{image_url}".strip() if caption else image_url
        return await self.send(chat_id, text, reply_to=reply_to)

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        return await self._upload_and_send_file(chat_id, file_path, caption=caption, reply_to=reply_to)

    async def send_voice(self, chat_id: str, audio_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        return await self._upload_and_send_file(chat_id, audio_path, caption=caption, reply_to=reply_to)

    async def send_video(self, chat_id: str, video_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        return await self._upload_and_send_file(chat_id, video_path, caption=caption, reply_to=reply_to)

    async def send_typing(self, chat_id: str, metadata: Optional[dict[str, Any]] = None) -> None:
        now = time.monotonic()
        if now - self._last_typing_at.get(chat_id, 0.0) < _TYPING_COOLDOWN_SECONDS:
            return
        self._last_typing_at[chat_id] = now
        sender_id = self._space_senders.get(chat_id)
        if not sender_id:
            return
        try:
            client = await self._ensure_http()
            await client.post(
                self._api_url(f"/projects/{self._project_id}/spaces/{chat_id}/typing"),
                headers=self._headers(),
                json={"senderId": sender_id, "typing": True},
            )
        except Exception:
            pass

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": chat_id, "type": "dm"}


async def standalone_send_v2(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    media_files: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Out-of-process Photon 2.0 send for cron & `hermes send` (no sidecar required!)."""
    adapter = PhotonV2Adapter(pconfig)
    try:
        last_id: Optional[str] = None
        if message:
            res = await adapter.send(chat_id, message)
            if not res.success:
                return send_error(res.error or "Photon v2 send failed")
            last_id = res.message_id
        for path in media_files or []:
            res = await adapter.send_document(chat_id, str(path))
            if not res.success:
                return send_error(res.error or f"Photon v2 media send failed for {path}")
            last_id = res.message_id or last_id
        return {"success": True, "message_id": last_id}
    finally:
        await adapter.disconnect()
