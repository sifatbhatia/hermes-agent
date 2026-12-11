"""Tapback-style reactions for hosted Group Chats.

A reaction is one immutable ``message.reaction`` room event targeting another event in the same
log — never an edit, because the log is append-only and replicas fold forward. ``emoji`` empty is
the actor's retraction on that target; the projection (``tui_gateway/frange/routes_rooms.py``)
keeps each (target, actor) pair's latest write. Reactions are transcript metadata only: the
Discussion planner's input (``hosted_room_discussion._thread_messages``) reads message.user /
message.member rows alone, so a reaction never re-plans or enters a member's prompt.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import TYPE_CHECKING, Any

from gateway import hosted_rooms
from persistence.gateway.hosted_rooms import HostedPlacement

if TYPE_CHECKING:
    from persistence_assembly import Persistence

MAX_REACTION_EMOJI_CHARS = 64
REACTION_EVENT_KIND = "message.reaction"
#: The human's reactions carry the same server-owned actor as their messages (``groups.send``);
#: a client never picks it, so one client cannot retract another user's tapback as them.
USER_REACTION_ACTOR = {"kind": "user", "id": "desktop"}


def reaction_event_id(client_event_id: Any = None) -> str:
    """Server-owned reaction event id: a client retry key maps deterministically into the
    namespace; omitted, every reaction is a fresh event — re-applying a reaction after retracting
    it must never idempotently replay the FIRST one (its lower seq would lose to the retraction)."""
    if client_event_id is not None and str(client_event_id).strip():
        return f"reaction:{hashlib.sha256(str(client_event_id).encode('utf-8')).hexdigest()}"
    return f"reaction:{uuid.uuid4().hex}"


def react_to_event(
    store: Persistence, *, placement: HostedPlacement, room_id: Any, target_event_id: Any,
    emoji: Any, event_id: Any = None, actor: dict[str, Any] | None = None, now: float | None = None,
) -> dict[str, Any]:
    """Append one ``message.reaction`` (empty ``emoji`` retracts) to a room this gateway owns.

    The target must exist in the same room: a typo'd id would otherwise sit in the immutable log
    forever, never attaching to anything. Returns the stored event."""
    state = hosted_rooms.room_state(store, placement=placement, room_id=room_id)
    if state["authority_gateway_id"] != hosted_rooms.local_authority_gateway_id():
        raise hosted_rooms.AuthorityConflictError("This Group Chat is managed by another gateway.")
    target = store.hosted_rooms.event_by_id(
        placement=placement, room_id=state["room_id"], event_id=hosted_rooms._event_id(target_event_id))
    if target is None:
        raise hosted_rooms.HostedRoomError("reaction target event not found in this room")
    if not isinstance(emoji, str) or len(emoji) > MAX_REACTION_EMOJI_CHARS:
        raise hosted_rooms.HostedRoomError("emoji must be a string of at most 64 characters")
    payload = {"target_event_id": target["event_id"], "emoji": emoji}
    return hosted_rooms.append_event(
        store, placement=placement, room_id=state["room_id"], event_id=reaction_event_id(event_id),
        kind=REACTION_EVENT_KIND, actor=dict(actor or USER_REACTION_ACTOR), payload=payload,
        authority_gateway_id=state["authority_gateway_id"], authority_epoch=state["authority_epoch"],
        now=now)


def fold_reactions(events: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Project reaction events onto their targets: ``{target_event_id: [reaction, ...]}`` where
    each row is ``{emoji, actor_id, actor_kind, member_id?, display_name?, created_at, seq}``.

    Folding is latest-write-wins per (target, actor): a non-empty emoji is the actor's one current
    reaction on that target (a new emoji replaces the old — tapback style), an empty emoji removes
    it. Pure function of the events it is given; callers pass the room-log slice they display."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for ev in sorted(events, key=lambda e: e.get("seq") or 0):
        if ev.get("kind") != REACTION_EVENT_KIND:
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        target = payload.get("target_event_id")
        emoji = payload.get("emoji")
        if not isinstance(target, str) or not isinstance(emoji, str):
            continue
        actor = ev.get("actor") if isinstance(ev.get("actor"), dict) else {}
        key = (target, f"{actor.get('kind', '')}:{actor.get('id', '')}")
        if emoji:
            row: dict[str, Any] = {
                "emoji": emoji,
                "actor_id": str(actor.get("id") or ""),
                "actor_kind": str(actor.get("kind") or ""),
                "created_at": ev.get("created_at"),
                "seq": ev.get("seq"),
            }
            if isinstance(payload.get("member_id"), str):
                row["member_id"] = payload["member_id"]
            if isinstance(actor.get("display_name"), str):
                row["display_name"] = actor["display_name"]
            latest[key] = row
        else:
            latest.pop(key, None)
    by_target: dict[str, list[dict[str, Any]]] = {}
    for (target, _actor), row in latest.items():
        by_target.setdefault(target, []).append(row)
    for rows in by_target.values():
        rows.sort(key=lambda r: (r.get("seq") or 0))
    return by_target
