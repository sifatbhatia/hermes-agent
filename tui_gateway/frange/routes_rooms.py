"""Native Interfrange `/api/rooms*` routes backed directly by Hermes `groups.*` handlers.

Full 1:1 wire parity with the legacy Node bridge `apps/bridge/src/rooms.ts`:
- `GET /api/rooms` — room list with shaped camelCase `RoomSummary` + driver state
- `POST /api/rooms` — create room with validated roster & seatable check
- `POST /api/rooms/open` — `groups.state` + `groups.log` forward/backward/latest paging,
  projected `RoomTranscriptRow[]` (user/member/system/round/approval), `presence`, `pendingActions`, `paging`
- `POST /api/rooms/send` — inline attachment upload + `groups.send` + pre-commit refusal preservation
- `POST /api/rooms/attachment/upload` & `GET /api/rooms/attachment` + `/api/media/rm_*` (`groups.attachment.download`)
- `POST /api/rooms/control` — `stop` / `continue` / `retry` / `approve`
- `POST /api/rooms/members` — `groups.members.update` with `expected_revision` + conflict retry
- `POST /api/rooms/rename`, `POST /api/rooms/context`, `POST /api/rooms/disband`
- `GET /api/rooms/events` — SSE `event: groups.changed` stream
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
import time
import uuid
from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .cache import SwrCache
from .push_sse import FrangePushHub
from .routes_media import rewrite_agent_media
from .state import RpcError, dispatch_rpc, friendly_error_message

_DETAIL_CAP = 8_000
_DEFAULT_OPEN_LIMIT = 200
_MIN_MEMBERS = 1
_MAX_MEMBERS = 16
_MAX_ROOM_NAME = 120
_MAX_DISPLAY_NAME = 80
_MAX_PURPOSE_CHARS = 2_000
_MAX_NOTES_BYTES = 16 * 1024
_MAX_USER_TEXT_BYTES = 256 * 1024

_MEDIA_LOCK = threading.Lock()
_ROOM_MEDIA_INDEX: dict[str, dict[str, str]] = {}  # media_id -> {roomId, eventId, attachmentId, name, mime}


class _HttpError(RuntimeError):
    def __init__(self, status: int, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra or {}


def _num(val: Any, default: int | float = 0) -> int | float:
    return val if isinstance(val, (int, float)) and not isinstance(val, bool) else default


def _text(val: Any) -> str:
    return val if isinstance(val, str) else ""


def _color_index(room_id: str, member_id: str, palette_size: int = 8) -> int:
    s = f"{room_id}\0{member_id}"
    h = 2166136261
    for ch in s:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    return h % palette_size


def _member_str(member: dict[str, Any], key: str) -> str:
    v = member.get(key)
    return v if isinstance(v, str) else ""


def shape_member(member: dict[str, Any], room_id: str) -> dict[str, Any]:
    member_id = _member_str(member, "member_id") or _member_str(member, "profile") or _member_str(member, "handle")
    profile = _member_str(member, "profile") or member_id
    handle = _member_str(member, "handle") or profile.lower() or member_id
    display_name = _member_str(member, "display_name") or handle or member_id
    out: dict[str, Any] = {
        "memberId": member_id,
        "profile": profile,
        "handle": handle,
        "displayName": display_name,
        "colorIndex": _color_index(room_id, member_id),
    }
    if isinstance(member.get("target"), dict):
        out["target"] = member["target"]
    return out


def _room_state(room: dict[str, Any], driver: dict[str, Any] | None) -> str:
    if room.get("disbanded_at") is not None:
        return "disbanded"
    if not isinstance(driver, dict):
        return "unknown"
    if driver.get("blocked") is True:
        return "blocked"
    counts = driver.get("counts") if isinstance(driver.get("counts"), dict) else {}
    active_counts = any(
        k in ("queued", "running", "stopping", "indeterminate") and isinstance(v, (int, float)) and v > 0
        for k, v in counts.items()
    )
    ma = driver.get("member_activity")
    if driver.get("working") is True or (isinstance(ma, list) and len(ma) > 0) or active_counts:
        return "running"
    return "idle"


def shape_room(room: dict[str, Any], driver: dict[str, Any] | None = None) -> dict[str, Any]:
    room_id = str(room.get("room_id") or "")
    members = room.get("members") if isinstance(room.get("members"), list) else []
    out: dict[str, Any] = {
        "id": room_id,
        "roomId": room_id,
        "name": str(room.get("name") or ""),
        "members": [shape_member(m, room_id) for m in members if isinstance(m, dict)],
        "authorityGatewayId": str(room.get("authority_gateway_id") or ""),
        "authorityEpoch": int(_num(room.get("authority_epoch"), 0)),
        "revision": int(_num(room.get("revision"), 0)),
        "createdAt": _num(room.get("created_at"), 0),
        "updatedAt": _num(room.get("updated_at"), 0),
        "latestSeq": int(_num(room.get("latest_seq"), 0)),
        "disbandedAt": room["disbanded_at"] if isinstance(room.get("disbanded_at"), (int, float)) else None,
        "state": _room_state(room, driver),
    }
    if isinstance(driver, dict):
        out["driver"] = {
            "working": driver.get("working") is True,
            "blocked": driver.get("blocked") is True,
            "counts": driver.get("counts") if isinstance(driver.get("counts"), dict) else {},
        }
    return out


def _roster_lookup(room: dict[str, Any] | None, events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    roster: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("kind") != "room.members_changed":
            continue
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        for m in p.get("previous_members") or []:
            if isinstance(m, dict):
                mid = _member_str(m, "member_id")
                if mid and mid not in roster:
                    roster[mid] = m
        for m in p.get("members") or []:
            if isinstance(m, dict):
                mid = _member_str(m, "member_id")
                if mid:
                    roster[mid] = m
    for m in (room.get("members") if isinstance(room, dict) else None) or []:
        if isinstance(m, dict):
            mid = _member_str(m, "member_id")
            if mid:
                roster[mid] = m
    return roster


def _speaker_for(room_id: str, roster: dict[str, dict[str, Any]], member_id: str, actor: Any = None) -> dict[str, Any]:
    act = actor if isinstance(actor, dict) else {}
    member = roster.get(member_id) or (roster.get(act.get("id", "")) if isinstance(act.get("id"), str) else None)
    profile = _text(act.get("profile")) or (_member_str(member, "profile") if member else "") or member_id
    handle = (_member_str(member, "handle") if member else "") or profile.lower() or member_id
    display_name = (
        _text(act.get("display_name"))
        or (_member_str(member, "display_name") if member else "")
        or handle
        or member_id
    )
    return {
        "memberId": member_id,
        "profile": profile,
        "handle": handle,
        "displayName": display_name,
        "colorIndex": _color_index(room_id, member_id),
    }


def _cap_detail(text: str) -> str:
    return text if len(text) <= _DETAIL_CAP else f"{text[:_DETAIL_CAP - 1]}…"


def _detail_json(payload: Any) -> str:
    try:
        return _cap_detail(json.dumps(payload if isinstance(payload, dict) else {}, indent=2, ensure_ascii=False))
    except Exception:
        return ""


def _compact_payload(payload: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    return {k: payload[k] for k in keys if k in payload and payload[k] is not None}


def _register_room_attachment_media(room_id: str, event_id: str | None, att: dict[str, Any]) -> dict[str, Any]:
    att_id = _text(att.get("attachment_id")).strip() or _text(att.get("id")).strip()
    if not event_id or not att_id:
        return att
    name = _text(att.get("name")).strip() or _text(att.get("filename")).strip() or "attachment"
    mime = _text(att.get("mime")).strip()
    if not mime:
        kind = att.get("kind")
        mime = "image/png" if kind == "image" else ("application/pdf" if kind == "pdf" else "application/octet-stream")
    raw_size = att.get("size")
    size = max(0, round(raw_size)) if isinstance(raw_size, (int, float)) else -1
    media_id = "rm_" + hashlib.sha256(f"{room_id}:{event_id}:{att_id}".encode("utf-8")).hexdigest()[:20]
    with _MEDIA_LOCK:
        _ROOM_MEDIA_INDEX[media_id] = {
            "roomId": room_id,
            "eventId": event_id,
            "attachmentId": att_id,
            "name": name,
            "mime": mime,
        }
        while len(_ROOM_MEDIA_INDEX) > 2000:
            _ROOM_MEDIA_INDEX.pop(next(iter(_ROOM_MEDIA_INDEX)))
    media_url = f"frange-media:{media_id}?n={quote(name, safe='')}&t={quote(mime, safe='')}&s={size}"
    return {**att, "mediaId": media_id, "mediaUrl": media_url}


def _attachments_of(room_id: str, event_id: str | None, payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw = payload.get("attachments")
    if not isinstance(raw, list):
        return None
    rows = [_register_room_attachment_media(room_id, event_id, a) for a in raw if isinstance(a, dict)]
    return rows or None


def _member_names(room_id: str, roster: dict[str, dict[str, Any]], ids: Any) -> str:
    if not isinstance(ids, list):
        return ""
    names = [_speaker_for(room_id, roster, mid)["displayName"] for mid in ids if isinstance(mid, str) and mid]
    return ", ".join(names)


def _normalized_tool_records(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("kind") != "turn.tools":
            continue
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        msg_id = p.get("message_event_id")
        tools = p.get("tools")
        if not isinstance(msg_id, str) or not isinstance(tools, list):
            continue
        records: list[dict[str, Any]] = []
        for t in tools:
            if not isinstance(t, dict) or not isinstance(t.get("name"), str):
                continue
            rec: dict[str, Any] = {"name": t["name"]}
            if isinstance(t.get("status"), str):
                rec["status"] = t["status"]
            if isinstance(t.get("duration_s"), (int, float)):
                rec["duration_s"] = t["duration_s"]
            records.append(rec)
        if not records:
            continue
        entry: dict[str, Any] = {"records": records}
        if isinstance(p.get("omitted"), int) and p["omitted"] > 0:
            entry["omitted"] = p["omitted"]
        out[msg_id] = entry
    return out


def _shape_reactions(
    reactions: list[dict[str, Any]] | None, room_id: str, roster: dict[str, dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """Wire-shape one event's folded reactions: member actors resolve to their roster speaker,
    the user actor renders as the human. ``None`` when there is nothing to show."""
    if not reactions:
        return None
    out: list[dict[str, Any]] = []
    for row in reactions:
        entry: dict[str, Any] = {"emoji": row.get("emoji"), "actorId": row.get("actor_id"), "actorKind": row.get("actor_kind")}
        if row.get("actor_kind") == "member":
            speaker = _speaker_for(room_id, roster, _text(row.get("member_id")) or _text(row.get("actor_id")))
            entry["memberId"] = speaker["memberId"]
            entry["displayName"] = speaker["displayName"]
        else:
            entry["displayName"] = _text(row.get("display_name")) or "You"
        if isinstance(row.get("created_at"), (int, float)):
            entry["createdAt"] = row["created_at"]
        out.append(entry)
    return out or None


def project_room_events(events: list[dict[str, Any]], room: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    from gateway.hosted_room_reactions import fold_reactions

    room_id = str((room or {}).get("room_id") or (events[0].get("room_id") if events else "") or "")
    roster = _roster_lookup(room, events)
    tools_by_msg = _normalized_tool_records(events)
    sorted_evs = sorted(events, key=lambda e: int(_num(e.get("seq"), 0)))
    ev_ids = {e.get("event_id") for e in sorted_evs if isinstance(e.get("event_id"), str)}
    reactions_by_target = fold_reactions(sorted_evs)
    rows: list[dict[str, Any]] = []
    seen_rounds: set[str] = set()
    last_round_by_disc: dict[str, int] = {}

    def _base(ev: dict[str, Any]) -> dict[str, Any]:
        return {
            "ts": _num(ev.get("created_at"), 0),
            "seq": int(_num(ev.get("seq"), 0)),
            "eventId": ev.get("event_id"),
            "kind": ev.get("kind"),
        }

    def _sys(ev: dict[str, Any], tone: str, summary: str, detail: str = "", extra: dict[str, Any] | None = None) -> None:
        row: dict[str, Any] = {
            "id": f"r{ev.get('seq')}",
            "role": "system",
            "tone": tone,
            "summary": summary,
            "detail": detail or _detail_json(ev.get("payload")),
            **_base(ev),
        }
        if extra:
            row.update({k: v for k, v in extra.items() if v is not None})
        rows.append(row)

    def _member_from_payload(ev: dict[str, Any]) -> dict[str, Any] | None:
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        mid = _text(p.get("member_id"))
        return _speaker_for(room_id, roster, mid) if mid else None

    for ev in sorted_evs:
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        kind = str(ev.get("kind") or "")
        base = _base(ev)

        # Round separator
        tid = _text(p.get("thread_id"))
        did = _text(p.get("discussion_event_id"))
        r_idx = p.get("round_index")
        if tid and isinstance(r_idx, int) and r_idx >= 0:
            disc_key = f"{tid}\0{did}"
            r_key = f"{disc_key}\0{r_idx}"
            prior = last_round_by_disc.get(disc_key)
            m_idx = p.get("member_index")
            planner_anchor = r_idx > 0 and m_idx == 0
            transition = prior is not None and prior != r_idx
            if r_idx > 0 and r_key not in seen_rounds and (planner_anchor or transition):
                seen_rounds.add(r_key)
                rows.append({
                    "id": f"r{ev.get('seq')}-round",
                    "role": "system",
                    "tone": "round",
                    "summary": f"Round {r_idx + 1}",
                    "detail": f"thread {tid}, round_index {r_idx}",
                    "ts": _num(ev.get("created_at"), 0),
                    "seq": ev.get("seq"),
                    "kind": "room.round",
                    "threadId": tid,
                    **({"discussionEventId": did} if did else {}),
                    "roundIndex": r_idx,
                })
            else:
                seen_rounds.add(r_key)
            if prior is None or r_idx >= prior:
                last_round_by_disc[disc_key] = r_idx

        if kind == "message.reaction":
            continue  # transcript metadata: folded onto its target row, never a row of its own

        if kind == "message.user":
            txt = _text(p.get("text"))
            atts = _attachments_of(room_id, ev.get("event_id"), p)
            if txt.strip() or atts:
                row: dict[str, Any] = {"id": f"r{ev.get('seq')}", "role": "user", "content": txt, **base}
                if tid:
                    row["threadId"] = tid
                if atts:
                    row["attachments"] = atts
                rxns = _shape_reactions(reactions_by_target.get(str(ev.get("event_id") or "")), room_id, roster)
                if rxns:
                    row["reactions"] = rxns
                rows.append(row)
            continue

        if kind == "message.member":
            actor = ev.get("actor") if isinstance(ev.get("actor"), dict) else {}
            mid = _text(p.get("member_id")) or (_text(actor.get("id")) if actor.get("kind") == "member" else "")
            speaker = _speaker_for(room_id, roster, mid, actor) if mid else None
            tools = tools_by_msg.get(str(ev.get("event_id") or ""))
            atts = _attachments_of(room_id, ev.get("event_id"), p)
            row = {
                "id": f"r{ev.get('seq')}",
                "role": "assistant",
                "content": rewrite_agent_media(_text(p.get("text"))),
                **base,
            }
            if speaker:
                row["speaker"] = speaker
            if tid:
                row["threadId"] = tid
            if did:
                row["discussionEventId"] = did
            if isinstance(r_idx, int):
                row["roundIndex"] = r_idx
            if isinstance(p.get("member_index"), int):
                row["memberIndex"] = p["member_index"]
            if _text(p.get("task_id")):
                row["taskId"] = p["task_id"]
            if _text(p.get("turn_id")):
                row["turnId"] = p["turn_id"]
            if atts:
                row["attachments"] = atts
            if tools:
                row["toolRecords"] = tools["records"]
                if tools.get("omitted"):
                    row["toolsOmitted"] = tools["omitted"]
            rxns = _shape_reactions(reactions_by_target.get(str(ev.get("event_id") or "")), room_id, roster)
            if rxns:
                row["reactions"] = rxns
            rows.append(row)
            continue

        if kind == "turn.settled":
            continue

        if kind == "turn.tools":
            msg_id = _text(p.get("message_event_id"))
            if msg_id and msg_id in ev_ids:
                continue
            _sys(ev, "room", "Tool activity", _detail_json(p), {"speaker": _member_from_payload(ev)})
            continue

        if kind == "turn.failed":
            sp = _member_from_payload(ev)
            task_id = _text(p.get("task_id"))
            extra: dict[str, Any] = {
                "speaker": sp,
                "threadId": tid or None,
                "discussionEventId": did or None,
                "roundIndex": r_idx if isinstance(r_idx, int) else None,
                "memberIndex": p.get("member_index") if isinstance(p.get("member_index"), int) else None,
                "taskId": task_id or None,
                "turnId": _text(p.get("turn_id")) or None,
            }
            if task_id:
                extra["retry"] = {"taskId": task_id, **({"memberId": sp["memberId"]} if sp else {})}
            _sys(ev, "error", f"{(sp or {}).get('displayName', 'A member')} failed", _text(p.get("error")) or _detail_json(p), extra)
            continue

        if kind in ("turn.deferred", "turn.cancelled", "member.unavailable"):
            sp = _member_from_payload(ev)
            name = (sp or {}).get("displayName", "A member")
            summary = {
                "turn.deferred": f"{name} was deferred",
                "turn.cancelled": f"{name} was cancelled",
                "member.unavailable": f"{name} is unavailable",
            }[kind]
            _sys(ev, "room", summary, _text(p.get("reason")) or _text(p.get("error")) or _detail_json(p), {
                "speaker": sp,
                "threadId": tid or None,
                "discussionEventId": did or None,
                "roundIndex": r_idx if isinstance(r_idx, int) else None,
                "taskId": _text(p.get("task_id")) or None,
            })
            continue

        if kind == "room.activity":
            status = _text(p.get("status"))
            bounded = status == "bounded"
            summary = "Discussion reached its round limit" if bounded else ("Discussion settled" if status == "settled" else "Room activity")
            extra = {"threadId": tid or None, "discussionEventId": did or None}
            if bounded and did:
                extra["continueDiscussion"] = {"discussionEventId": did, **({"threadId": tid} if tid else {})}
            _sys(ev, "room", summary, _detail_json(_compact_payload(p, ["status", "reason_code", "thread_id", "discussion_event_id"])), extra)
            continue

        if kind == "room.stop_requested":
            _sys(ev, "room", "Stop requested", _detail_json(p))
            continue

        if kind in ("room.assignment", "room.routed", "room.continued"):
            if kind == "room.assignment":
                lead = _speaker_for(room_id, roster, _text(p.get("lead_member_id")) or "lead")
                chosen = _member_names(room_id, roster, p.get("member_ids"))
                summary = f"{lead['displayName']} kept the message" if p.get("fallback") is True else f"{lead['displayName']} assigned it to {chosen or 'the room'}"
            elif kind == "room.routed":
                chosen = "everyone" if p.get("everyone") is True else _member_names(room_id, roster, p.get("member_ids"))
                summary = f"Router chose {chosen or 'the room'}{' (fallback)' if p.get('fallback') is True else ''}"
            else:
                summary = "Discussion continued"
            _sys(ev, "routing", summary, _detail_json(p), {"threadId": tid or None, "discussionEventId": did or None})
            continue

        if kind == "room.members_changed":
            _sys(ev, "room", "Members changed", _detail_json(_compact_payload(p, ["members", "previous_members"])))
            continue

        known_summaries = {
            "room.renamed": "Room renamed",
            "room.context_set": "Room settings updated",
            "room.created": "Room created",
            "room.disbanded": "Room disbanded",
            "authority.claimed": "Room authority changed",
            "authority.lost": "Room authority lost",
            "turn.reassigned": "Turn reassigned",
            "turn.started": "Turn started",
        }
        summary = known_summaries.get(kind, kind.replace(".", " ").replace("_", " "))
        _sys(ev, "room", summary, _detail_json(p), {"speaker": _member_from_payload(ev)})

    return rows


def project_presence(driver: dict[str, Any] | None, room: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(driver, dict):
        return []
    roster = _roster_lookup(room, [])
    room_id = str(room.get("room_id") or "")
    out: list[dict[str, Any]] = []
    for row in driver.get("member_activity") or []:
        if not isinstance(row, dict):
            continue
        mid = _text(row.get("member_id"))
        if not mid:
            continue
        sp = _speaker_for(room_id, roster, mid)
        bits = [x for x in (row.get("status"), row.get("tool")) if isinstance(x, str) and x]
        entry: dict[str, Any] = {
            "memberId": mid,
            "status": _text(row.get("status")),
            "speaker": sp,
            "label": f"{sp['displayName']} · {' · '.join(bits) if bits else 'working'}",
        }
        if _text(row.get("thread_id")):
            entry["threadId"] = row["thread_id"]
        if isinstance(row.get("round_index"), int):
            entry["roundIndex"] = row["round_index"]
        if isinstance(row.get("started_at"), (int, float)):
            entry["startedAt"] = row["started_at"]
        if _text(row.get("tool")):
            entry["tool"] = row["tool"]
        if isinstance(row.get("progress_at"), (int, float)):
            entry["progressAt"] = row["progress_at"]
        out.append(entry)
    return out


def project_pending_actions(driver: dict[str, Any] | None, room: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(driver, dict):
        return []
    roster = _roster_lookup(room, [])
    room_id = str(room.get("room_id") or "")
    out: list[dict[str, Any]] = []
    for act in driver.get("pending_actions") or []:
        if not isinstance(act, dict):
            continue
        mid = _text(act.get("member_id"))
        out.append({**act, **({"speaker": _speaker_for(room_id, roster, mid)} if mid else {})})
    return out


def room_approval_rows(actions: list[dict[str, Any]], room: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    room_id = str(room.get("room_id") or "")
    for act in actions:
        if act.get("kind") != "approval":
            continue
        req_id = _text(act.get("request_id"))
        task_id = _text(act.get("task_id"))
        mid = _text(act.get("member_id"))
        gen = act.get("execution_generation") if isinstance(act.get("execution_generation"), int) else 0
        if not req_id or not task_id or not mid or not gen:
            continue
        approval = act.get("approval") if isinstance(act.get("approval"), dict) else {}
        args = json.dumps({
            **approval,
            "canonical": True,
            "room": True,
            "room_id": room_id,
            "promptId": req_id,
            "request_id": req_id,
            "member_id": mid,
            "task_id": task_id,
            "execution_generation": gen,
            "choices": approval.get("choices") if isinstance(approval.get("choices"), list) else ["once", "deny"],
        }, ensure_ascii=False)
        rows.append({
            "id": f"approval-{room_id}-{req_id}",
            "role": "assistant",
            **({"speaker": act["speaker"]} if isinstance(act.get("speaker"), dict) else {}),
            "taskId": task_id,
            "toolCalls": [{"id": f"room-approval-{req_id}", "type": "function", "function": {"name": "hermes_prompt_approval", "arguments": args}}],
        })
    return rows


async def _rpc_log(room_id: str, since_seq: int, limit: int) -> dict[str, Any]:
    res = await dispatch_rpc("groups.log", {"room_id": room_id, "since_seq": since_seq, "limit": limit, "include_disbanded": True})
    return res if isinstance(res, dict) else {}


async def _read_log_forward(room_id: str, since_seq: int, limit: int, max_log_limit: int) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    cursor = since_seq
    latest_seq = since_seq
    has_more = False
    while len(events) < limit:
        remaining = limit - len(events)
        page = await _rpc_log(room_id, cursor, min(max_log_limit, remaining))
        latest_seq = max(latest_seq, int(_num(page.get("latest_seq"), latest_seq)))
        raw_evs = page.get("events") if isinstance(page.get("events"), list) else []
        batch = sorted([e for e in raw_evs if isinstance(e, dict) and int(_num(e.get("seq"), 0)) > cursor], key=lambda e: int(_num(e.get("seq"), 0)))
        accepted = batch[:remaining]
        events.extend(accepted)
        batch_end = int(_num(accepted[-1].get("seq"), cursor)) if accepted else cursor
        next_cursor = max(cursor, int(_num(page.get("cursor"), batch_end)), batch_end)
        has_more = (len(batch) > len(accepted)) or (page.get("has_more") is True)
        if next_cursor == cursor and not batch:
            break
        cursor = next_cursor
        if not has_more:
            break
    return {"events": events, "cursor": cursor, "latestSeq": latest_seq, "hasMore": has_more}


async def _read_log_range(room_id: str, after_seq: int, through_seq: int, limit: int, max_log_limit: int) -> list[dict[str, Any]]:
    if through_seq <= after_seq or limit <= 0:
        return []
    events: list[dict[str, Any]] = []
    cursor = after_seq
    while cursor < through_seq and len(events) < limit:
        page = await _rpc_log(room_id, cursor, min(max_log_limit, limit - len(events)))
        raw_evs = page.get("events") if isinstance(page.get("events"), list) else []
        batch = sorted(
            [e for e in raw_evs if isinstance(e, dict) and cursor < int(_num(e.get("seq"), 0)) <= through_seq],
            key=lambda e: int(_num(e.get("seq"), 0)),
        )
        events.extend(batch[: limit - len(events)])
        batch_end = int(_num(batch[-1].get("seq"), cursor)) if batch else cursor
        next_cursor = max(cursor, int(_num(page.get("cursor"), batch_end)), batch_end)
        if next_cursor == cursor and not batch:
            break
        cursor = next_cursor
        if page.get("has_more") is not True or cursor >= through_seq:
            break
    seen: set[int] = set()
    uniq: list[dict[str, Any]] = []
    for e in events:
        seq = int(_num(e.get("seq"), 0))
        if seq not in seen and after_seq < seq <= through_seq:
            seen.add(seq)
            uniq.append(e)
    return uniq


async def _read_log_backward(room_id: str, before_exclusive: int, limit: int, max_log_limit: int) -> tuple[list[dict[str, Any]], bool]:
    if before_exclusive <= 1 or limit <= 0:
        return [], before_exclusive > 1
    lower = max(0, before_exclusive - limit - 1)
    upper = before_exclusive - 1
    events = await _read_log_range(room_id, lower, upper, limit, max_log_limit)
    expansions = 0
    while len(events) < limit and lower > 0 and expansions < 20:
        expansions += 1
        need = limit - len(events)
        next_lower = max(0, lower - need - 1)
        older = await _read_log_range(room_id, next_lower, lower, need, max_log_limit)
        if older:
            by_seq = {int(_num(e.get("seq"), 0)): e for e in (*older, *events)}
            events = [by_seq[k] for k in sorted(by_seq)][-limit:]
        lower = next_lower
        if next_lower == 0:
            break
    oldest = int(_num(events[0].get("seq"), 0)) if events else 0
    return events, (oldest > 1) or (not events and before_exclusive > 1)


def _attachment_kind(mime: str, declared: Any = None) -> str:
    if declared in ("image", "pdf", "file"):
        return str(declared)
    low = mime.strip().lower()
    if low.startswith("image/"):
        return "image"
    if low == "application/pdf":
        return "pdf"
    return "file"


async def _upload_one_attachment(room_id: str, item: dict[str, Any]) -> dict[str, Any]:
    name = _text(item.get("name") or item.get("filename")).strip() or "attachment"
    mime = _text(item.get("mime") or item.get("mimeType") or item.get("mime_type")).strip() or "application/octet-stream"
    b64 = _text(item.get("dataBase64") or item.get("data_base64") or item.get("base64") or item.get("content_base64"))
    if not b64:
        raise _HttpError(400, "attachment dataBase64 is required")
    upload_id = _text(item.get("uploadId") or item.get("upload_id")).strip() or f"upload-{uuid.uuid4()}"
    res = await dispatch_rpc("groups.attachment.upload", {
        "room_id": room_id,
        "upload_id": upload_id,
        "kind": _attachment_kind(mime, item.get("kind")),
        "name": name,
        "mime": mime,
        "data_base64": b64,
    })
    return res if isinstance(res, dict) else {}


def _parse_member_specs(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or not (_MIN_MEMBERS <= len(value) <= _MAX_MEMBERS):
        raise _HttpError(400, f"members must contain between {_MIN_MEMBERS} and {_MAX_MEMBERS} entries")
    specs: list[dict[str, str]] = []
    seen: set[str] = set()
    for i, entry in enumerate(value):
        if isinstance(entry, str) and entry.strip():
            prof = entry.strip()
            disp = ""
        elif isinstance(entry, dict):
            prof = _text(entry.get("profile")).strip()
            disp = _text(entry.get("displayName") or entry.get("display_name")).strip()
            if not prof:
                raise _HttpError(400, f"member {i} profile is required")
            if len(disp) > _MAX_DISPLAY_NAME:
                raise _HttpError(400, f"member {i} displayName is invalid")
        else:
            raise _HttpError(400, f"member {i} must be a profile name or object")
        key = prof.lower()
        if key in seen or key in ("all", "everyone"):
            raise _HttpError(400, "member profiles must be unique and cannot reserve @all or @everyone")
        seen.add(key)
        specs.append({"profile": prof, **({"displayName": disp} if disp else {})})
    return specs


def _roster_inputs(specs: list[dict[str, str]], existing: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    by_prof = {_member_str(m, "profile").lower(): m for m in (existing or []) if isinstance(m, dict)}
    out: list[dict[str, Any]] = []
    for sp in specs:
        kept = by_prof.get(sp["profile"].lower())
        if kept:
            row: dict[str, Any] = {
                "member_id": _member_str(kept, "member_id"),
                "profile": _member_str(kept, "profile"),
                "handle": _member_str(kept, "handle"),
            }
            if _member_str(kept, "display_name"):
                row["display_name"] = _member_str(kept, "display_name")
            if isinstance(kept.get("target"), dict):
                row["target"] = kept["target"]
            out.append(row)
        else:
            handle = sp["profile"].lower()
            row = {"member_id": handle, "profile": sp["profile"], "handle": handle}
            if sp.get("displayName"):
                row["display_name"] = sp["displayName"]
            out.append(row)
    return out


async def serve_room_attachment_by_media_id(req: Request, media_id: str) -> Response | None:
    """Serve `rm_<hash>` (indexed) or `rm_<room_id>__<event_id>__<attachment_id>` via `groups.attachment.download`."""
    with _MEDIA_LOCK:
        entry = _ROOM_MEDIA_INDEX.get(media_id)
    if entry is None:
        return None
    etag = f'"rm-{media_id}"'
    if req.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=86400, immutable"})
    try:
        res = await dispatch_rpc("groups.attachment.download", {
            "room_id": entry["roomId"],
            "event_id": entry["eventId"],
            "attachment_id": entry["attachmentId"],
        })
        if not isinstance(res, dict) or not res.get("data_base64"):
            return Response(content=b"attachment not found", status_code=404)
        raw = base64.b64decode(str(res["data_base64"]))
        mime = _text(res.get("mime")) or entry["mime"]
        safe_name = (_text(res.get("name")) or entry["name"]).replace('"', "_").replace("\r", "_").replace("\n", "_")
        return Response(
            content=raw,
            status_code=200,
            media_type=mime,
            headers={
                "ETag": etag,
                "Content-Disposition": f'inline; filename="{safe_name}"',
                "Cache-Control": "private, max-age=86400, immutable",
            },
        )
    except Exception as exc:
        return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)


def _err_resp(exc: Exception) -> JSONResponse:
    if isinstance(exc, _HttpError):
        return JSONResponse({"error": str(exc), **exc.extra}, status_code=exc.status)
    if isinstance(exc, RpcError):
        msg = str(exc)
        low = msg.lower()
        status = 404 if "not found" in low or "not_found" in low else (409 if any(w in low for w in ("busy", "revision", "stale", "conflict")) else 502)
        extra: dict[str, Any] = {}
        if isinstance(exc.data, dict):
            if exc.data.get("admitted") is False:
                extra["admitted"] = False
                status = 400
            if isinstance(exc.data.get("reason"), str):
                extra["reason"] = exc.data["reason"]
        return JSONResponse({"error": friendly_error_message(exc), **extra}, status_code=status)
    return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)


def register_room_routes(app_routes: list, *, cache: SwrCache, hub: FrangePushHub) -> None:
    from starlette.routing import Route

    async def list_rooms(req: Request) -> JSONResponse:
        try:
            limit = min(100, max(1, int(req.query_params.get("limit", "40"))))
            offset = max(0, int(req.query_params.get("offset", "0")))
        except ValueError:
            limit, offset = 40, 0
        inc = req.query_params.get("includeDisbanded") == "1" or req.query_params.get("include_disbanded") == "1"

        async def _load() -> dict[str, Any]:
            caps = await dispatch_rpc("groups.capabilities", {})
            params: dict[str, Any] = {"limit": limit, "offset": offset}
            if inc:
                params["include_disbanded"] = True
            res = await dispatch_rpc("groups.list", params)
            raw_rooms = (res or {}).get("rooms") or []

            async def _enrich(room: dict[str, Any]) -> dict[str, Any]:
                try:
                    st_params: dict[str, Any] = {"room_id": room.get("room_id")}
                    if inc:
                        st_params["include_disbanded"] = True
                    st = await dispatch_rpc("groups.state", st_params)
                    return shape_room(room, (st or {}).get("driver_status"))
                except Exception:
                    return shape_room(room)

            shaped = await asyncio.gather(*[_enrich(r) for r in raw_rooms if isinstance(r, dict)])
            return {
                "available": bool((caps or {}).get("driver")),
                "driver": bool((caps or {}).get("driver")),
                "seatableProfiles": (caps or {}).get("seatable_profiles") or [],
                "methods": (caps or {}).get("methods") or [],
                "features": (caps or {}).get("features") or [],
                "maxLogLimit": (caps or {}).get("max_log_limit") or 500,
                "rooms": list(shaped),
                "nextOffset": (res or {}).get("next_offset"),
            }

        try:
            if offset == 0 and not inc:
                payload = await cache.get(f"rooms:{limit}", 5.0, 45.0, _load)
                if not payload.get("available"):
                    cache.invalidate("rooms")
            else:
                payload = await _load()
            return JSONResponse(payload)
        except Exception as exc:
            return _err_resp(exc)

    async def create_room(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            caps = await dispatch_rpc("groups.capabilities", {})
            name = _text(body.get("name")).strip()
            if not name or len(name) > _MAX_ROOM_NAME:
                raise _HttpError(400, "name must be a non-empty string")
            specs = _parse_member_specs(body.get("members"))
            room_id = f"room-{uuid.uuid4()}"
            created = await dispatch_rpc("groups.create", {
                "room_id": room_id,
                "name": name,
                "members": _roster_inputs(specs),
            })
            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            return JSONResponse({
                "room": shape_room((created or {}).get("room") or {}),
                "seatableProfiles": (caps or {}).get("seatable_profiles") or [],
            })
        except Exception as exc:
            return _err_resp(exc)

    async def open_room(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            if not room_id:
                raise _HttpError(400, "roomId is required")
            caps = await dispatch_rpc("groups.capabilities", {})
            max_log_limit = max(1, int(_num((caps or {}).get("max_log_limit"), 500)))
            raw_limit = body.get("limit")
            limit = min(max_log_limit, max(1, int(raw_limit))) if isinstance(raw_limit, int) else min(_DEFAULT_OPEN_LIMIT, max_log_limit)
            since_seq = body.get("sinceSeq") if "sinceSeq" in body else body.get("since_seq")
            before_seq = body.get("beforeSeq") if "beforeSeq" in body else body.get("before_seq")
            if since_seq is not None and before_seq is not None:
                raise _HttpError(400, "Use either sinceSeq or beforeSeq, not both")
            status_only = body.get("statusOnly") is True

            state = await dispatch_rpc("groups.state", {"room_id": room_id, "include_disbanded": True})
            room = (state or {}).get("room") if isinstance(state, dict) else {}
            if not isinstance(room, dict):
                room = {}
            driver = (state or {}).get("driver_status") if isinstance(state, dict) else None
            latest_from_state = int(_num(room.get("latest_seq"), 0))
            mode = "latest"
            events: list[dict[str, Any]] = []
            cursor = latest_from_state
            latest_seq = latest_from_state
            has_more = False
            has_older = False

            if not status_only:
                if since_seq is not None:
                    mode = "forward"
                    page = await _read_log_forward(room_id, max(0, int(since_seq)), limit, max_log_limit)
                    events = page["events"]
                    cursor = page["cursor"]
                    latest_seq = max(latest_seq, page["latestSeq"])
                    has_more = page["hasMore"]
                    has_older = int(since_seq) > 0
                else:
                    before_ex = int(before_seq) if before_seq is not None else (latest_from_state + 1)
                    mode = "latest" if before_seq is None else "backward"
                    events, has_older = await _read_log_backward(room_id, before_ex, limit, max_log_limit)
                    cursor = latest_from_state
                    has_more = has_older

            rows = [] if status_only else project_room_events(events, room)
            pending_actions = project_pending_actions(driver, room)
            rows.extend(room_approval_rows(pending_actions, room))
            oldest_seq = int(_num(events[0].get("seq"), 0)) if events else None
            newest_seq = int(_num(events[-1].get("seq"), 0)) if events else None

            return JSONResponse({
                "room": shape_room(room, driver),
                "context": (state or {}).get("context"),
                "driver": driver,
                "changeEvents": (state or {}).get("change_events") is True,
                "capabilities": {
                    "driver": bool((caps or {}).get("driver")),
                    "methods": (caps or {}).get("methods") or [],
                    "features": (caps or {}).get("features") or [],
                    "maxLogLimit": max_log_limit,
                },
                "rows": rows,
                "presence": project_presence(driver, room),
                "pendingActions": pending_actions,
                "paging": {
                    "mode": mode,
                    "cursor": cursor,
                    "latestSeq": latest_seq,
                    "oldestSeq": oldest_seq,
                    "newestSeq": newest_seq,
                    "hasMore": has_more,
                    "hasOlder": has_older,
                    "hasNewer": newest_seq is not None and newest_seq < latest_seq,
                    "limit": limit,
                },
            })
        except Exception as exc:
            return _err_resp(exc)

    async def send_room(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            if not room_id:
                raise _HttpError(400, "roomId is required")
            client_event_id = _text(body.get("eventId") or body.get("event_id")).strip() or str(uuid.uuid4())
            text = _text(body.get("text"))
            raw_atts = body.get("attachments") if isinstance(body.get("attachments"), list) else []
            if not text.strip() and not raw_atts:
                raise _HttpError(400, "text or attachments must not be empty")
            if len(text.encode("utf-8")) > _MAX_USER_TEXT_BYTES:
                raise _HttpError(400, "text is too large")

            manifest: list[dict[str, Any]] = []
            for raw in raw_atts:
                if not isinstance(raw, dict):
                    raise _HttpError(400, "invalid attachment entry")
                if _text(raw.get("attachment_id")).strip():
                    manifest.append(raw)
                else:
                    manifest.append(await _upload_one_attachment(room_id, raw))

            payload: dict[str, Any] = {"thread_id": room_id, "text": text}
            if manifest:
                payload["attachments"] = manifest
            try:
                res = await dispatch_rpc("groups.send", {
                    "room_id": room_id,
                    "event_id": client_event_id,
                    "payload": payload,
                })
            except RpcError as exc:
                if isinstance(exc.data, dict) and exc.data.get("admitted") is False:
                    return JSONResponse({
                        "error": friendly_error_message(exc),
                        "admitted": False,
                        **({"reason": exc.data["reason"]} if isinstance(exc.data.get("reason"), str) else {}),
                        "text": text,
                        "eventId": client_event_id,
                    }, status_code=400)
                raise

            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            r = res if isinstance(res, dict) else {}
            return JSONResponse({
                "ok": True,
                "event": r.get("event"),
                "clientEventId": r.get("client_event_id") or client_event_id,
                "accepted": r.get("accepted") is not False,
                "driverStarted": r.get("driver_started") is True,
            })
        except Exception as exc:
            return _err_resp(exc)

    async def upload_attachment(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            if not room_id:
                raise _HttpError(400, "roomId is required")
            att = await _upload_one_attachment(room_id, body)
            return JSONResponse({"ok": True, "attachment": att})
        except Exception as exc:
            return _err_resp(exc)

    async def download_attachment(req: Request) -> Response:
        try:
            room_id = (req.query_params.get("roomId") or req.query_params.get("room_id") or "").strip()
            event_id = (req.query_params.get("eventId") or req.query_params.get("event_id") or "").strip()
            att_id = (req.query_params.get("attachmentId") or req.query_params.get("attachment_id") or "").strip()
            if not room_id or not event_id or not att_id:
                raise _HttpError(400, "roomId, eventId, and attachmentId are required")
            res = await dispatch_rpc("groups.attachment.download", {
                "room_id": room_id,
                "event_id": event_id,
                "attachment_id": att_id,
            })
            if not isinstance(res, dict) or not res.get("data_base64"):
                return JSONResponse({"error": "attachment not found"}, status_code=404)
            raw = base64.b64decode(str(res["data_base64"]))
            mime = _text(res.get("mime")) or "application/octet-stream"
            safe_name = (_text(res.get("name")) or "attachment").replace('"', "_").replace("\r", "_").replace("\n", "_")
            return Response(
                content=raw,
                status_code=200,
                media_type=mime,
                headers={"Content-Disposition": f'inline; filename="{safe_name}"', "Cache-Control": "private, max-age=300"},
            )
        except Exception as exc:
            return _err_resp(exc)

    async def control_room(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            action = _text(body.get("action")).strip()
            if not room_id or action not in ("stop", "continue", "retry", "approve"):
                raise _HttpError(400, "roomId and action (stop|continue|retry|approve) are required")
            if action == "stop":
                cancel_id = _text(body.get("cancelId") or body.get("cancel_id")).strip() or str(uuid.uuid4())
                res = await dispatch_rpc("groups.stop", {"room_id": room_id, "cancel_id": cancel_id})
                out = {"ok": True, "cancelled": (res or {}).get("cancelled", 0), "cancelId": cancel_id}
            elif action == "continue":
                did = _text(body.get("discussionEventId") or body.get("discussion_event_id")).strip()
                if not did:
                    raise _HttpError(400, "discussionEventId is required")
                res = await dispatch_rpc("groups.continue", {"room_id": room_id, "discussion_event_id": did})
                out = {"ok": True, "continued": (res or {}).get("continued") is True, "event": (res or {}).get("event")}
            elif action == "retry":
                task_id = _text(body.get("taskId") or body.get("task_id")).strip()
                if not task_id:
                    raise _HttpError(400, "taskId is required")
                params: dict[str, Any] = {"room_id": room_id, "task_id": task_id}
                mid = _text(body.get("memberId") or body.get("member_id")).strip()
                if mid:
                    params["member_id"] = mid
                gen = body.get("executionGeneration") if "executionGeneration" in body else body.get("execution_generation")
                if isinstance(gen, int) and gen > 0:
                    params["execution_generation"] = gen
                res = await dispatch_rpc("groups.retry", params)
                out = {"ok": True, **(res if isinstance(res, dict) else {})}
            else:
                mid = _text(body.get("memberId") or body.get("member_id")).strip()
                task_id = _text(body.get("taskId") or body.get("task_id")).strip()
                req_id = _text(body.get("requestId") or body.get("request_id") or body.get("promptId")).strip()
                gen = body.get("executionGeneration") if "executionGeneration" in body else body.get("execution_generation")
                choice = _text(body.get("choice")).strip()
                if not mid or not task_id or not req_id or not isinstance(gen, int) or gen <= 0 or choice not in ("once", "session", "always", "deny"):
                    raise _HttpError(400, "approve requires memberId, taskId, requestId, executionGeneration, and choice")
                res = await dispatch_rpc("groups.approve", {
                    "room_id": room_id,
                    "member_id": mid,
                    "task_id": task_id,
                    "execution_generation": gen,
                    "choice": choice,
                    "request_id": req_id,
                })
                out = {"ok": True, **(res if isinstance(res, dict) else {})}
            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            return JSONResponse(out)
        except Exception as exc:
            return _err_resp(exc)

    async def update_members(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            if not room_id:
                raise _HttpError(400, "roomId is required")
            specs = _parse_member_specs(body.get("members"))
            ev_id = _text(body.get("eventId") or body.get("event_id")).strip() or str(uuid.uuid4())

            async def _do_update() -> dict[str, Any]:
                st = await dispatch_rpc("groups.state", {"room_id": room_id})
                room = (st or {}).get("room") if isinstance(st, dict) else {}
                rev = int(_num((room or {}).get("revision"), 0))
                roster = _roster_inputs(specs, (room or {}).get("members"))
                res = await dispatch_rpc("groups.members.update", {
                    "room_id": room_id,
                    "event_id": ev_id,
                    "expected_revision": rev,
                    "members": roster,
                })
                return res if isinstance(res, dict) else {}

            try:
                res = await _do_update()
            except RpcError as exc:
                if "revision" in str(exc).lower() or "conflict" in str(exc).lower():
                    res = await _do_update()
                else:
                    raise
            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            room = res.get("room") if isinstance(res.get("room"), dict) else {}
            return JSONResponse({"room": shape_room(room), "revision": int(_num(room.get("revision"), 0))})
        except Exception as exc:
            return _err_resp(exc)

    async def rename_room(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            name = _text(body.get("name")).strip()
            if not room_id or not name or len(name) > _MAX_ROOM_NAME:
                raise _HttpError(400, "roomId and non-empty name are required")
            ev_id = _text(body.get("eventId") or body.get("event_id")).strip() or str(uuid.uuid4())
            res = await dispatch_rpc("groups.rename", {"room_id": room_id, "event_id": ev_id, "name": name})
            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            return JSONResponse({"room": shape_room((res or {}).get("room") or {}), "eventId": ev_id})
        except Exception as exc:
            return _err_resp(exc)

    async def context_room(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            purpose = _text(body.get("purpose"))
            notes = _text(body.get("notes"))
            if not room_id or len(purpose) > _MAX_PURPOSE_CHARS or len(notes.encode("utf-8")) > _MAX_NOTES_BYTES:
                raise _HttpError(400, "invalid room context")
            routing = _text(body.get("routing")).strip()
            lead_id = _text(body.get("leadMemberId") or body.get("lead_member_id")).strip()
            if routing == "lead" and not lead_id:
                raise _HttpError(400, "lead routing needs leadMemberId")
            ev_id = _text(body.get("eventId") or body.get("event_id")).strip() or str(uuid.uuid4())
            params: dict[str, Any] = {"room_id": room_id, "event_id": ev_id, "purpose": purpose, "notes": notes}
            if routing in ("everyone", "lead", "auto"):
                params["routing"] = routing
            if lead_id:
                params["lead_member_id"] = lead_id
            res = await dispatch_rpc("groups.context", params)
            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            r = res if isinstance(res, dict) else {}
            return JSONResponse({"context": r.get("context"), "event": r.get("event"), "eventId": ev_id})
        except Exception as exc:
            return _err_resp(exc)

    async def disband_room(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            room_id = _text(body.get("roomId") or body.get("room_id")).strip()
            if not room_id:
                raise _HttpError(400, "roomId is required")
            params: dict[str, Any] = {"room_id": room_id}
            cid = _text(body.get("cancelId") or body.get("cancel_id")).strip()
            if cid:
                params["cancel_id"] = cid
            res = await dispatch_rpc("groups.disband", params)
            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            return JSONResponse({"ok": True, **(res if isinstance(res, dict) else {})})
        except Exception as exc:
            return _err_resp(exc)

    async def react_room(req: Request) -> JSONResponse:
        try:
            room_id = _text(req.path_params.get("room_id")).strip()
            if not room_id:
                raise _HttpError(400, "room_id is required")
            body = await req.json()
            if not isinstance(body, dict):
                raise _HttpError(400, "expected a JSON object")
            target = _text(body.get("targetEventId") or body.get("target_event_id")).strip()
            if not target:
                raise _HttpError(400, "targetEventId is required")
            emoji = body.get("emoji")
            if emoji is not None and not isinstance(emoji, str):
                raise _HttpError(400, "emoji must be a string (empty retracts)")
            params: dict[str, Any] = {"room_id": room_id, "target_event_id": target, "emoji": emoji or ""}
            ev_id = _text(body.get("eventId") or body.get("event_id")).strip()
            if ev_id:
                params["event_id"] = ev_id
            res = await dispatch_rpc("groups.react", params)
            cache.invalidate("rooms")
            hub.publish("rooms", event="groups.changed", payload={"room_ids": [room_id]})
            r = res if isinstance(res, dict) else {}
            return JSONResponse({"ok": True, "event": r.get("event"), "retracted": r.get("retracted") is True})
        except Exception as exc:
            return _err_resp(exc)

    async def rooms_events(req: Request) -> StreamingResponse:
        async def _stream_rooms():
            yield "retry: 1000\n\n"
            async for chunk in hub.stream(req):
                if chunk.startswith(":"):
                    yield chunk
                    continue
                if "event: change" not in chunk:
                    continue
                for line in chunk.splitlines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        msg = json.loads(line[5:].strip())
                    except Exception:
                        continue
                    if isinstance(msg, dict) and msg.get("kind") == "rooms":
                        payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
                        yield f"event: groups.changed\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"

        return StreamingResponse(
            _stream_rooms(),
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    app_routes.extend([
        Route("/api/rooms", list_rooms, methods=["GET"]),
        Route("/api/rooms", create_room, methods=["POST"]),
        Route("/api/rooms/open", open_room, methods=["POST"]),
        Route("/api/rooms/send", send_room, methods=["POST"]),
        Route("/api/rooms/attachment/upload", upload_attachment, methods=["POST"]),
        Route("/api/rooms/attachment", download_attachment, methods=["GET"]),
        Route("/api/rooms/control", control_room, methods=["POST"]),
        Route("/api/rooms/members", update_members, methods=["POST"]),
        Route("/api/rooms/rename", rename_room, methods=["POST"]),
        Route("/api/rooms/context", context_room, methods=["POST"]),
        Route("/api/rooms/disband", disband_room, methods=["POST"]),
        Route("/api/rooms/{room_id}/react", react_room, methods=["POST"]),
        Route("/api/rooms/events", rooms_events, methods=["GET"]),
    ])
