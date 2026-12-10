"""Shared native Interfrange state: thread registry, fences, in-process event bus, and host-scoped RPC."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .auth import companion_data_dir

logger = logging.getLogger("tui_gateway.frange.state")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class ThreadRegistry:
    """Thread <-> Session registry backed by ``~/.hermes-companion/threads.json``."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (companion_data_dir() / "threads.json")
        self._lock = threading.Lock()
        self._by_thread: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and isinstance(item.get("threadId"), str):
                        self._by_thread[item["threadId"]] = dict(item)
        except Exception:
            logger.debug("Could not load threads.json", exc_info=True)

    def _save_locked(self) -> None:
        try:
            _atomic_write_json(self._path, list(self._by_thread.values()))
        except Exception:
            logger.debug("Could not persist threads.json", exc_info=True)

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._by_thread.values()]

    def get(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._by_thread.get(thread_id)
            return dict(row) if row else None

    def by_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            for row in self._by_thread.values():
                if row.get("sessionId") == session_id:
                    return dict(row)
        return None

    def put(self, record: dict[str, Any]) -> dict[str, Any]:
        tid = str(record.get("threadId") or "").strip()
        if not tid:
            raise ValueError("threadId required")
        with self._lock:
            merged = dict(self._by_thread.get(tid) or {})
            merged.update(record)
            self._by_thread[tid] = merged
            self._save_locked()
            return dict(merged)

    def set_fusion(self, session_id: str, fusion: dict[str, Any] | None) -> None:
        with self._lock:
            changed = False
            for row in self._by_thread.values():
                if row.get("sessionId") == session_id or row.get("threadId") == session_id:
                    if fusion is None:
                        row.pop("fusion", None)
                    else:
                        row["fusion"] = fusion
                    changed = True
            if changed:
                self._save_locked()

    def remove(self, thread_id: str) -> bool:
        with self._lock:
            existed = self._by_thread.pop(thread_id, None) is not None
            if existed:
                self._save_locked()
            return existed


def unwrap_event_frame(frame: dict[str, Any]) -> dict[str, Any]:
    """Unwrap JSON-RPC 2.0 event notifications ``{"jsonrpc":"2.0","method":"event","params":{...}}``."""
    if frame.get("method") == "event" and isinstance(frame.get("params"), dict):
        return frame["params"]
    return frame


class FrangeEventTransport:
    """In-process transport attached to the host-scoped ``AuthorityConnection``.

    Receives every gateway event & HITL server request across the default profile
    and all multiplexed sibling bot profiles, fanning them out to active AG-UI turn
    listeners and pending request waiters with zero WebSocket hops.
    """

    desktop_local = True

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._pending_requests: dict[str, dict[str, Any]] = {}
        self._answer_callback: Callable[[dict[str, Any]], None] | None = None

    def on_frame(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(cb)

        def _off() -> None:
            with self._lock:
                try:
                    self._listeners.remove(cb)
                except ValueError:
                    pass

        return _off

    def set_answer_callback(self, cb: Callable[[dict[str, Any]], None]) -> None:
        self._answer_callback = cb

    def pending_requests(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._pending_requests.values())
        if session_id:
            items = [r for r in items if r.get("sessionId") == session_id]
        return items

    def answer_request(self, req_id: str, result: Any) -> bool:
        with self._lock:
            item = self._pending_requests.pop(req_id, None)
        if item is None:
            return False
        cb = self._answer_callback
        if callable(cb):
            cb({"id": req_id, "result": result})
        return True

    def write(self, frame: Any) -> bool:
        data: dict[str, Any] | None = None
        if isinstance(frame, dict):
            data = frame
        else:
            try:
                text = frame.decode("utf-8", errors="ignore") if isinstance(frame, (bytes, bytearray)) else str(frame)
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                return True
        if data is None:
            return True

        # Server -> client HITL request (has `id` + `method`)
        if "method" in data and data.get("id") is not None and "result" not in data and "error" not in data:
            req_id = str(data["id"])
            params = data.get("params") if isinstance(data.get("params"), dict) else {}
            sid = str(params.get("session_id") or data.get("session_id") or "")
            with self._lock:
                self._pending_requests[req_id] = {
                    "id": req_id,
                    "method": str(data["method"]),
                    "sessionId": sid,
                    "params": params,
                    "createdAt": int(time.time() * 1000),
                }

        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(data)
            except Exception:
                logger.debug("FrangeEventTransport listener error", exc_info=True)
        # Returning True is mandatory: FanoutTransport._drain detaches any peer whose write() is falsy.
        return True

    def close(self) -> None:
        with self._lock:
            self._listeners.clear()


class RpcError(RuntimeError):
    def __init__(self, message: str, *, code: int = -32000, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data or {}


_ERROR_HINTS: dict[str, str] = {
    "unknown_execution": "A previous turn was interrupted when Hermes restarted. Retry your message (or send /discard to clear the paused turn).",
    "session_busy": "Hermes is still finishing a reply in this chat — wait a moment or tap Stop first.",
    "stale_generation": "This conversation updated in another window — please resend your message.",
    "revision_conflict": "This conversation changed in another window — please try again.",
    "not_found": "Conversation not found — it may have been deleted or archived.",
    "profile_mismatch": "Profile mismatch on this session — reopen the bot chat and try again.",
    "runtime_draining": "Hermes is restarting right now — try again in a few seconds.",
}


def friendly_error_message(exc: BaseException) -> str:
    """Format an RPC / runtime error into clear, actionable Interfrange UI copy (keeping the code for debugging)."""
    raw = str(exc).strip() or exc.__class__.__name__
    low = raw.lower()
    data = getattr(exc, "data", None)
    detail = ""
    if isinstance(data, dict):
        field = str(data.get("field") or "").strip()
        reason = str(data.get("reason") or data.get("detail") or "").strip()
        extra = ", ".join(x for x in (reason, f"field={field}" if field else "") if x)
        if extra:
            detail = f" ({extra})"

    for key, hint in _ERROR_HINTS.items():
        if key in low:
            return f"{hint} [{key}{detail}]"
    if "permission_denied" in low:
        return f"Permission denied on this session — try reopening the thread. [permission_denied{detail}]"
    return f"{raw}{detail}" if detail and detail not in raw else raw


_BOUND_RUNNER: Any = None
_AUTH_CONN: Any = None
_TRANSPORT = FrangeEventTransport()
_REGISTRY = ThreadRegistry()
_FENCES_LOCK = threading.Lock()
_FENCES: dict[str, tuple[int, int]] = {}  # session_id -> (revision, execution_generation)
_SUBSCRIBED_LOCK = threading.Lock()
_SUBSCRIBED: set[tuple[str, str]] = set()  # (profile_or_default, session_id)
_TOOL_RESULTS_LOCK = threading.Lock()
_TOOL_RESULTS: dict[str, dict[str, str]] = {}  # session_id -> {tool_call_id: content}


def get_registry() -> ThreadRegistry:
    return _REGISTRY


def get_transport() -> FrangeEventTransport:
    return _TRANSPORT


def get_runner() -> Any:
    return _BOUND_RUNNER


def learn_fences(session_id: str, src: Any) -> None:
    if not session_id or not isinstance(src, dict):
        return
    with _FENCES_LOCK:
        prev_rev, prev_gen = _FENCES.get(session_id, (0, 0))
        rev = src.get("revision")
        gen = src.get("execution_generation")
        new_rev = max(prev_rev, int(rev)) if isinstance(rev, (int, float)) else prev_rev
        new_gen = max(prev_gen, int(gen)) if isinstance(gen, (int, float)) else prev_gen
        _FENCES[session_id] = (new_rev, new_gen)


def get_fences(session_id: str) -> tuple[int, int]:
    with _FENCES_LOCK:
        return _FENCES.get(session_id, (0, 0))


def store_tool_results(session_id: str, mapping: dict[str, str]) -> None:
    if not session_id or not mapping:
        return
    with _TOOL_RESULTS_LOCK:
        bucket = _TOOL_RESULTS.setdefault(session_id, {})
        bucket.update(mapping)
        # Keep memory bounded to last 64 sessions
        if len(_TOOL_RESULTS) > 64:
            oldest = next(iter(_TOOL_RESULTS))
            if oldest != session_id:
                _TOOL_RESULTS.pop(oldest, None)


def get_tool_result(session_id: str, tool_call_id: str) -> str | None:
    with _TOOL_RESULTS_LOCK:
        return (_TOOL_RESULTS.get(session_id) or {}).get(tool_call_id)


def bind_runner(runner: Any) -> None:
    global _BOUND_RUNNER, _AUTH_CONN
    _BOUND_RUNNER = runner
    _AUTH_CONN = None
    with _SUBSCRIBED_LOCK:
        _SUBSCRIBED.clear()


def mark_subscribed(session_id: str, *, profile: str | None = None) -> None:
    if not session_id:
        return
    with _SUBSCRIBED_LOCK:
        _SUBSCRIBED.add((profile or "default", session_id))


def _is_fanout_attached(session_id: str, profile: str | None) -> bool:
    conn, transport = ensure_authority_connection()
    if conn is None:
        return False
    target = conn
    if profile and profile != "default":
        try:
            routed = conn._sibling_for(profile)
            if routed is not None:
                target = routed
        except Exception:
            return False
    if session_id not in getattr(target, "subscriptions", {}):
        return False
    live = getattr(getattr(target, "authority", None), "sessions", {}).get(session_id)
    if live is None:
        return False
    stream = getattr(live, "event_stream", None)
    fanout = getattr(stream, "fanout", None)
    return bool(fanout is not None and fanout.contains(transport))


def enable_live_reasoning_if_unset(session_id: str, *, profile: str | None = None) -> None:
    """Ensure ``live.show_reasoning`` is enabled for Interfrange-driven sessions (including Telegram and
    legacy CLI-source bot chats) whenever ``display.show_reasoning`` is on in config."""
    conn, _ = ensure_authority_connection()
    if conn is None or not session_id:
        return
    target = conn
    if profile and profile != "default":
        try:
            routed = conn._sibling_for(profile)
            if routed is not None:
                target = routed
        except Exception:
            return
    live = getattr(getattr(target, "authority", None), "sessions", {}).get(session_id)
    if live is None or getattr(live, "show_reasoning", None) is not None:
        return
    try:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
        disp = cfg.get("display") if isinstance(cfg.get("display"), dict) else {}
        if disp.get("show_reasoning", True) is not False:
            live.show_reasoning = True
    except Exception:
        live.show_reasoning = True


async def ensure_subscribed(session_id: str, *, profile: str | None = None, force: bool = False) -> None:
    """Guarantee ``AuthorityConnection`` holds an active fanout subscription for ``session_id``."""
    key = (profile or "default", session_id)
    if not force:
        with _SUBSCRIBED_LOCK:
            cached = key in _SUBSCRIBED
        if cached and _is_fanout_attached(session_id, profile):
            enable_live_reasoning_if_unset(session_id, profile=profile)
            return
    resumed = await dispatch_rpc(
        "session.resume",
        {"session_id": session_id, "omit_messages": True},
        profile=profile,
    )
    if isinstance(resumed, dict):
        learn_fences(session_id, resumed)
    mark_subscribed(session_id, profile=profile)
    enable_live_reasoning_if_unset(session_id, profile=profile)


def ensure_authority_connection() -> tuple[Any, FrangeEventTransport]:
    global _AUTH_CONN
    runner = _BOUND_RUNNER
    authority = getattr(runner, "session_authority", None) if runner is not None else None
    if authority is None:
        return None, _TRANSPORT
    if _AUTH_CONN is not None and getattr(_AUTH_CONN, "authority", None) is authority:
        return _AUTH_CONN, _TRANSPORT

    from gateway.session_controls import AuthorityConnection
    caps = sorted({
        "session:create",
        "session:read",
        "session:submit",
        "session:control",
        "session:approve",
        "session:respond",
        "session:end",
        "session:reset",
        "session:start",
        "session:operator",
        "http:owner",
        "profiles:create",
        "groups:read",
        "groups:write",
    })

    try:
        from gateway.owner_identity import host_owner_subject
        owner_uid = host_owner_subject()
    except Exception:
        owner_uid = "frange"

    _AUTH_CONN = AuthorityConnection(
        authority,
        _TRANSPORT,
        {
            "user_id": owner_uid,
            "provider": "session-token",
            "profile_id": getattr(authority, "profile_id", ""),
            "capabilities": caps,
            "native_bootstrap": True,
            # `host` scope enables sibling profile dispatch for all 16 bots!
            "profile_scope": "host",
        },
        operator=True,
    )

    def _deliver_answer(frame: dict[str, Any]) -> None:
        conn = _AUTH_CONN
        if conn is not None and hasattr(conn, "on_response"):
            try:
                conn.on_response(frame)
            except Exception:
                logger.debug("Failed forwarding HITL response", exc_info=True)

    _TRANSPORT.set_answer_callback(_deliver_answer)

    try:
        native_map = getattr(authority, "_native_legacy_transports", None)
        if isinstance(native_map, dict):
            native_map[_AUTH_CONN.actor.transport_id] = _AUTH_CONN.actor
    except Exception:
        pass
    return _AUTH_CONN, _TRANSPORT


def _on_frame_learn(frame: dict[str, Any]) -> None:
    ev = unwrap_event_frame(frame)
    sid = ev.get("session_id")
    if isinstance(sid, str) and sid:
        learn_fences(sid, ev)
        payload = ev.get("payload")
        if isinstance(payload, dict):
            learn_fences(sid, payload)


_TRANSPORT.on_frame(_on_frame_learn)


async def dispatch_rpc(method: str, params: dict[str, Any] | None = None, *, profile: str | None = None) -> Any:
    """Invoke a gateway JSON-RPC method through the host-scoped ``AuthorityConnection``."""
    from tui_gateway import server as gw_server
    from tui_gateway.ws_legacy_fallback import dispatch_legacy

    p = dict(params or {})
    if profile and profile != "default" and "profile" not in p:
        p["profile"] = profile
    req = {"id": f"frange-{time.monotonic_ns()}", "method": method, "params": p}
    conn, transport = ensure_authority_connection()
    if conn is not None:
        from gateway.session_authorities import owner_scope
        with owner_scope(conn.authority):
            resp = await conn.dispatch(req)
            err = resp.get("error") if isinstance(resp, dict) else None
            if isinstance(err, dict) and err.get("code") == -32601 and method in getattr(gw_server, "_methods", {}):
                resp = await asyncio.to_thread(dispatch_legacy, gw_server, req, transport, conn.actor)
    else:
        resp = await asyncio.to_thread(gw_server.dispatch, req, transport)
    if not isinstance(resp, dict):
        return {}
    if resp.get("error"):
        err = resp["error"]
        if isinstance(err, dict):
            msg = str(err.get("message") or f"RPC {method} failed")
            code = int(err.get("code") or -32000)
            data = err.get("data") if isinstance(err.get("data"), dict) else {}
            raise RpcError(msg, code=code, data=data)
        raise RpcError(str(err))
    res = resp.get("result") if "result" in resp else resp
    sid = p.get("session_id")
    if isinstance(sid, str) and sid and isinstance(res, dict):
        learn_fences(sid, res)
    return res


async def resolve_unknown_executions(session_id: str, *, profile: str | None = None) -> bool:
    """Acknowledge any indeterminate ``unknown`` admission left behind by a gateway restart."""
    try:
        resumed = await dispatch_rpc(
            "session.resume",
            {"session_id": session_id, "omit_messages": True},
            profile=profile,
        )
    except Exception:
        return False
    if not isinstance(resumed, dict):
        return False
    learn_fences(session_id, resumed)
    pending = resumed.get("pending") if isinstance(resumed.get("pending"), list) else []
    resolved = False
    for row in pending:
        if not isinstance(row, dict) or row.get("status") != "unknown":
            continue
        aid = str(row.get("admission_id") or "").strip()
        gen = row.get("execution_generation")
        if not isinstance(gen, int):
            gen = int(resumed.get("execution_generation") or 0)
        if not aid:
            continue
        try:
            ack = await dispatch_rpc(
                "prompt.resolve_unknown",
                {"session_id": session_id, "admission_id": aid, "execution_generation": gen},
                profile=profile,
            )
            if isinstance(ack, dict):
                learn_fences(session_id, ack)
            resolved = True
        except Exception:
            pass
    return resolved


async def mutate_session(
    session_id: str,
    operation: str,
    payload: dict[str, Any],
    *,
    profile: str | None = None,
) -> dict[str, Any]:
    """Fenced ``session.mutate`` with automatic stale-fence retry and ``unknown_execution`` recovery."""

    async def _attempt() -> dict[str, Any]:
        rev, gen = get_fences(session_id)
        return await dispatch_rpc(
            "session.mutate",
            {
                "session_id": session_id,
                "request_id": str(uuid.uuid4()),
                "expected_revision": rev,
                "expected_generation": gen,
                "operation": operation,
                "payload": payload,
            },
            profile=profile,
        )

    async def _attempt_with_fences() -> dict[str, Any]:
        try:
            return await _attempt()
        except RpcError as exc:
            if isinstance(exc.data, dict) and ("revision" in exc.data or "execution_generation" in exc.data):
                learn_fences(session_id, exc.data)
                return await _attempt()
            raise

    try:
        await ensure_subscribed(session_id, profile=profile)
        res = await _attempt_with_fences()
    except RpcError as exc:
        msg = str(exc).lower()
        if "permission_denied" in msg or "subscription" in msg or "not found" in msg:
            await ensure_subscribed(session_id, profile=profile, force=True)
            res = await _attempt_with_fences()
        elif "unknown_execution" in msg and await resolve_unknown_executions(session_id, profile=profile):
            res = await _attempt_with_fences()
        else:
            raise
    if isinstance(res, dict):
        learn_fences(session_id, res)
    return res if isinstance(res, dict) else {}
