"""Native Interfrange thread lifecycle, bot chat open, history expansion, model/fusion,
steer/interrupt, and HITL prompt routes.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from starlette.requests import Request
from starlette.responses import JSONResponse

from .cache import SwrCache
from .fusion import fusion_defaults, resolve_fusion_key
from .push_sse import FrangePushHub
from .routes_media import register_media_path, rewrite_agent_media
from .state import (
    RpcError,
    dispatch_rpc,
    ensure_authority_connection,
    ensure_subscribed,
    friendly_error_message,
    get_fences,
    get_registry,
    get_tool_result,
    get_transport,
    learn_fences,
    mark_subscribed,
    mutate_session,
    resolve_unknown_executions,
    store_tool_results,
)
from .widgets import extract_widget_id, split_cards_and_text

_BROWSER_TOOLS = {
    "browser_exec", "browser_cdp", "browser_navigate", "browser_click",
    "browser_type", "browser_snapshot", "browser_scroll", "browser_back",
    "browser_press", "browser_vision",
}
_STEP_COMMENT_RE = re.compile(r"^\s*#\s*(.+?)\s*$")
_URL_HINT_RE = re.compile(r"https?://[^\s'\"`)\]>]+", re.IGNORECASE)
_REACT_TOOL = "react_to_message"
_MACHINERY_KINDS = frozenset({
    "process_complete",
    "async_delegation_complete",
    "internal_notification",
    "plugin_card",
    "cron_prompt",
    "heartbeat",
    "automation",
    "system_notice",
})
_SYNTHETIC_USER_PREFIXES = (
    "[System: Your previous response was truncated",
    "[System: The previous response was cut off",
    "[System: Your previous tool call",
    "[Your active task list was preserved across context compression]",
    "[IMPORTANT: Background process ",
)
_MACHINERY_DETAIL_MAX = 20_000
_GW_TIMESTAMP_RE = re.compile(
    r"^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\s+[A-Za-z0-9_/+:-]{2,12})?\]\s*"
)
_MODEL_SWITCH_NOTE_RE = re.compile(
    r"^\[Note:\s*model was just switched[^\]]*\]\s*",
    re.IGNORECASE,
)
_STEER_WRAPPER_RE = re.compile(
    r"^\s*\[OUT-OF-BAND USER MESSAGE[^\]]*\]\s*\n?(.*?)(?:\n?\s*\[/OUT-OF-BAND USER MESSAGE\])?\s*$",
    re.DOTALL,
)
_IMAGE_ATTACHED_AT_RE = re.compile(r"^\s*\[Image attached at:\s*(.+?)\]\s*$")
_USER_IMAGE_SAVED_RE = re.compile(r"^\s*\[User attached image:\s*([^\]]+)\]\s*\(saved at\s+(.+)\)\s*$")
_COMPANION_NOTE_RE = re.compile(r"\n*\[Companion app\][^\n]*")
_ATTACHED_CONTEXT_RE = re.compile(r"\n*---\s*Attached Context\s*---\s*\n?", re.IGNORECASE)
_FILE_REF_RE = re.compile(r"^@file:(.+)$")
_FILE_REF_SUFFIX_RE = re.compile(r"\s+(?:\(\d[\d,]*\s+tokens?\)|—.*)$")


def is_browser_tool(name: str | None) -> bool:
    if not name:
        return False
    clean = re.sub(r"^hermes_", "", str(name)).strip().lower()
    return clean in _BROWSER_TOOLS


def extract_browser_label(args: Any) -> str:
    if isinstance(args, str):
        for line in args.splitlines()[:8]:
            s = line.strip()
            if not s:
                continue
            m = _STEP_COMMENT_RE.match(s)
            if m:
                return m.group(1)[:90]
            break
        return "Using browser…"
    if isinstance(args, dict):
        if isinstance(args.get("code"), str):
            return extract_browser_label(args["code"])
        if isinstance(args.get("url"), str) and args["url"].strip():
            return f"Opening {args['url'].strip()[:60]}"
        if isinstance(args.get("action"), str) and args["action"].strip():
            return f"Browser: {args['action'].strip()}"
    return "Using browser…"


def extract_browser_url_hint(args: Any) -> str:
    if isinstance(args, str):
        m = _URL_HINT_RE.search(args)
        return m.group(0)[:240] if m else ""
    if isinstance(args, dict):
        if isinstance(args.get("url"), str) and args["url"].strip():
            return args["url"].strip()[:240]
        if isinstance(args.get("code"), str):
            return extract_browser_url_hint(args["code"])
    return ""


def _find_persisted_snapshot(session_id: str, ts_hint: float | None = None) -> str:
    sid = (session_id or "").strip()
    if not sid or sid == "latest":
        return ""
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", sid)[:32] or "session"
    prefix = f"browser_live_{safe_id}_"
    target_ms = (
        int(round(ts_hint * 1000)) if (ts_hint is not None and ts_hint < 1e12)
        else (int(round(ts_hint)) if ts_hint is not None else None)
    )
    homes: list[Path] = []
    for raw in (
        os.environ.get("HERMES_HOME"),
        str(Path(os.environ["LOCALAPPDATA"]) / "hermes") if os.environ.get("LOCALAPPDATA") else None,
        str(Path.home() / ".hermes"),
    ):
        if raw:
            p = Path(raw)
            if p not in homes and p.exists():
                homes.append(p)
    dirs: list[Path] = []
    for h in homes:
        d = h / "cache" / "screenshots"
        if d.is_dir():
            dirs.append(d)
        profs = h / "profiles"
        if profs.is_dir():
            for entry in profs.iterdir():
                sub = entry / "cache" / "screenshots"
                if sub.is_dir():
                    dirs.append(sub)

    best_path = ""
    best_delta = 10**18
    latest_ts = -1
    for d in dirs:
        try:
            for f in d.iterdir():
                name = f.name
                if not name.startswith(prefix) or not name.endswith(".jpg"):
                    continue
                try:
                    fts = int(name[len(prefix):-4])
                except ValueError:
                    continue
                if target_ms is not None:
                    delta = abs(fts - target_ms)
                    if delta <= 15_000 and delta < best_delta:
                        best_delta = delta
                        best_path = str(f)
                elif fts > latest_ts:
                    latest_ts = fts
                    best_path = str(f)
        except OSError:
            continue
    return best_path


def _try_parse_json_obj(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    candidates: list[str] = []
    if s.startswith("{"):
        candidates.append(s)
    fb, lb = s.find("{"), s.rfind("}")
    if fb >= 0 and lb > fb:
        sl = s[fb:lb + 1]
        if sl != s:
            candidates.append(sl)
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


def build_browser_live_activity(
    session_id: str,
    *,
    active: bool,
    args: Any = None,
    result: Any = None,
    fallback_label: str = "",
    fallback_url: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    sid = session_id or "latest"
    enc = quote(sid, safe="")
    endpoints = {
        "frameUrl": f"/api/browser/live/{enc}/frame",
        "statusUrl": f"/api/browser/live/{enc}/status",
        "inputUrl": f"/api/browser/live/{enc}/input",
    }
    if active:
        return {
            "sessionId": sid,
            "active": True,
            "interactive": True,
            "label": extract_browser_label(args) or fallback_label or "Using browser…",
            "url": extract_browser_url_hint(args) or fallback_url,
            "title": "",
            **endpoints,
        }

    obj = _try_parse_json_obj(result)
    meta = obj.get("live_browser") if (isinstance(obj, dict) and isinstance(obj.get("live_browser"), dict)) else {}
    res_sid = str(meta.get("session_id") or "").strip() or sid
    err_text = (
        (isinstance(result, str) and bool(re.search(r"could not be started|is not installed|timed out|failed", result, re.I)))
        or (isinstance(obj, dict) and bool(str(obj.get("error") or "").strip()))
    )
    if isinstance(meta.get("success"), bool):
        success = meta["success"]
    elif isinstance(obj, dict) and isinstance(obj.get("success"), bool):
        success = obj["success"]
    else:
        success = not err_text

    snap_path = str(meta.get("snapshot_path") or (obj.get("screenshot_path") if isinstance(obj, dict) else "") or "").strip()
    if not snap_path and success:
        snap_path = _find_persisted_snapshot(res_sid, ts)
    reg = register_media_path(snap_path) if snap_path else None

    title = str(meta.get("title") or "").strip()
    url = str(meta.get("url") or "").strip() or fallback_url
    label = str(meta.get("label") or "").strip() or title or fallback_label or "Finished browsing"
    out: dict[str, Any] = {
        "sessionId": res_sid,
        "active": False,
        "interactive": True,
        "label": label,
        "url": url,
        "title": title,
        "success": success,
        **endpoints,
    }
    if reg:
        out["snapshotUrl"] = reg["apiPath"]
    return out


def _normalize_reactions(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for r in raw:
        if isinstance(r, str) and r.strip():
            out.append({"emoji": r.strip()})
        elif isinstance(r, dict) and r.get("emoji"):
            out.append({"emoji": str(r["emoji"]), **({"by": str(r["by"])} if r.get("by") else {})})
    return out


def _cap_machinery_detail(text: str) -> str:
    if len(text) <= _MACHINERY_DETAIL_MAX:
        return text
    head = 4_000
    tail = _MACHINERY_DETAIL_MAX - head
    return f"{text[:head]}\n…({len(text) - _MACHINERY_DETAIL_MAX} characters cut)…\n{text[-tail:]}"


def _first_line_summary(text: str) -> str:
    line = ""
    for cand in text.splitlines():
        if cand.strip():
            line = cand.strip()
            break
    if line.startswith("["):
        line = line[1:]
    if line.endswith("]"):
        line = line[:-1]
    line = re.sub(r"\s+", " ", line).strip()
    return f"{line[:97]}…" if len(line) > 100 else line


def _machinery_summary(kind: str | None, text: str, display_text: Any) -> str:
    if isinstance(display_text, str) and display_text.strip():
        return display_text.strip()
    first = text.lstrip().split("\n", 1)[0] if text else ""
    process_notice = kind == "process_complete" or (not kind and first.startswith("[IMPORTANT: Background process"))
    if process_notice:
        m_batch = re.match(r"^\[IMPORTANT:\s*(\d+)\s+background processes completed", first, re.I)
        if m_batch:
            return f"{m_batch.group(1)} background processes finished"
        if re.search(r"terminated by", first, re.I):
            return "Background process terminated"
        if re.search(r"marked lost|lost because", first, re.I):
            return "Background process lost"
        if re.search(r"matched watch pattern", first, re.I):
            return "Background process watch matched"
        m_exit = re.search(r"exit code (-?\d+)", first, re.I)
        if m_exit:
            return "Background process finished" if m_exit.group(1) == "0" else "Background process failed"
        if re.search(r"completed normally", first, re.I):
            return "Background process finished"
        return "Background process update"
    if kind == "async_delegation_complete":
        m_st = re.search(r"^Status:\s*(\w+)", text, re.I | re.M)
        st = m_st.group(1).lower() if m_st else ""
        return "Subagent task completed" if (not st or st in ("completed", "success")) else "Subagent task failed"
    if kind == "plugin_card":
        return "A plugin posted a card"
    return _first_line_summary(text) or "Background notice"


def _media_markdown_for_path(raw_path: str) -> tuple[str, tuple[str, str]] | None:
    """Register a user-attached local path; return (markdown, dedupe-key) or None."""
    reg = register_media_path(raw_path)
    if not reg:
        return None
    if reg["kind"] == "image":
        md = f"![{reg['name']}]({reg['frangeUrl']})"
    else:
        md = f"[{reg['name']}]({reg['frangeUrl']})"
    # Hermes stores one attachment under two markers/paths (cache/images + native-inputs);
    # same display name and byte size is the same file — emit it once.
    return md, (str(reg.get("name") or "").lower(), str(reg.get("size") or ""))


def _clean_user_message(text: str) -> str:
    """Clean internal gateway metadata from stored user messages before sending to Interfrange UI.

    Strips `[Companion app]` notes, unwraps mid-turn `[OUT-OF-BAND USER MESSAGE]` steer wrappers,
    strips gateway `[Day YYYY-MM-DD HH:MM:SS TZ]` timestamp prefixes, and converts raw attachment
    markers (`[Image attached at: …]`, `[User attached image: …] (saved at …)`, and the
    `--- Attached Context ---` `@file:` refs) into `frange-media:` markdown so all three apps
    render real inline media and openable document cards. Falls back to the plain
    `[User attached image: file.png]` chip text when the file no longer exists on disk.
    """
    s = _COMPANION_NOTE_RE.sub("", text or "")
    m_steer = _STEER_WRAPPER_RE.match(s)
    if m_steer:
        s = m_steer.group(1)
    while True:
        prev = s
        s = _MODEL_SWITCH_NOTE_RE.sub("", s.lstrip(), count=1)
        s = _GW_TIMESTAMP_RE.sub("", s.lstrip(), count=1)
        if s == prev:
            break

    # Split off the Attached Context tail: extract `@file:` refs, drop the content dump.
    context_refs: list[str] = []
    m_ctx = _ATTACHED_CONTEXT_RE.search(s)
    if m_ctx:
        context_blob = s[m_ctx.end():]
        s = s[: m_ctx.start()]
        for line in context_blob.splitlines():
            m_ref = _FILE_REF_RE.match(line.strip())
            if m_ref:
                context_refs.append(_FILE_REF_SUFFIX_RE.sub('', m_ref.group(1)).strip())

    out_lines: list[str] = []
    attached_names: set[str] = set()
    media_lines: list[str] = []
    seen_media: set[tuple[str, str]] = set()

    def add_media(raw_path: str, fallback: str) -> None:
        res = _media_markdown_for_path(raw_path)
        if res is None:
            media_lines.append(fallback)
            return
        md, key = res
        if key in seen_media:
            return
        seen_media.add(key)
        media_lines.append(md)

    for raw_line in s.splitlines():
        m_img_at = _IMAGE_ATTACHED_AT_RE.match(raw_line)
        if m_img_at:
            raw_path = m_img_at.group(1).strip()
            fname = Path(raw_path.replace("\\", "/")).name or "image.png"
            attached_names.add(fname.lower())
            add_media(raw_path, f"[User attached image: {fname}]")
            continue
        m_saved = _USER_IMAGE_SAVED_RE.match(raw_line)
        if m_saved:
            fname, saved_path = m_saved.group(1).strip(), m_saved.group(2).strip()
            attached_names.add(fname.lower())
            add_media(saved_path, f"[User attached image: {fname}]")
            continue
        m_file_ref = _FILE_REF_RE.match(raw_line.strip())
        if m_file_ref:
            ref_path = _FILE_REF_SUFFIX_RE.sub('', m_file_ref.group(1)).strip()
            fname = Path(ref_path.replace("\\", "/")).name or ref_path
            attached_names.add(fname.lower())
            add_media(ref_path, f"[User attached file: {fname}]")
            continue
        stripped = raw_line.strip()
        if attached_names and stripped.lower() in ("[screenshot]", "[image]", *attached_names):
            continue
        out_lines.append(raw_line)

    for ref in context_refs:
        fname = Path(ref.replace("\\", "/")).name or ref
        add_media(ref, f"[User attached file: {fname}]")

    body = "\n".join(out_lines).strip()
    media_block = "\n".join(media_lines).strip()
    if media_block:
        return f"{body}\n\n{media_block}".strip() if body else media_block
    return body


def to_agui_messages(rows: list[dict[str, Any]], session_id: str, *, lazy_tools: bool = False, initial_widget_id: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cached_tools: dict[str, str] = {}
    last_widget_id = initial_widget_id

    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        rid = f"h-{row['row_id']}" if row.get("row_id") is not None else f"h-{idx}"
        role = str(row.get("role") or "")
        text = str(row.get("text") if isinstance(row.get("text"), str) else (row.get("content") if isinstance(row.get("content"), str) else ""))
        ts = row.get("timestamp")
        disp_kind = row.get("display_kind")
        disp_meta = row.get("display_metadata") if isinstance(row.get("display_metadata"), dict) else {}
        reactions = _normalize_reactions(disp_meta.get("reactions"))
        reacted = {"reactions": reactions} if reactions else {}

        if disp_kind == "hidden":
            continue
        is_machinery = (
            (disp_kind in _MACHINERY_KINDS)
            if disp_kind is not None
            else (role == "user" and any(text.lstrip().startswith(pfx) for pfx in _SYNTHETIC_USER_PREFIXES))
        )
        if is_machinery and role == "user":
            out.append({
                "id": rid,
                "role": "system",
                "tone": "machinery",
                "summary": _machinery_summary(str(disp_kind) if disp_kind is not None else None, text, disp_meta.get("display_text")),
                "detail": _cap_machinery_detail(text.strip()),
                **({"ts": ts} if ts is not None else {}),
            })
            continue

        if role == "user":
            last_widget_id = None
            cleaned = _clean_user_message(text)
            if cleaned.strip():
                out.append({"id": rid, "role": "user", "content": cleaned, **({"ts": ts} if ts is not None else {}), **reacted})
        elif role == "assistant":
            reasoning = row.get("reasoning") if isinstance(row.get("reasoning"), str) and row["reasoning"].strip() else row.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning.strip():
                out.append({"id": f"{rid}-r", "role": "reasoning", "content": reasoning, **({"ts": ts} if ts is not None else {})})
            if text.strip():
                rewritten = rewrite_agent_media(text)
                pieces = split_cards_and_text(rewritten, fallback_widget_id=last_widget_id)
                part_n = 0
                for piece in pieces:
                    if piece["kind"] == "text" and piece["text"].strip():
                        pid = rid if part_n == 0 else f"{rid}-p{part_n}"
                        out.append({
                            "id": pid,
                            "role": "assistant",
                            "content": piece["text"].strip(),
                            **({"ts": ts} if ts is not None else {}),
                            **(reacted if part_n == 0 else {}),
                        })
                        part_n += 1
                    elif piece["kind"] == "activity":
                        out.append({
                            "id": f"{rid}-ui{piece['index']}",
                            "role": "activity",
                            "activityType": "open-generative-ui",
                            "activityContent": piece["content"],
                            **({"ts": ts} if ts is not None else {}),
                        })
        elif role == "tool":
            tname = str(row.get("name") or row.get("tool_name") or "tool")
            if tname == _REACT_TOOL:
                continue
            if tname == "widget":
                wid = extract_widget_id(text)
                if wid:
                    last_widget_id = wid
            call_id = str(row.get("tool_call_id") or f"{rid}-t")
            args = row.get("args") if row.get("args") is not None else ({"context": row["context"]} if row.get("context") else {})
            out.append({
                "id": rid,
                "role": "assistant",
                **({"ts": ts} if ts is not None else {}),
                "toolCalls": [{"id": call_id, "type": "function", "function": {"name": tname, "arguments": json.dumps(args, ensure_ascii=False)}}],
            })
            capped = text[:20_000]
            if lazy_tools and len(capped) > 800:
                cached_tools[call_id] = capped
                out.append({"id": f"{rid}-res", "role": "tool", "toolCallId": call_id, "content": "", "contentPending": True})
            else:
                out.append({"id": f"{rid}-res", "role": "tool", "toolCallId": call_id, "content": capped})

            if is_browser_tool(tname):
                card = build_browser_live_activity(
                    session_id,
                    active=False,
                    args=args,
                    result=text,
                    fallback_label=extract_browser_label(args),
                    fallback_url=extract_browser_url_hint(args),
                    ts=float(ts) if isinstance(ts, (int, float)) else None,
                )
                if card.get("snapshotUrl") or card.get("url") or card.get("title"):
                    out.append({
                        "id": f"{rid}-browser",
                        "role": "activity",
                        "activityType": "hermes-browser-live",
                        "activityContent": card,
                        **({"ts": ts} if ts is not None else {}),
                    })

    if cached_tools:
        store_tool_results(session_id, cached_tools)
    return out


def _paged_row(row):
    row = dict(row)
    if row.get("row_id") is None:
        row["row_id"] = str(uuid.uuid4())
    if row.get("role") == "tool":
        # Provider call IDs may repeat across turns. Keep lazy results distinct
        # and reuse the same cache key when a page is read again.
        key = json.dumps([row.get("tool_call_id"), row.get("text"), row.get("content")])
        row["tool_call_id"] = f"history-{uuid.uuid5(uuid.NAMESPACE_URL, key)}"
    return row


async def _history_page(session_id, profile, limit, cursor=None, *, inline_images=True):
    params = {"session_id": session_id, "order": "latest", "limit": limit, "inline_images": inline_images}
    if cursor:
        params["cursor"] = cursor
    page = await dispatch_rpc("session.transcript", params, profile=profile)
    rows = page["rows"]
    next_cursor = page.get("next_cursor")
    for index in reversed(range(len(rows))):
        if rows[index].get("row_kind") == "compaction":
            rows = rows[index + 1:]
            next_cursor = None
            break
    return rows, next_cursor, bool(page.get("reset"))


async def _preceding_widget(session_id, profile, rows, cursor):
    # Only a directive before the first turn boundary can need earlier context.
    for row in rows:
        if row.get("display_kind") == "hidden":
            continue
        if row.get("role") == "user":
            return None
        if row.get("role") == "assistant" and "::widget" in (row.get("text") or row.get("content") or ""):
            break
    else:
        return None

    # Match the legacy 300-row lookback without returning extra messages.
    for _ in range(3):
        if not cursor:
            break
        older, cursor, reset = await _history_page(session_id, profile, 100, cursor, inline_images=False)
        if reset:
            break
        for row in reversed(older):
            if row.get("display_kind") == "hidden":
                continue
            if row.get("role") == "user":
                return None
            if row.get("role") == "tool" and (row.get("name") or row.get("tool_name")) == "widget":
                widget_id = extract_widget_id(row.get("text") or row.get("content") or "")
                if widget_id:
                    return widget_id
    return None


async def _fetch_history_rows(session_id: str, *, profile: str | None = None, max_rows: int = 300) -> list[dict[str, Any]]:
    pages: list[list[dict[str, Any]]] = []
    cursor: str | None = None
    total = 0
    for _ in range(4):
        rows, cursor, reset = await _history_page(session_id, profile, min(200, max_rows - total), cursor)
        if reset:
            pages.clear()
            total = 0
        pages.append(rows)
        total += len(rows)
        if not cursor or total >= max_rows:
            break
    pages.reverse()
    flat: list[dict[str, Any]] = []
    for p in pages:
        flat.extend(p)
    return flat[-max_rows:]


async def ensure_thread_record(thread_id: str) -> dict[str, Any]:
    reg = get_registry()
    rec = reg.get(thread_id)
    if rec:
        return rec
    # If thread_id itself is already a stored Hermes session id, bind it directly.
    if thread_id.startswith(("local-", "tg-", "dc-", "api-")):
        return reg.put({"threadId": thread_id, "sessionId": thread_id, "createdAt": int(time.time() * 1000)})
    created = await dispatch_rpc("session.create", {"source": "gui", "follow_profile_config": True})
    sid = str((created or {}).get("session_id") or thread_id)
    learn_fences(sid, created)
    return reg.put({"threadId": thread_id, "sessionId": sid, "createdAt": int(time.time() * 1000)})


async def _adopt_resumed(
    thread_id: str,
    resumed: dict[str, Any],
    *,
    profile: str | None = None,
    status_only: bool = False,
    lazy_tools: bool = False,
    history_limit: int | None = None,
    history_cursor: str | None = None,
) -> dict[str, Any]:
    from .state import enable_live_reasoning_if_unset
    sid = str(resumed.get("session_id") or thread_id)
    learn_fences(sid, resumed)
    mark_subscribed(sid, profile=profile)
    enable_live_reasoning_if_unset(sid, profile=profile)
    reg = get_registry()
    existing = reg.get(thread_id) or reg.by_session(sid) or {}
    rec = {
        **existing,
        "threadId": thread_id,
        "sessionId": sid,
        "createdAt": existing.get("createdAt") or int(time.time() * 1000),
    }
    if profile:
        rec["profile"] = profile
    reg.put(rec)

    active_subagents: list[str] = []
    pending_subagents = False
    try:
        roster = await dispatch_rpc("subagent.list", {"session_id": sid}, profile=profile)
        children = (roster or {}).get("subagents") or []
        active_subagents = [str(c["subagent_id"]) for c in children if isinstance(c, dict) and c.get("status") == "running" and c.get("subagent_id")]
        pending_subagents = any(isinstance(c, dict) and c.get("status") in ("queued", "running") for c in children)
    except Exception:
        pass

    initial_widget_id = None
    paging = {}
    if status_only:
        rows = []
    elif history_limit:
        rows, cursor, reset = await _history_page(sid, profile, history_limit, history_cursor)
        initial_widget_id = await _preceding_widget(sid, profile, rows, cursor)
        paging = {"historyCursor": cursor, "historyReset": reset}
        # Tool rows without a stored ID must not collide across pages.
        rows = [_paged_row(row) for row in rows]
    else:
        rows = await _fetch_history_rows(sid, profile=profile)
    messages = to_agui_messages(rows, sid, lazy_tools=lazy_tools, initial_widget_id=initial_widget_id)
    info = dict(resumed.get("info") or {}) if isinstance(resumed.get("info"), dict) else {}
    has_fusion = bool(rec.get("fusion"))
    info.update({
        "fusion_active": has_fusion,
        "fusion_routing": has_fusion,
        "active_subagents": active_subagents,
    })
    return {
        "threadId": thread_id,
        "sessionId": sid,
        "messages": messages,
        "running": bool(resumed.get("running")) or pending_subagents,
        **paging,
        "prompts": resumed.get("prompts") or [],
        "info": info,
    }


def register_thread_routes(app_routes: list, *, cache: SwrCache, hub: FrangePushHub, external_agents, delete_external) -> None:
    from starlette.routing import Route

    async def open_thread(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            sid = str(body.get("sessionId") or body.get("threadId") or "").strip()
            if not sid:
                return JSONResponse({"error": "sessionId required"}, status_code=400)
            status_only = body.get("statusOnly") is True
            lazy_tools = body.get("lazyTools") is True
            rec = get_registry().get(sid) or get_registry().by_session(sid) or {}
            if rec.get("agent"):
                return JSONResponse(external_agents.open(sid, status_only=status_only))
            profile = rec.get("profile")
            admission = body.get("admissionId")
            if status_only and admission:
                session_id = rec.get("sessionId") or sid
                receipt = await dispatch_rpc("prompt.receipt", {
                    "session_id": session_id, "admission_id": admission,
                }, profile=profile)
                if (receipt.get("admission_id") != admission
                        or receipt.get("status") not in ("queued", "started", "terminal")):
                    return JSONResponse({"error": "Turn status unavailable"}, status_code=503)
                result = {"threadId": sid, "sessionId": session_id, "messages": [],
                          "running": receipt["status"] != "terminal", "admissionId": admission}
                # The receipt already established ownership. Only show controls
                # for the exact execution, never a later turn in this session.
                generation = receipt.get("execution_generation")
                if receipt["status"] == "started" and isinstance(generation, int):
                    conn, _ = ensure_authority_connection()
                    if conn is not None:
                        if profile and profile != "default":
                            conn = conn._sibling_for(profile) or conn
                        live = conn.authority.sessions.get(session_id)
                        if live is not None:
                            result["prompts"] = live.controls.waiting_prompts(generation)
                return JSONResponse(result)
            limit = body.get("historyLimit")
            cursor = body.get("historyCursor")
            if limit is not None and (type(limit) is not int or not 1 <= limit <= 200):
                return JSONResponse({"error": "historyLimit must be 1 to 200"}, status_code=400)
            if cursor is not None and (not limit or not isinstance(cursor, str) or not cursor):
                return JSONResponse({"error": "Invalid history cursor"}, status_code=400)
            resumed = await dispatch_rpc(
                "session.resume",
                {"session_id": rec.get("sessionId") or sid, "omit_messages": True},
                profile=profile,
            )
            payload = await _adopt_resumed(sid, resumed, profile=profile, status_only=status_only,
                                           lazy_tools=lazy_tools, history_limit=limit, history_cursor=cursor)
            return JSONResponse(payload)
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def open_bot(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            prof_raw = str(body.get("profile") or "").strip()
            bot_profile = None if (not prof_raw or prof_raw == "default") else prof_raw
            status_only = body.get("statusOnly") is True
            lazy_tools = body.get("lazyTools") is True
            try:
                resumed = await dispatch_rpc("session.resume", {"title": "Bot Chat", "omit_messages": True}, profile=bot_profile)
            except RpcError as exc:
                if "not_found" not in str(exc).lower() and "not found" not in str(exc).lower():
                    raise
                if status_only:
                    return JSONResponse({"threadId": "", "sessionId": "", "messages": [], "running": False, "info": {}})
                created = await dispatch_rpc(
                    "session.create",
                    {"title": "Bot Chat", "source": "gui", "hidden": True, "follow_profile_config": True},
                    profile=bot_profile,
                )
                resumed = await dispatch_rpc(
                    "session.resume",
                    {"session_id": created["session_id"], "omit_messages": True},
                    profile=bot_profile,
                )
            tid = str(resumed.get("stored_session_id") or resumed.get("session_id") or "")
            payload = await _adopt_resumed(tid, resumed, profile=bot_profile, status_only=status_only, lazy_tools=lazy_tools)
            return JSONResponse(payload)
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def rename_thread(req: Request) -> JSONResponse:
        """Prepare or commit one fenced rename without creating a session or resolving unknown work."""
        try:
            body = await req.json() if req.method == "POST" else {}
            tid = str(body.get("sessionId") or req.query_params.get("sessionId") or "").strip()
            if not tid:
                return JSONResponse({"error": "sessionId required"}, status_code=400)
            rec = get_registry().get(tid) or get_registry().by_session(tid) or {}
            if rec.get("agent"):
                return JSONResponse({"error": "Renaming coding-agent threads is not supported."}, status_code=400)
            sid = str(rec.get("sessionId") or tid)
            profile = rec.get("profile")
            resumed = await dispatch_rpc("session.resume", {"session_id": sid, "omit_messages": True}, profile=profile)
            info = resumed.get("info") if isinstance(resumed.get("info"), dict) else {}
            if not isinstance(info.get("title"), str):
                return JSONResponse({"error": "The conversation title could not be verified."}, status_code=409)
            if info.get("title") == "Bot Chat":
                return JSONResponse({"error": "Bot Chat cannot be renamed."}, status_code=400)
            if req.method == "GET":
                if not isinstance(resumed.get("revision"), int):
                    return JSONResponse({"error": "Hermes did not provide a conversation revision."}, status_code=502)
                return JSONResponse({"sessionId": resumed.get("session_id") or sid,
                                     "title": info.get("title"), "revision": resumed["revision"],
                                     "generation": resumed.get("execution_generation")})
            title = body.get("title")
            revision = body.get("revision")
            if not isinstance(title, str) or not title.strip() or len(title.strip()) > 200 or type(revision) is not int:
                return JSONResponse({"error": "Enter a title of 1 to 200 characters."}, status_code=400)
            params = {"session_id": sid, "request_id": str(uuid.uuid4()), "expected_revision": revision,
                      "operation": "rename", "payload": {"title": title.strip()}}
            if type(body.get("generation")) is int:
                params["expected_generation"] = body["generation"]
            result = await dispatch_rpc("session.mutate", params, profile=profile)
            learn_fences(sid, result)
            cache.invalidate("sessions")
            hub.publish("sessions")
            if not isinstance(result, dict) or not isinstance(result.get("title"), str):
                return JSONResponse({"error": "Hermes accepted the change but did not return its title. Refresh the conversation list."}, status_code=502)
            return JSONResponse(result)
        except RpcError as exc:
            status = 409 if any(x in str(exc).lower() for x in ("revision_conflict", "stale_generation", "unknown_execution", "session_busy")) else 502
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=status)
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def tool_result_get(req: Request) -> JSONResponse:
        sid = (req.query_params.get("sessionId") or "").strip()
        call_id = (req.query_params.get("toolCallId") or "").strip()
        val = get_tool_result(sid, call_id)
        if val is None:
            return JSONResponse({"error": "no stored output for that tool call"}, status_code=404)
        return JSONResponse({"content": val})

    async def thread_model_get(req: Request) -> JSONResponse:
        try:
            tid = (req.query_params.get("threadId") or "").strip()
            refresh = req.query_params.get("refresh") == "1"
            rec = await ensure_thread_record(tid) if tid else {}
            sid = rec.get("sessionId") or tid
            profile = rec.get("profile")
            params: dict[str, Any] = {}
            if sid:
                params["session_id"] = sid
            if refresh:
                params["refresh"] = True
            res = await dispatch_rpc("model.options", params, profile=profile)
            return JSONResponse(res if isinstance(res, dict) else {})
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def thread_model_post(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            tid = str(body.get("threadId") or "").strip()
            rec = get_registry().get(tid) or {}
            if rec.get("agent"):
                return JSONResponse({"error": "This agent does not offer model selection yet"}, status_code=400)
            rec = await ensure_thread_record(tid)
            payload: dict[str, Any] = {"model": str(body.get("model") or "")}
            if body.get("provider"):
                payload["provider"] = str(body["provider"])
            # The reasoning level picked beside the model lands in the same fenced mutation, so the two
            # can never disagree. A level the route refuses fails the pick instead of being ignored.
            reasoning = body.get("reasoning")
            if isinstance(reasoning, str) and reasoning.strip():
                payload["reasoning"] = reasoning.strip()
            res = await mutate_session(rec["sessionId"], "model", payload, profile=rec.get("profile"))
            if rec.get("fusion"):
                get_registry().set_fusion(rec["sessionId"], None)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def thread_reasoning_post(req: Request) -> JSONResponse:
        """Change only the thinking level. No `effort` (or null) hands it back to the profile."""
        try:
            body = await req.json()
            tid = str(body.get("threadId") or "").strip()
            rec = get_registry().get(tid) or {}
            if rec.get("agent"):
                return JSONResponse({"error": "This agent does not offer reasoning control yet"}, status_code=400)
            rec = await ensure_thread_record(tid)
            effort = body.get("effort")
            payload = {"effort": effort.strip() if isinstance(effort, str) and effort.strip() else None}
            res = await mutate_session(rec["sessionId"], "reasoning", payload, profile=rec.get("profile"))
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def fusion_status(_req: Request) -> JSONResponse:
        key = resolve_fusion_key()
        return JSONResponse({"available": bool(key), "defaults": fusion_defaults()})

    async def thread_fusion_post(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            tid = str(body.get("threadId") or "").strip()
            if not tid:
                return JSONResponse({"error": "Fusion needs a Hermes conversation"}, status_code=400)
            rec = await ensure_thread_record(tid)
            if body.get("enabled") is True:
                if not resolve_fusion_key():
                    return JSONResponse({"error": "Add OPENROUTER_API_KEY to the Hermes .env file to enable Fusion routing."}, status_code=400)
                lead = body.get("lead")
                sidekick = body.get("sidekick")
                if not (isinstance(lead, dict) and lead.get("model") and lead.get("provider") and isinstance(sidekick, dict) and sidekick.get("model") and sidekick.get("provider")):
                    return JSONResponse({"error": "Configure both Fusion models and providers"}, status_code=400)
                fusion = {
                    "lead": {"model": str(lead["model"]), "provider": str(lead["provider"])},
                    "sidekick": {"model": str(sidekick["model"]), "provider": str(sidekick["provider"])},
                }
                await mutate_session(rec["sessionId"], "model", fusion["lead"], profile=rec.get("profile"))
                get_registry().set_fusion(rec["sessionId"], fusion)
                return JSONResponse({"enabled": True, **fusion})
            if body.get("enabled") is False:
                if isinstance(rec.get("fusion"), dict) and isinstance(rec["fusion"].get("lead"), dict):
                    await mutate_session(rec["sessionId"], "model", rec["fusion"]["lead"], profile=rec.get("profile"))
                get_registry().set_fusion(rec["sessionId"], None)
                return JSONResponse({"enabled": False})
            return JSONResponse({"error": "Set enabled to true or false"}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def thread_steer(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            tid = str(body.get("threadId") or "").strip()
            text = str(body.get("text") or "")
            rec = await ensure_thread_record(tid)
            sid = rec["sessionId"]
            profile = rec.get("profile")
            _, gen = get_fences(sid)
            last_err: Exception | None = None
            for offset in (0, 1, 2):
                try:
                    res = await dispatch_rpc(
                        "session.steer",
                        {"session_id": sid, "text": text, "execution_generation": gen + offset},
                        profile=profile,
                    )
                    learn_fences(sid, {"execution_generation": gen + offset})
                    return JSONResponse(res if isinstance(res, dict) else {"status": "queued"})
                except RpcError as exc:
                    last_err = exc
                    if isinstance(exc.data, dict) and "execution_generation" in exc.data:
                        learn_fences(sid, exc.data)
                    if "stale_generation" not in str(exc).lower():
                        raise
            raise last_err or RuntimeError("steer failed")
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def thread_interrupt(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            tid = str(body.get("threadId") or "").strip()
            rec = get_registry().get(tid) or {}
            if rec.get("agent"):
                external_agents.interrupt(tid)
                return JSONResponse({"ok": True})
            rec = await ensure_thread_record(tid)
            sid = rec["sessionId"]
            profile = rec.get("profile")
            await ensure_subscribed(sid, profile=profile)
            _, gen = get_fences(sid)
            try:
                await dispatch_rpc("session.interrupt", {"session_id": sid, "execution_generation": gen}, profile=profile)
            except RpcError as exc:
                if isinstance(exc.data, dict) and isinstance(exc.data.get("execution_generation"), int):
                    learn_fences(sid, exc.data)
                    await dispatch_rpc(
                        "session.interrupt",
                        {"session_id": sid, "execution_generation": exc.data["execution_generation"]},
                        profile=profile,
                    )
                else:
                    raise
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def prompts_respond(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            tid = str(body.get("threadId") or "").strip()
            kind = "approval" if body.get("kind") == "approval" else "clarify"
            prompt_id = str(body.get("promptId") or "")
            value = str(body.get("value") or "")
            rec = get_registry().get(tid) or {}
            if rec.get("agent"):
                ok = external_agents.answer(tid, prompt_id, value)
                return JSONResponse({"ok": ok}, status_code=200 if ok else 404)
            rec = await ensure_thread_record(tid)
            sid = rec["sessionId"]
            profile = rec.get("profile")
            await ensure_subscribed(sid, profile=profile)
            gen = body.get("generation") if isinstance(body.get("generation"), int) else get_fences(sid)[1]
            method = "approval.respond" if kind == "approval" else "clarify.respond"
            key = "choice" if kind == "approval" else "answer"
            try:
                res = await dispatch_rpc(
                    method,
                    {"session_id": sid, "execution_generation": gen, "prompt_id": prompt_id, key: value},
                    profile=profile,
                )
            except RpcError as exc:
                if isinstance(exc.data, dict) and isinstance(exc.data.get("execution_generation"), int):
                    learn_fences(sid, exc.data)
                    res = await dispatch_rpc(
                        method,
                        {"session_id": sid, "execution_generation": exc.data["execution_generation"], "prompt_id": prompt_id, key: value},
                        profile=profile,
                    )
                else:
                    raise
            return JSONResponse(res if isinstance(res, dict) else {"ok": True})
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    async def list_requests(req: Request) -> JSONResponse:
        sid = req.query_params.get("session_id")
        return JSONResponse({"requests": get_transport().pending_requests(sid)})

    async def answer_request(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            ok = get_transport().answer_request(str(body.get("id") or ""), body.get("result") or {})
            return JSONResponse({"ok": ok}, status_code=200 if ok else 404)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def delete_thread(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            tid = str(body.get("threadId") or "").strip()
            if tid:
                rec = get_registry().get(tid) or {}
                if rec.get("agent"):
                    await delete_external(rec)
                else:
                    get_registry().remove(tid)
                cache.invalidate("sessions")
                hub.publish("sessions")
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def refresh_runtime(req: Request) -> JSONResponse:
        try:
            tid = unquote(str(req.path_params.get("thread_id") or "")).strip()
            body = await req.json()
            rec = await ensure_thread_record(tid)
            sid = rec["sessionId"]
            profile = rec.get("profile")
            mode = str(body.get("mode") or "mcp").strip().lower()
            if mode == "mcp":
                res = await dispatch_rpc(
                    "session.reload_mcp",
                    {"session_id": sid, "confirm": body.get("confirm") is True, "always": body.get("always") is True},
                    profile=profile,
                )
                return JSONResponse(res if isinstance(res, dict) else {"ok": True})
            return JSONResponse({"ok": True, "mode": mode})
        except Exception as exc:
            return JSONResponse({"error": friendly_error_message(exc)}, status_code=502)

    app_routes.extend([
        Route("/api/threads/open", open_thread, methods=["POST"]),
        Route("/api/threads/rename", rename_thread, methods=["GET", "POST"]),
        Route("/api/bots/open", open_bot, methods=["POST"]),
        Route("/api/threads/tool-result", tool_result_get, methods=["GET"]),
        Route("/api/threads/model", thread_model_get, methods=["GET"]),
        Route("/api/threads/model", thread_model_post, methods=["POST"]),
        Route("/api/threads/reasoning", thread_reasoning_post, methods=["POST"]),
        Route("/api/fusion/status", fusion_status, methods=["GET"]),
        Route("/api/threads/fusion", thread_fusion_post, methods=["POST"]),
        Route("/api/threads/steer", thread_steer, methods=["POST"]),
        Route("/api/threads/interrupt", thread_interrupt, methods=["POST"]),
        Route("/api/prompts/respond", prompts_respond, methods=["POST"]),
        Route("/api/requests", list_requests, methods=["GET"]),
        Route("/api/requests/answer", answer_request, methods=["POST"]),
        Route("/api/threads", delete_thread, methods=["DELETE"]),
        Route("/api/threads/{thread_id:path}/refresh-runtime", refresh_runtime, methods=["POST"]),
    ])
