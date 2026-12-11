"""Photon 2.0 (Beta) native Python platform adapter (REST v1 + Socket.IO, zero Node sidecar).

Implements the full Photon 2.0 OpenAPI contract (`https://api.photon.codes/v1`,
`Photon-Version: 2026-07-01`) with Bearer `pho_sk_...` / `pho_ask_...` authentication.
Activated automatically by `plugins.platforms.photon.adapter` when `PHOTON_PROJECT_ID`
starts with `pho_prj_` or `PHOTON_API_KEY` starts with `pho_sk_` / `pho_ask_`.

Supported iMessage features (top to bottom):
- Inbound & outbound text (flat main-thread replies in 1:1 DMs; threaded `parentMessageId` in groups)
- Live typing indicators via `SendTypingContent` (`{"type": "typing", "active": true|false}`)
- Conversation read receipts via `POST /v1/projects/{id}/spaces/{spaceId}/read?actorId=...`
- Inbound & outbound attachments (photos, videos, documents, stickers) via `multipart/related`
  `/attachments` upload and `/attachments/{attId}/content` download into Hermes media cache
- Native iMessage voice notes via `SendVoiceContent` (`{"type": "voice", "attachmentId": ...}`)
- Mixed `group` messages (text + multiple media parts in one bubble)
- Swipe-to-reply context resolution (`GET /messages/{parentMessageId}` -> `reply_to_text`)
- Reactions (`SendReactionContent`), polls (`SendPollContent` with clean text fallback),
  profile sharing (`SendProfileContent`), and idempotent retries on 408/429/502/503/504
- Durable atomic Socket.IO cursor (`runtime/photon_v2_cursor.json`) & space-sender persistence
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import re
import time
import uuid
from collections import OrderedDict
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
    cache_image_from_url,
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
_TYPING_COOLDOWN_SECONDS = 4.5
_RICHLINK_PREVIEW_SUPPRESS_SECONDS = 30.0
_RICHLINK_PREVIEW_SUFFIX = ".pluginpayloadattachment"
_URL_RE = re.compile(r"https?://[^\s)'\"<>]+", re.IGNORECASE)
_RETRYABLE_STATUSES = frozenset({408, 429, 502, 503, 504})
_DEFAULT_MENTION_PATTERNS = [r"(?<![\w@])@?hermes\s+agent\b[,:\-]?", r"(?<![\w@])@?hermes\b[,:\-]?"]
_IMAGE_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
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
_CD_FILENAME_RE = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', re.IGNORECASE)


def is_photon_v2(project_id: Optional[str] = None, api_key: Optional[str] = None) -> bool:
    """True when credentials select Photon 2.0 Beta (`pho_prj_...` or `pho_sk_`/`pho_ask_`)."""
    pid = (project_id if project_id is not None else _get_scoped_secret("PHOTON_PROJECT_ID")) or ""
    key = (
        api_key
        if api_key is not None
        else (_get_scoped_secret("PHOTON_API_KEY") or _get_scoped_secret("PHOTON_API_TOKEN"))
    ) or ""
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


def _load_space_meta() -> tuple[dict[str, str], dict[str, str]]:
    """Load persisted ``(space_id -> sender_id, space_id -> kind)`` (backwards-compatible with flat format)."""
    p = _space_senders_path()
    if not p.is_file():
        return {}, {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}, {}
        if "senders" in data and isinstance(data["senders"], dict):
            senders = {str(k): str(v) for k, v in data["senders"].items() if isinstance(k, str) and isinstance(v, str)}
            kinds = {str(k): str(v) for k, v in (data.get("kinds") or {}).items() if isinstance(k, str) and isinstance(v, str)}
            return senders, kinds
        return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}, {}
    except Exception:
        return {}, {}


def _save_space_meta(senders: dict[str, str], kinds: dict[str, str]) -> None:
    p = _space_senders_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    if len(senders) > 2048:
        keep = list(senders.keys())[-2048:]
        senders = {k: senders[k] for k in keep}
        kinds = {k: kinds[k] for k in keep if k in kinds}
    atomic_json_write(p, {"senders": senders, "kinds": kinds})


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


def _filename_from_disposition(header_val: Optional[str]) -> str:
    if not header_val:
        return ""
    m = _CD_FILENAME_RE.search(header_val)
    return Path(m.group(1).strip()).name if m else ""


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


def _api_error_info(resp: Any) -> tuple[str, str]:
    """Return ``(problem_code, human_summary)`` from a Photon RFC 9457 error response."""
    req_id = getattr(resp, "headers", {}).get("x-request-id") or ""
    code = ""
    detail = ""
    with contextlib.suppress(Exception):
        data = resp.json()
        if isinstance(data, dict):
            code = str(data.get("code") or "")
            msg = str(data.get("detail") or data.get("title") or data.get("message") or "")
            detail = f"{code}: {msg}".strip(": ")
    if not detail:
        detail = (getattr(resp, "text", "") or "")[:300]
    suffix = f" (requestId={req_id})" if req_id else ""
    return code, f"HTTP {getattr(resp, 'status_code', '?')} {detail}{suffix}".strip()


def _retry_delay_seconds(resp: Any, attempt: int) -> float:
    raw = getattr(resp, "headers", {}).get("retry-after")
    if raw:
        with contextlib.suppress(ValueError):
            return max(0.25, min(60.0, float(raw)))
    return min(8.0, 0.5 * (2 ** attempt))


class PhotonV2Adapter(BasePlatformAdapter):
    """Native Python adapter for Photon 2.0 Beta (Socket.IO inbound + REST v1 outbound)."""

    MAX_MESSAGE_LENGTH = _MAX_MESSAGE_LENGTH
    SUPPORTS_MESSAGE_EDITING = False
    _OK_EMOJI = "\U0001f44d"
    _FAIL_EMOJI = "\U0001f44e"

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
        self._space_senders, self._space_kinds = _load_space_meta()
        self._last_typing_at: dict[str, float] = {}
        self._typing_active: set[str] = set()
        self._sent_message_ids: OrderedDict[str, None] = OrderedDict()
        self._message_text_cache: OrderedDict[str, str] = OrderedDict()
        self._last_inbound_by_chat: OrderedDict[str, str] = OrderedDict()
        self._recent_url_by_space: dict[str, float] = {}
        self._poll_options: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._http: Optional[httpx.AsyncClient] = None
        self._sio: Any = None
        self._deliveries: asyncio.Queue[tuple[dict[str, Any], int]] = asyncio.Queue(maxsize=128)
        self._worker_task: Optional[asyncio.Task[Any]] = None
        self._cursor, self._cursor_saved_at = _load_cursor()
        self._last_queued = self._cursor
        self._reconnecting_overflow = False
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

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        content: Optional[bytes] = None,
        idempotency_key: Optional[str] = None,
        content_type: Optional[str] = None,
        max_attempts: int = 3,
    ) -> Any:
        """Issue an HTTP call with Photon-compliant retries (GET or idempotent writes only)."""
        client = await self._ensure_http()
        url = self._api_url(path)
        headers = self._headers(idempotency_key=idempotency_key, content_type=content_type)
        can_retry = method.upper() == "GET" or bool(idempotency_key)
        attempts = max_attempts if can_retry else 1
        last_resp = None
        for attempt in range(attempts):
            kwargs: dict[str, Any] = {"headers": headers}
            if params is not None:
                kwargs["params"] = params
            if json_body is not None:
                kwargs["json"] = json_body
            if content is not None:
                kwargs["content"] = content
            if method.upper() == "GET":
                resp = await client.get(url, follow_redirects=True, **kwargs)
            elif method.upper() == "POST":
                resp = await client.post(url, **kwargs)
            elif method.upper() == "DELETE":
                resp = await client.delete(url, **kwargs)
            else:
                resp = await client.request(method, url, **kwargs)
            last_resp = resp
            if resp.status_code not in _RETRYABLE_STATUSES or attempt == attempts - 1:
                return resp
            await asyncio.sleep(_retry_delay_seconds(resp, attempt))
        return last_resp

    def _cache_msg_text(self, msg_id: str, text: str) -> None:
        if not msg_id or not text:
            return
        self._message_text_cache[msg_id] = text[:1000]
        self._message_text_cache.move_to_end(msg_id)
        while len(self._message_text_cache) > 1024:
            self._message_text_cache.popitem(last=False)

    def _remember_sent_id(self, msg_id: str) -> None:
        if not msg_id:
            return
        self._sent_message_ids[msg_id] = None
        self._sent_message_ids.move_to_end(msg_id)
        while len(self._sent_message_ids) > 2000:
            self._sent_message_ids.popitem(last=False)

    def _remember_inbound_id(self, space_id: str, msg_id: str) -> None:
        if not (space_id and msg_id):
            return
        self._last_inbound_by_chat[space_id] = msg_id
        self._last_inbound_by_chat.move_to_end(space_id)
        while len(self._last_inbound_by_chat) > 256:
            self._last_inbound_by_chat.popitem(last=False)

    def _remember_poll_options(self, msg_id: str, options: dict[str, str]) -> None:
        if not (msg_id and options):
            return
        self._poll_options[msg_id] = options
        self._poll_options.move_to_end(msg_id)
        while len(self._poll_options) > 128:
            self._poll_options.popitem(last=False)

    def _is_recent_richlink_preview(self, space_id: str, filename: str) -> bool:
        if _RICHLINK_PREVIEW_SUFFIX not in (filename or "").lower():
            return False
        last = self._recent_url_by_space.get(space_id)
        if last is None or (time.monotonic() - last) > _RICHLINK_PREVIEW_SUPPRESS_SECONDS:
            self._recent_url_by_space.pop(space_id, None)
            return False
        return True

    def _remember_space(self, space_id: str, sender_id: str, kind: Optional[str] = None) -> None:
        changed = False
        if space_id and sender_id and self._space_senders.get(space_id) != sender_id:
            self._space_senders[space_id] = sender_id
            changed = True
        if space_id and kind and self._space_kinds.get(space_id) != kind:
            self._space_kinds[space_id] = kind
            changed = True
        if changed:
            senders_snap = dict(self._space_senders)
            kinds_snap = dict(self._space_kinds)
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(asyncio.to_thread(_save_space_meta, senders_snap, kinds_snap))
            except RuntimeError:
                with contextlib.suppress(OSError):
                    _save_space_meta(senders_snap, kinds_snap)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not (self._project_id and self._api_key):
            logger.error("[photon-v2] Missing PHOTON_PROJECT_ID or PHOTON_API_KEY")
            return False
        if not check_v2_requirements():
            return False

        if not self._acquire_platform_lock("photon-v2-project", f"{self._api_origin}|{self._project_id}", "Photon 2.0 project"):
            return False

        try:
            resp = await self._request_with_retry("GET", f"/projects/{self._project_id}")
            if resp.status_code >= 400:
                _, summary = _api_error_info(resp)
                logger.error("[photon-v2] Project auth check failed: %s", summary)
                await self.disconnect()
                return False
            proj = resp.json() or {}
            logger.info("[photon-v2] Authenticated to project %r (%s)", proj.get("name"), self._project_id)
        except Exception as exc:
            logger.error("[photon-v2] Project connectivity check failed: %s", exc)
            await self.disconnect()
            return False

        if self._cursor > 0 and self._cursor_saved_at > 0 and (time.time() - self._cursor_saved_at) > 7 * 86400:
            logger.warning("[photon-v2] Saved cursor %d is older than 7 days; older events may not replay", self._cursor)

        edge_owned = str(_get_scoped_secret("HERMES_EDGE_PHOTON", "false") or "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if edge_owned:
            # Phase 2: hermes-edge owns the resilient Socket.IO stream + durable SQLite queue
            # and delivers events via POST /api/internal/photon/inbound.
            logger.info("[photon-v2] HERMES_EDGE_PHOTON=1: delegating Socket.IO ingress to hermes-edge")
            self._connected = True
            self._running = True
            return True

        sio = socketio.AsyncClient(reconnection=True, reconnection_delay=2, reconnection_delay_max=30, logger=False)
        self._sio = sio
        sub_ack = asyncio.Event()
        sub_error: list[str] = []

        @sio.event
        async def connect():
            ack_ev = asyncio.Event()
            # Reset queued watermark to durable cursor so replayed events after a reconnect aren't skipped.
            self._last_queued = self._cursor
            self._reconnecting_overflow = False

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
            if not isinstance(event, dict) or self._reconnecting_overflow:
                return
            seq = int((metadata or {}).get("seq") or 0) if isinstance(metadata, dict) else 0
            if seq and seq <= self._last_queued:
                return
            try:
                self._deliveries.put_nowait((event, seq))
                if seq:
                    self._last_queued = seq
            except asyncio.QueueFull:
                self._reconnecting_overflow = True
                logger.warning("[photon-v2] Delivery queue full; reconnecting stream from cursor %d", self._cursor)
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(sio.disconnect())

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
        self._release_platform_lock()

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
                    await asyncio.to_thread(_save_cursor, seq)

    async def _fetch_attachment_meta(self, attachment_id: str) -> tuple[str, str]:
        """Return ``(filename, content_type)`` from `GET /attachments/{id}` (best-effort)."""
        try:
            resp = await self._request_with_retry("GET", f"/projects/{self._project_id}/attachments/{attachment_id}")
            if resp.status_code == 200:
                meta = resp.json() or {}
                fname = str(meta.get("filename") or meta.get("name") or "").strip()
                ctype = str(meta.get("contentType") or meta.get("mimeType") or "").strip()
                return fname, ctype
        except Exception:
            pass
        return "", ""

    async def _download_attachment(
        self,
        attachment_id: str,
        *,
        space_id: str = "",
        filename: str = "",
        mime: str = "",
        is_voice: bool = False,
    ) -> tuple[Optional[str], str, str, bool]:
        """Download attachment bytes into Hermes media cache. Returns ``(cached_path, mime, filename, suppressed)``."""
        if not filename or not mime:
            meta_name, meta_mime = await self._fetch_attachment_meta(attachment_id)
            filename = filename or meta_name
            mime = mime or meta_mime

        if space_id and self._is_recent_richlink_preview(space_id, filename):
            logger.debug("[photon-v2] suppressing rich-link preview attachment: %s", filename)
            return None, mime or "application/octet-stream", filename, True

        for attempt in range(4):
            try:
                resp = await self._request_with_retry(
                    "GET",
                    f"/projects/{self._project_id}/attachments/{attachment_id}/content",
                    max_attempts=1,
                )
                if resp.status_code == 200 and resp.content:
                    ctype = (resp.headers.get("content-type") or mime or "application/octet-stream").split(";")[0].strip()
                    fname = filename or _filename_from_disposition(resp.headers.get("content-disposition")) or f"attachment-{attachment_id[-8:]}"
                    if space_id and self._is_recent_richlink_preview(space_id, fname):
                        logger.debug("[photon-v2] suppressing rich-link preview attachment: %s", fname)
                        return None, ctype, fname, True
                    cached = await asyncio.to_thread(
                        _cache_downloaded_attachment,
                        resp.content,
                        mime=ctype,
                        name=fname,
                        is_voice=is_voice,
                    )
                    return cached, ctype, fname, False
                code, summary = _api_error_info(resp)
                if (resp.status_code in (202, 409, 425, 503) or code == "ATTACHMENT_NOT_READY") and attempt < 3:
                    await asyncio.sleep(_retry_delay_seconds(resp, attempt))
                    continue
                logger.warning("[photon-v2] Attachment download %s failed: %s", attachment_id, summary)
                return None, mime or "application/octet-stream", filename, False
            except Exception as exc:
                logger.warning("[photon-v2] Attachment download %s error: %s", attachment_id, exc)
                return None, mime or "application/octet-stream", filename, False
        return None, mime or "application/octet-stream", filename, False

    async def _fetch_reply_context(self, parent_message_id: str) -> Optional[str]:
        if not parent_message_id:
            return None
        cached = self._message_text_cache.get(parent_message_id)
        if cached:
            return cached
        try:
            resp = await self._request_with_retry("GET", f"/projects/{self._project_id}/messages/{parent_message_id}")
            if resp.status_code == 200:
                msg = resp.json() or {}
                content = msg.get("content") if isinstance(msg.get("content"), dict) else {}
                txt = str(content.get("text") or "").strip()
                if txt:
                    self._cache_msg_text(parent_message_id, txt)
                    return txt
        except Exception:
            pass
        return None

    async def _mark_space_read(self, space_id: str, actor_id: str, message_id: str) -> None:
        """OpenAPI-exact `POST /v1/projects/{id}/spaces/{spaceId}/read?actorId=...` (no body)."""
        if not self._read_receipts or not space_id:
            return
        try:
            params = {"actorId": actor_id} if actor_id else None
            resp = await self._request_with_retry(
                "POST",
                f"/projects/{self._project_id}/spaces/{space_id}/read",
                params=params,
                idempotency_key=f"read:{message_id}",
                max_attempts=2,
            )
            if resp.status_code >= 400:
                _, summary = _api_error_info(resp)
                logger.debug("[photon-v2] markSpaceRead ignored for %s: %s", space_id, summary)
        except Exception as exc:
            logger.debug("[photon-v2] markSpaceRead error for %s: %s", space_id, exc)

    def _sender_allowed(self, handle: str) -> bool:
        if self._allow_all_users or not self._allowed_handles:
            return True
        return _normalize_handle(handle) in self._allowed_handles

    async def _extract_content(
        self,
        content: Any,
        *,
        space_id: str = "",
        parent_message_id: Optional[str] = None,
    ) -> tuple[str, list[str], list[str], MessageType]:
        """Extract ``(text, media_urls, media_types, message_type)`` from a Photon 2.0 content object."""
        if not isinstance(content, dict):
            return "", [], [], MessageType.TEXT
        ctype = str(content.get("type") or "").lower()

        if ctype == "text":
            return str(content.get("text") or ""), [], [], MessageType.TEXT

        if ctype == "message.update":
            inner = content.get("content")
            if isinstance(inner, dict):
                return await self._extract_content(inner, space_id=space_id, parent_message_id=parent_message_id)
            return "", [], [], MessageType.TEXT

        if ctype in ("attachment", "voice", "sticker"):
            att_id = str(content.get("attachmentId") or "").strip()
            meta = content.get("metadata") if isinstance(content.get("metadata"), dict) else {}
            caption_raw = meta.get("caption")
            caption = str(caption_raw.get("text") if isinstance(caption_raw, dict) else (caption_raw or "")).strip()
            is_voice = ctype == "voice"
            voice_meta = meta.get("voice") if isinstance(meta.get("voice"), dict) else {}
            transcript = str(voice_meta.get("transcript") or "").strip() if is_voice else ""
            lead_text = caption or transcript
            if att_id:
                cached, mime, fname, suppressed = await self._download_attachment(
                    att_id,
                    space_id=space_id,
                    is_voice=is_voice,
                )
                if suppressed:
                    return "", [], [], MessageType.TEXT
                if cached:
                    mtype = MessageType.VOICE if is_voice else (
                        MessageType.PHOTO if (ctype == "sticker" or mime.startswith("image/")) else (
                            MessageType.AUDIO if mime.startswith("audio/") else (
                                MessageType.VIDEO if mime.startswith("video/") else MessageType.DOCUMENT
                            )
                        )
                    )
                    return lead_text, [cached], [mime], mtype
                fallback = lead_text or (f"[Photon voice note received: {fname or att_id}]" if is_voice else f"[Photon attachment received: {fname or att_id}]")
                return fallback, [], [], MessageType.TEXT
            return lead_text, [], [], MessageType.TEXT

        if ctype == "group":
            parts = content.get("parts") or []
            texts: list[str] = []
            urls: list[str] = []
            mimes: list[str] = []
            mtype = MessageType.TEXT
            for part in parts:
                pt, pu, pm, pmt = await self._extract_content(part, space_id=space_id, parent_message_id=parent_message_id)
                if pt:
                    texts.append(pt)
                urls.extend(pu)
                mimes.extend(pm)
                if pmt != MessageType.TEXT and mtype == MessageType.TEXT:
                    mtype = pmt
            return "\n".join(texts), urls, mimes, mtype

        if ctype == "poll.vote":
            raw_ids = content.get("optionIds") if isinstance(content.get("optionIds"), list) else []
            opt_map = self._poll_options.get(parent_message_id or "") or {}
            chosen = [opt_map.get(str(oid), str(oid)).strip() for oid in raw_ids if str(oid).strip()]
            return ", ".join(chosen), [], [], MessageType.TEXT

        return "", [], [], MessageType.TEXT

    async def _handle_event(self, event: dict[str, Any]) -> None:
        if str(event.get("type") or "") != "message.received":
            return
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        msg = data.get("object") if isinstance(data.get("object"), dict) else data
        if not isinstance(msg, dict):
            return

        msg_id = str(msg.get("id") or event.get("id") or "")
        if msg_id and (self._dedup.is_duplicate(msg_id) or msg_id in self._sent_message_ids):
            return
        if msg.get("status") not in (None, "received"):
            return

        sent_by = msg.get("sentBy") if isinstance(msg.get("sentBy"), dict) else {}
        received_by = msg.get("receivedBy") if isinstance(msg.get("receivedBy"), dict) else {}
        space = msg.get("space") if isinstance(msg.get("space"), dict) else {}

        # Only answer human messages addressed to our agent line (never echo self or other agents).
        if sent_by.get("kind") != "human" or received_by.get("kind") != "agent":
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
        space_kind = str(space.get("kind") or "direct").lower()
        if not space_id or not agent_user_id:
            return
        self._remember_space(space_id, agent_user_id, space_kind)

        content = msg.get("content")
        # Ignore non-turn control content (typing, read receipts, deletions)
        ctype = str(content.get("type") or "").lower() if isinstance(content, dict) else ""
        if ctype in ("typing", "message.read", "message.delete"):
            return

        chat_type = "group" if space_kind == "group" else "dm"
        parent_id = msg.get("parentMessageId")
        reply_to_id = str(parent_id) if isinstance(parent_id, str) and parent_id else None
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

        # Reactions: always fan out to BasePlatformAdapter._reaction_handler, and only turn
        # into a conversation turn when the human reacted to one of OUR sent messages.
        if ctype == "reaction" and isinstance(content, dict):
            emoji = str(content.get("reaction") or "").strip()
            if not emoji:
                return
            action = "removed" if str(content.get("action") or "").lower() == "remove" else "added"
            reaction_handler = getattr(self, "_reaction_handler", None)
            if reaction_handler is not None:
                try:
                    await reaction_handler({
                        "platform": "photon",
                        "event_name": f"reaction:{action}",
                        "reaction": emoji,
                        "user_id": sender_handle,
                        "item_user_id": agent_user_id if (reply_to_id and reply_to_id in self._sent_message_ids) else None,
                        "channel_id": space_id,
                        "message_ts": reply_to_id or msg_id,
                        "event_ts": str(msg.get("createdAt") or ""),
                        "raw_event": event,
                    })
                except Exception:
                    logger.debug("[photon-v2] reaction hook forwarding failed", exc_info=True)
            if action != "added" or not (reply_to_id and reply_to_id in self._sent_message_ids):
                return
            reply_to_text = await self._fetch_reply_context(reply_to_id)
            ev = MessageEvent(
                text=f"reaction:added:{emoji}",
                message_type=MessageType.TEXT,
                source=source,
                message_id=msg_id or None,
                reply_to_message_id=reply_to_id,
                reply_to_text=reply_to_text,
                reply_to_is_own_message=True,
                raw_message=event,
                timestamp=_parse_iso_ts(msg.get("createdAt")),
            )
            await self.handle_message(ev)
            return

        text, media_urls, media_types, mtype = await self._extract_content(
            content,
            space_id=space_id,
            parent_message_id=reply_to_id,
        )
        if not text.strip() and not media_urls:
            return
        if msg_id:
            self._remember_inbound_id(space_id, msg_id)
        if msg_id and text.strip():
            self._cache_msg_text(msg_id, text.strip())
        if text and _URL_RE.search(text):
            self._recent_url_by_space[space_id] = time.monotonic()

        if chat_type == "group" and self._require_mention and ctype != "poll.vote":
            if not any(pat.search(text or "") for pat in self._mention_patterns):
                return

        asyncio.create_task(self._mark_space_read(space_id, agent_user_id, msg_id or uuid.uuid4().hex))

        reply_to_text = await self._fetch_reply_context(reply_to_id) if reply_to_id else None
        ev = MessageEvent(
            text=text,
            message_type=mtype,
            source=source,
            message_id=msg_id or None,
            reply_to_message_id=reply_to_id,
            reply_to_text=reply_to_text,
            reply_to_is_own_message=bool(reply_to_id and reply_to_id in self._sent_message_ids),
            media_urls=media_urls,
            media_types=media_types,
            raw_message=event,
            timestamp=_parse_iso_ts(msg.get("createdAt")),
        )
        await self.handle_message(ev)

    async def _resolve_space_and_sender(self, target: str) -> tuple[Optional[str], Optional[str]]:
        """Resolve ``target`` (either `pho_spc_...` or a recipient E.164/email handle) to ``(space_id, sender_id)``."""
        if target.startswith("pho_spc_"):
            sender_id = self._space_senders.get(target)
            if sender_id:
                return target, sender_id
            if not self._agent_handle:
                return target, None
            uid = await self._get_or_create_user(self._agent_handle)
            if uid:
                self._remember_space(target, uid)
            return target, uid

        # Bare handle (dedicated-line outbound): resolve agent + recipient users, then createOrGetSpace.
        if not self._agent_handle:
            return None, None
        agent_id = await self._get_or_create_user(self._agent_handle)
        peer_id = await self._get_or_create_user(target)
        if not (agent_id and peer_id):
            return None, None
        try:
            resp = await self._request_with_retry(
                "POST",
                f"/projects/{self._project_id}/spaces",
                idempotency_key=f"space:{agent_id}:{peer_id}",
                json_body={"platform": "imessage", "participantIds": [agent_id, peer_id]},
            )
            if resp.status_code < 400:
                sp = resp.json() or {}
                sid = str(sp.get("id") or "")
                if sid:
                    self._remember_space(sid, agent_id, str(sp.get("kind") or "direct"))
                    return sid, agent_id
        except Exception as exc:
            logger.debug("[photon-v2] createOrGetSpace failed: %s", exc)
        return None, None

    async def _get_or_create_user(self, handle: str) -> Optional[str]:
        try:
            resp = await self._request_with_retry(
                "POST",
                f"/projects/{self._project_id}/users",
                json_body={"handle": _normalize_handle(handle), "platform": "imessage"},
            )
            if resp.status_code < 400:
                u = resp.json() or {}
                return str(u.get("id") or "") or None
        except Exception as exc:
            logger.debug("[photon-v2] createOrGetUser failed: %s", exc)
        return None

    async def _send_content(
        self,
        chat_id: str,
        content: dict[str, Any],
        *,
        reply_to: Optional[str] = None,
        force_parent: bool = False,
        idempotency_key: Optional[str] = None,
        clear_typing: bool = True,
    ) -> SendResult:
        space_id, sender_id = await self._resolve_space_and_sender(chat_id)
        if not (space_id and sender_id):
            return SendResult(
                success=False,
                error="No Photon agent senderId known for this space yet (text the line first or set PHOTON_AGENT_HANDLE).",
            )
        if clear_typing and space_id in self._typing_active and content.get("type") != "typing":
            self._typing_active.discard(space_id)
        body: dict[str, Any] = {
            "spaceId": space_id,
            "senderId": sender_id,
            "content": content,
        }
        # Only attach parentMessageId for reactions/deletes or group-chat replies; 1:1 DMs stay in main thread.
        if reply_to and (force_parent or self._space_kinds.get(space_id) == "group"):
            body["parentMessageId"] = reply_to
        key = idempotency_key or f"hermes-{uuid.uuid4().hex}"
        try:
            resp = await self._request_with_retry(
                "POST",
                f"/projects/{self._project_id}/messages",
                idempotency_key=key,
                json_body=body,
            )
            if resp.status_code >= 400:
                code, summary = _api_error_info(resp)
                if content.get("type") != "typing":
                    logger.warning("[photon-v2] sendMessage (%s) failed: %s", content.get("type"), summary)
                return SendResult(success=False, error=summary, raw_response={"code": code})
            data = resp.json() or {}
            mid = str(data.get("id") or "")
            if mid:
                self._remember_sent_id(mid)
                if content.get("type") == "text" and isinstance(content.get("text"), str):
                    self._cache_msg_text(mid, content["text"])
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

    async def _upload_attachment(
        self,
        file_path: str,
        *,
        filename_override: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        """Upload a local file via `multipart/related` `POST /v1/projects/{id}/attachments`."""
        safe = self.validate_media_delivery_path(str(file_path))
        if not safe:
            return None, f"Refusing unsafe or missing file path: {file_path}"
        path = Path(safe)
        try:
            raw = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            return None, str(exc)
        display_name = Path(filename_override).name if filename_override else path.name
        mime = mimetypes.guess_type(display_name)[0] or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body, ctype = _build_multipart_related(raw, content_type=mime, filename=display_name)
        try:
            resp = await self._request_with_retry(
                "POST",
                f"/projects/{self._project_id}/attachments",
                idempotency_key=f"att-{uuid.uuid4().hex}",
                content_type=ctype,
                content=body,
            )
            if resp.status_code >= 400:
                _, summary = _api_error_info(resp)
                return None, summary
            att = resp.json() or {}
            att_id = str(att.get("id") or att.get("attachmentId") or "")
            if not att_id:
                return None, "Photon uploadAttachment returned no attachment id"
            return att_id, None
        except Exception as exc:
            return None, str(exc)

    async def _upload_and_send_file(
        self,
        chat_id: str,
        file_path: str,
        *,
        content_type_tag: str = "attachment",
        filename_override: Optional[str] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        att_id, err = await self._upload_attachment(file_path, filename_override=filename_override)
        if err or not att_id:
            return SendResult(success=False, error=err or "attachment upload failed")
        res = await self._send_content(
            chat_id,
            {"type": content_type_tag, "attachmentId": att_id},
            reply_to=reply_to,
        )
        # If native voice/sticker bubble isn't supported for this format, gracefully fall back to attachment.
        if not res.success and content_type_tag != "attachment":
            res = await self._send_content(
                chat_id,
                {"type": "attachment", "attachmentId": att_id},
                reply_to=reply_to,
            )
        if res.success and caption and caption.strip():
            await self.send(chat_id, caption)
        return res

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        return await self._upload_and_send_file(chat_id, image_path, content_type_tag="attachment", caption=caption, reply_to=reply_to)

    async def send_image(self, chat_id: str, image_url: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        if Path(image_url).is_file():
            return await self._upload_and_send_file(chat_id, image_url, content_type_tag="attachment", caption=caption, reply_to=reply_to)
        if image_url.lower().startswith(("http://", "https://")):
            try:
                local_path = await cache_image_from_url(image_url)
                return await self._upload_and_send_file(chat_id, local_path, content_type_tag="attachment", caption=caption, reply_to=reply_to)
            except Exception:
                pass
        text = f"{caption}\n{image_url}".strip() if caption else image_url
        return await self.send(chat_id, text, reply_to=reply_to)

    async def send_voice(self, chat_id: str, audio_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        return await self._upload_and_send_file(chat_id, audio_path, content_type_tag="voice", caption=caption, reply_to=reply_to)

    async def send_video(self, chat_id: str, video_path: str, caption: Optional[str] = None, reply_to: Optional[str] = None, **kwargs) -> SendResult:
        return await self._upload_and_send_file(chat_id, video_path, content_type_tag="attachment", caption=caption, reply_to=reply_to)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        **kwargs,
    ) -> SendResult:
        return await self._upload_and_send_file(
            chat_id,
            file_path,
            content_type_tag="attachment",
            filename_override=file_name,
            caption=caption,
            reply_to=reply_to,
        )

    async def send_sticker(self, chat_id: str, sticker_path: str, reply_to: Optional[str] = None) -> SendResult:
        return await self._upload_and_send_file(chat_id, sticker_path, content_type_tag="sticker", reply_to=reply_to)

    async def send_typing(self, chat_id: str, metadata: Optional[dict[str, Any]] = None) -> None:
        """Send OpenAPI-exact `SendTypingContent` (`{"type": "typing", "active": true}`) via `sendMessage`."""
        now = time.monotonic()
        if now - self._last_typing_at.get(chat_id, 0.0) < _TYPING_COOLDOWN_SECONDS:
            return
        self._last_typing_at[chat_id] = now
        self._typing_active.add(chat_id)
        await self._send_content(
            chat_id,
            {"type": "typing", "active": True},
            clear_typing=False,
        )

    async def stop_typing(self, chat_id: str) -> None:
        """Explicitly clear the iMessage typing indicator (`{"type": "typing", "active": false}`)."""
        if chat_id not in self._typing_active:
            return
        self._typing_active.discard(chat_id)
        await self._send_content(
            chat_id,
            {"type": "typing", "active": False},
            clear_typing=False,
        )

    def _reactions_enabled(self) -> bool:
        return _get_scoped_secret("PHOTON_REACTIONS", "false").strip().lower() in {"true", "1", "yes", "on"}

    async def send_reaction(self, chat_id: str, message_id: str, emoji: str) -> SendResult:
        """Send a reaction via `SendReactionContent` (`parentMessageId` required; gracefully reports unsupported on Beta)."""
        if not (message_id and emoji):
            return SendResult(success=False, error="message_id and emoji are required")
        return await self._send_content(
            chat_id,
            {"type": "reaction", "reaction": emoji.strip()},
            reply_to=message_id,
            force_parent=True,
        )

    async def _add_reaction(self, chat_id: str, message_id: str, emoji: str) -> bool:
        res = await self.send_reaction(chat_id, message_id, emoji)
        return res.success

    async def _remove_reaction(self, chat_id: str, message_id: str) -> bool:
        # Photon 2.0 Beta SendReactionContent has no reaction-remove action yet (`action: {not: {}}`).
        return False

    async def add_reaction(self, chat_id: str, emoji: str, message_id: Optional[str] = None) -> dict[str, Any]:
        target = message_id or self._last_inbound_by_chat.get(chat_id)
        if not target:
            return {"success": False, "error": "no message to react to — pass message_id"}
        res = await self.send_reaction(chat_id, target, emoji)
        if not res.success:
            return {"success": False, "error": res.error or "reaction failed"}
        return {"success": True, "message_id": target}

    async def remove_reaction(self, chat_id: str, message_id: Optional[str] = None) -> dict[str, Any]:
        return {"success": False, "error": "Photon 2.0 Beta does not support retracting reactions yet"}

    async def on_processing_start(self, event: MessageEvent) -> None:
        if not self._reactions_enabled():
            return
        chat_id = getattr(event.source, "chat_id", None)
        message_id = getattr(event, "message_id", None)
        if chat_id and message_id:
            await self._add_reaction(chat_id, message_id, "\U0001f440")

    async def send_profile_share(self, chat_id: str) -> SendResult:
        """Share the agent's iMessage contact profile (`SendProfileContent`)."""
        return await self._send_content(chat_id, {"type": "profile"})

    async def send_clarify(
        self,
        chat_id: str,
        question: str,
        choices: Optional[list],
        clarify_id: str,
        session_key: str = "",
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Try native `SendPollContent` when choices are given; fall back to base numbered text + text capture."""
        clean_choices = [str(c).strip() for c in (choices or []) if str(c).strip()]
        if not clean_choices:
            return await super().send_clarify(chat_id, question, choices, clarify_id, session_key, metadata)
        from approval.clarify_gateway import mark_awaiting_text

        mark_awaiting_text(clarify_id)
        opt_items = [{"id": f"opt_{i}", "text": c} for i, c in enumerate(clean_choices, 1)]
        poll_res = await self._send_content(
            chat_id,
            {
                "type": "poll",
                "question": (question or "").strip() or "Choose an option",
                "options": opt_items,
            },
        )
        if poll_res.success:
            if poll_res.message_id:
                self._remember_poll_options(poll_res.message_id, {o["id"]: o["text"] for o in opt_items})
            return poll_res
        return await super().send_clarify(chat_id, question, clean_choices, clarify_id, session_key, metadata)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        if chat_id.startswith("pho_spc_"):
            try:
                resp = await self._request_with_retry("GET", f"/projects/{self._project_id}/spaces/{chat_id}")
                if resp.status_code == 200:
                    sp = resp.json() or {}
                    kind = str(sp.get("kind") or "direct").lower()
                    return {"name": str(sp.get("name") or chat_id), "type": "group" if kind == "group" else "dm"}
            except Exception:
                pass
        return {"name": chat_id, "type": "group" if self._space_kinds.get(chat_id) == "group" else "dm"}


async def standalone_send_v2(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    media_files: Optional[list[Any]] = None,
) -> dict[str, Any]:
    """Out-of-process Photon 2.0 send for cron & `hermes send` (zero sidecar required)."""
    adapter = PhotonV2Adapter(pconfig)
    try:
        last_id: Optional[str] = None
        if message:
            res = await adapter.send(chat_id, message)
            if not res.success:
                return send_error(res.error or "Photon v2 send failed")
            last_id = res.message_id
        for item in media_files or []:
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                raw_path, is_voice = item[0], bool(item[1])
            else:
                raw_path, is_voice = item, False
            safe_path = BasePlatformAdapter.validate_media_delivery_path(str(raw_path))
            if not safe_path:
                logger.warning("[photon-v2] standalone send skipping unsafe or missing path")
                continue
            mime = (mimetypes.guess_type(Path(safe_path).name)[0] or "").lower()
            if is_voice or mime.startswith("audio/"):
                res = await adapter.send_voice(chat_id, safe_path)
            else:
                res = await adapter.send_document(chat_id, safe_path)
            if not res.success:
                return send_error(res.error or f"Photon v2 media send failed for {safe_path}")
            last_id = res.message_id or last_id
        return {"success": True, "message_id": last_id}
    finally:
        await adapter.disconnect()
