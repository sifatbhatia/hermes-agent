"""Zero-RPC in-memory bot presence projection directly from GatewayRunner authorities.

Instead of opening N profile WebSockets and issuing ``session.resume`` RPCs every 15s,
this reads live in-memory session state directly from each served profile authority in <1 ms.
"""

from __future__ import annotations

from typing import Any


def _profile_name_for_authority(authority: Any) -> str:
    profile_id = str(getattr(authority, "profile_id", "") or "")
    if not profile_id:
        return "default"
    # Profile IDs in multiplexed gateways are either a profile name or the profile home path.
    norm = profile_id.replace("\\", "/").rstrip("/")
    parts = norm.split("/")
    if len(parts) >= 2 and parts[-2] == "profiles":
        return parts[-1]
    return "default" if "/" in norm or ":" in norm else norm


def _state_from_live_session(live: Any) -> str:
    """Return 'needsAnswer' | 'working' | 'idle' for one live session object."""
    if live is None:
        return "unknown"
    pending_prompts = getattr(live, "pending_prompts", None) or getattr(live, "open_requests", None)
    if pending_prompts:
        return "needsAnswer"
    if getattr(live, "running", False) or getattr(live, "is_running", False):
        return "working"
    pending = getattr(live, "pending", None) or getattr(live, "queue", None)
    if pending:
        return "working"
    return "idle"


def collect_bot_presence(runner: Any) -> dict[str, str]:
    """Return ``{profile_name: 'working' | 'needsAnswer' | 'idle' | 'unknown'}`` in-process."""
    result: dict[str, str] = {}
    if runner is None:
        return result
    authorities: list[Any] = []
    seen_ids: set[int] = set()

    def _add(auth: Any) -> None:
        if auth is not None and id(auth) not in seen_ids:
            seen_ids.add(id(auth))
            authorities.append(auth)

    try:
        from gateway.session_authorities import all_authorities
        for a in all_authorities(runner):
            _add(a)
    except Exception:
        pass
    _add(getattr(runner, "session_authority", None))
    extra = getattr(runner, "_profile_authorities", None) or getattr(runner, "profile_authorities", None)
    if isinstance(extra, dict):
        for a in extra.values():
            _add(a)
    elif isinstance(extra, (list, tuple, set)):
        for a in extra:
            _add(a)

    rank = {"needsAnswer": 3, "working": 2, "idle": 1, "unknown": 0}
    for auth in authorities:
        if auth is None:
            continue
        name = _profile_name_for_authority(auth)
        sessions = getattr(auth, "sessions", None)
        if not isinstance(sessions, dict) or not sessions:
            result.setdefault(name, "idle")
            continue
        best = "idle"
        for live in list(sessions.values()):
            st = _state_from_live_session(live)
            if rank.get(st, 0) > rank.get(best, 0):
                best = st
        if rank.get(best, 0) >= rank.get(result.get(name, "unknown"), 0):
            result[name] = best
    return result
