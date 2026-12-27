"""Native real-time AG-UI SSE turn streaming directly inside Hermes.

Exposes ``GET /copilotkit/info``, ``POST /copilotkit/agent/hermes/run``, and
``POST /copilotkit`` with full Interfrange parity:
- Host-scoped default + all 16 bot profiles
- Out-of-band attachment staging (``image.attach_bytes`` + ``file.attach``)
- Fusion lead/sidekick routing (``CUSTOM hermes.fusion.route``)
- Automatic ``unknown_execution`` recovery via ``prompt.resolve_unknown``
- Incremental streaming text deltas, reasoning deltas, tool calls, subagents, steps, status, HITL approvals
- Live ``hermes-browser-live`` viewport cards + ``open-generative-ui`` (``ui-spec`` / ``::widget``)
- ``MEDIA:`` rewriting to ``frange-media:`` + ``CUSTOM hermes.turn.metrics``
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from typing import Any, AsyncIterator

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from .cache import SwrCache
from .fusion import decide_fusion_route, resolve_fusion_key
from .push_sse import FrangePushHub
from .routes_media import get_upload_store, rewrite_agent_media
from .routes_threads import (
    build_browser_live_activity,
    ensure_thread_record,
    is_browser_tool,
)
from .state import (
    RpcError,
    dispatch_rpc,
    ensure_authority_connection,
    ensure_subscribed,
    friendly_error_message,
    get_registry,
    get_transport,
    mutate_session,
    resolve_unknown_executions,
    store_tool_results,
    unwrap_event_frame,
)
from .widgets import extract_widget_id, split_cards_and_text

_SURFACE_NOTE_VERSION = 4
_SURFACE_NOTE = (
    "[Companion app] You are chatting inside Interfrange (native desktop/mobile client). "
    "Inline media: put `MEDIA:<abs-path>` on its own standalone line (never inside backticks). "
    "Interactive cards: use `widget` tool + `::widget{id=\"...\"}` or fenced ```ui-spec JSON blocks. "
    "Browser: start `browser_exec` code with a concise `# <step>` comment (max 60 chars); built-in "
    "`see()`, `click_mark()`, `watch_clip()`, `scroll_feed()`, and `media_watch` tool are available."
)
_BOT_DM_NOTE = (
    " This is a private 1:1 direct message with Sifat (NOT a group chat/room with other bots — "
    "reply directly to Sifat; do not assume other group members are present)."
)
_IMAGE_EXTS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
_REACT_TOOL = "react_to_message"
_MACHINERY_DISPLAY_KINDS = frozenset({
    "process_complete",
    "async_delegation_complete",
    "internal_notification",
    "plugin_card",
})
_UI_FENCE_OPEN_RE = re.compile(r"^\s*```(?:ui-spec|widget)\b", re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, separators=(',', ':'), ensure_ascii=False)}\n\n"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _image_ext(mime: str | None, name: str) -> str | None:
    clean_mime = (mime or "").lower().split(";")[0].strip()
    if clean_mime in _IMAGE_EXTS:
        return _IMAGE_EXTS[clean_mime]
    suf = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if suf in ("png", "jpg", "jpeg", "gif", "webp"):
        return "jpg" if suf == "jpeg" else suf
    return None


def _normalize_reactions(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            emoji = str(item.get("emoji") or "").strip()
            if emoji:
                out.append({"emoji": emoji, "author": str(item.get("author") or item.get("by") or "agent")})
        elif isinstance(item, str) and item.strip():
            out.append({"emoji": item.strip(), "author": "agent"})
    return out


def _maybe_special_prefix(partial: str) -> bool:
    """True when an incomplete line could still become a UI fence, `::widget`, `MEDIA:`, or local-path link."""
    s = partial.lstrip()
    if not s:
        return False
    if s.startswith(("`", "::", ":", "MEDIA:")):
        return True
    if len(s) < 6 and "MEDIA:".startswith(s):
        return True
    if "MEDIA:" in partial or "::widget" in partial or "](" in partial or "```" in partial:
        return True
    return False


class AguiTurnTranslator:
    """Stateful Hermes gateway-event -> AG-UI event translator (1:1 parity with bridge translate.ts)."""

    def __init__(self, session_id: str, admission_id: str, *, base_id: str | None = None) -> None:
        self.session_id = session_id
        self.admission_id = admission_id
        self.base_id = base_id or f"m-{uuid.uuid4().hex[:10]}"
        self.seg = 0
        self.msg_id = f"{self.base_id}-m0"
        self.tools_open_in_seg = False
        self.text_open = False
        self.reasoning_open = False
        self.open_step: str | None = None

        self.line_buf = ""
        self.in_fence = False
        self.fence_buf = ""
        self.ui_card_count = 0

        self.model_name: str | None = None
        self.provider_name: str | None = None
        self.usage: dict[str, Any] = {}
        self.tool_names: dict[str, str] = {}
        self.tool_args_sent: set[str] = set()
        self.quiet_tools: set[str] = set()
        self.browser_tools: dict[str, dict[str, str]] = {}
        self.children: set[str] = set()
        self.working_children: set[str] = set()
        self.last_widget_id: str | None = None

    def _advance_segment(self) -> None:
        if not self.tools_open_in_seg:
            return
        self.tools_open_in_seg = False
        self.seg += 1
        self.msg_id = f"{self.base_id}-m{self.seg}"

    def _emit_text_delta(self, out: list[dict[str, Any]], text: str) -> None:
        if not text:
            return
        if not self.text_open:
            self.text_open = True
            out.append({"type": "TEXT_MESSAGE_START", "messageId": self.msg_id, "role": "assistant", "timestamp": _now_ms()})
        out.append({"type": "TEXT_MESSAGE_CONTENT", "messageId": self.msg_id, "delta": text, "timestamp": _now_ms()})

    def _close_reasoning(self, out: list[dict[str, Any]]) -> None:
        if self.reasoning_open:
            self.reasoning_open = False
            out.append({"type": "REASONING_MESSAGE_END", "messageId": f"{self.msg_id}-reasoning", "timestamp": _now_ms()})

    def _close_text(self, out: list[dict[str, Any]]) -> None:
        if self.text_open:
            self.text_open = False
            out.append({"type": "TEXT_MESSAGE_END", "messageId": self.msg_id, "timestamp": _now_ms()})

    def _emit_cards_and_text(self, out: list[dict[str, Any]], raw_text: str) -> None:
        rewritten = rewrite_agent_media(raw_text)
        pieces = split_cards_and_text(rewritten, fallback_widget_id=self.last_widget_id)
        for piece in pieces:
            if piece["kind"] == "text":
                if piece["text"]:
                    self._emit_text_delta(out, piece["text"])
            elif piece["kind"] == "activity":
                self._close_reasoning(out)
                self._close_text(out)
                self.seg += 1
                self.msg_id = f"{self.base_id}-m{self.seg}"
                card_id = f"{self.base_id}-ui-{self.ui_card_count}"
                self.ui_card_count += 1
                out.append({
                    "type": "ACTIVITY_SNAPSHOT",
                    "messageId": card_id,
                    "activityType": "open-generative-ui",
                    "content": piece["content"],
                    "timestamp": _now_ms(),
                })

    def _feed_text(self, out: list[dict[str, Any]], delta: str) -> None:
        self.line_buf += delta
        while "\n" in self.line_buf:
            line, self.line_buf = self.line_buf.split("\n", 1)
            full_line = line + "\n"
            if self.in_fence:
                self.fence_buf += full_line
                if _FENCE_CLOSE_RE.match(line):
                    block = self.fence_buf
                    self.fence_buf = ""
                    self.in_fence = False
                    self._emit_cards_and_text(out, block)
            else:
                if _UI_FENCE_OPEN_RE.match(line):
                    self.in_fence = True
                    self.fence_buf = full_line
                elif "::widget" in line:
                    self._emit_cards_and_text(out, full_line)
                else:
                    self._emit_text_delta(out, rewrite_agent_media(full_line))

        if not self.in_fence and self.line_buf and not _maybe_special_prefix(self.line_buf):
            chunk = self.line_buf
            self.line_buf = ""
            self._emit_text_delta(out, chunk)

    def _flush_text(self, out: list[dict[str, Any]]) -> None:
        if self.in_fence:
            block = self.fence_buf + self.line_buf
            self.fence_buf = ""
            self.line_buf = ""
            self.in_fence = False
            if block:
                self._emit_cards_and_text(out, block)
        elif self.line_buf:
            tail = self.line_buf
            self.line_buf = ""
            if "::widget" in tail or "```ui-spec" in tail or "```widget" in tail:
                self._emit_cards_and_text(out, tail)
            else:
                self._emit_text_delta(out, rewrite_agent_media(tail))

    def _begin_tools(self, out: list[dict[str, Any]]) -> str:
        self._flush_text(out)
        self._close_reasoning(out)
        self._close_text(out)
        self.tools_open_in_seg = True
        return f"{self.base_id}-t{self.seg}"

    def _finish_turn(self, out: list[dict[str, Any]], *, failed: str | None = None) -> tuple[list[dict[str, Any]], bool, str | None]:
        self._flush_text(out)
        if self.open_step:
            out.append({"type": "STEP_FINISHED", "stepName": self.open_step, "timestamp": _now_ms()})
            self.open_step = None
        self._close_reasoning(out)
        self._close_text(out)
        return out, True, failed

    def handle_frame(self, frame: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, str | None]:
        """Translate one raw transport frame. Returns ``(agui_events, done, error_message)``."""
        out: list[dict[str, Any]] = []

        # Server -> client HITL JSON-RPC request arriving mid-turn
        if "method" in frame and frame.get("id") is not None and "result" not in frame and "error" not in frame:
            rid = str(frame["id"])
            tname = f"hermes_request_{str(frame['method']).replace('.', '_')}"
            params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
            parent = self._begin_tools(out)
            out.append({"type": "TOOL_CALL_START", "toolCallId": rid, "toolCallName": tname, "parentMessageId": parent, "timestamp": _now_ms()})
            out.append({"type": "TOOL_CALL_ARGS", "toolCallId": rid, "delta": json.dumps({**params, "requestId": rid}), "timestamp": _now_ms()})
            out.append({"type": "TOOL_CALL_END", "toolCallId": rid, "timestamp": _now_ms()})
            return out, False, None

        ev_obj = unwrap_event_frame(frame)
        frame_aid = ev_obj.get("admission_id")
        if self.admission_id and frame_aid and str(frame_aid) != self.admission_id:
            return out, False, None

        ev = str(ev_obj.get("type") or ev_obj.get("event") or "")
        payload = ev_obj.get("payload") if isinstance(ev_obj.get("payload"), dict) else {}

        if isinstance(payload.get("model"), str) and payload["model"]:
            self.model_name = payload["model"]
        if isinstance(payload.get("provider"), str) and payload["provider"]:
            self.provider_name = payload["provider"]
        if isinstance(payload.get("usage"), dict):
            self.usage = payload["usage"]

        if ev == "message.start":
            disp_kind = str(payload.get("display_kind") or "")
            if disp_kind in _MACHINERY_DISPLAY_KINDS:
                summary = str(payload.get("display_text") or "").strip() or "Background notice"
                detail = str(payload.get("text") or "")
                out.append({
                    "type": "CUSTOM",
                    "name": "hermes.system",
                    "value": {"tone": "machinery", "summary": summary, "detail": detail},
                    "timestamp": _now_ms(),
                })
            self._advance_segment()
            return out, False, None

        if ev in ("reasoning.delta", "reasoning.available"):
            delta = payload.get("text")
            if isinstance(delta, str) and delta:
                self._advance_segment()
                if not self.reasoning_open:
                    self.reasoning_open = True
                    out.append({"type": "REASONING_MESSAGE_START", "messageId": f"{self.msg_id}-reasoning", "role": "reasoning", "timestamp": _now_ms()})
                out.append({"type": "REASONING_MESSAGE_CONTENT", "messageId": f"{self.msg_id}-reasoning", "delta": delta, "timestamp": _now_ms()})
            return out, False, None

        if ev == "thinking.delta":
            # Kawaii spinner status (e.g. "(¬‿¬) brainstorming..."). Keep it strictly separate
            # from reasoning content so the collapsible Work header displays it without polluting
            # the expanded reasoning transcript.
            status_text = str(payload.get("text") or "").strip()
            out.append({
                "type": "CUSTOM",
                "name": "hermes.thinking",
                "value": {"text": status_text},
                "timestamp": _now_ms(),
            })
            return out, False, None

        if ev == "message.delta":
            delta = payload.get("text")
            if isinstance(delta, str) and delta:
                self._advance_segment()
                self._close_reasoning(out)
                self._feed_text(out, delta)
            return out, False, None

        if ev == "message.interim":
            # Interim assistant commentary emitted alongside tool calls (e.g., Codex Responses API
            # or non-streamed progress notes). Seal it as its own assistant bubble so Interfrange
            # shows the same mid-turn replies Telegram does.
            text = payload.get("text")
            already_streamed = payload.get("already_streamed") is True
            if isinstance(text, str) and text.strip():
                if not already_streamed:
                    self._advance_segment()
                    self._close_reasoning(out)
                    self._feed_text(out, text)
                self._flush_text(out)
                self._close_text(out)
                self.seg += 1
                self.msg_id = f"{self.base_id}-m{self.seg}"
            elif already_streamed and self.text_open:
                self._flush_text(out)
                self._close_text(out)
                self.seg += 1
                self.msg_id = f"{self.base_id}-m{self.seg}"
            return out, False, None

        if ev == "message.reaction":
            out.append({
                "type": "CUSTOM",
                "name": "hermes.reaction",
                "value": {
                    "rowId": payload.get("row_id") if isinstance(payload.get("row_id"), int) else None,
                    "role": str(payload.get("role") or "user"),
                    "reactions": _normalize_reactions(payload.get("reactions")),
                },
                "timestamp": _now_ms(),
            })
            return out, False, None

        if ev == "tool.start":
            tid = str(payload.get("tool_id") or "")
            if not tid:
                return out, False, None
            tname = str(payload.get("name") or "tool")
            if tname == _REACT_TOOL:
                self.quiet_tools.add(tid)
                return out, False, None
            self.tool_names[tid] = tname
            parent = self._begin_tools(out)
            out.append({"type": "TOOL_CALL_START", "toolCallId": tid, "toolCallName": f"hermes_{tname}", "parentMessageId": parent, "timestamp": _now_ms()})
            args = payload.get("args")
            args_txt = payload.get("args_text") if isinstance(payload.get("args_text"), str) else (json.dumps(args, ensure_ascii=False) if args is not None else "")
            if args_txt and tid not in self.tool_args_sent:
                self.tool_args_sent.add(tid)
                out.append({"type": "TOOL_CALL_ARGS", "toolCallId": tid, "delta": args_txt, "timestamp": _now_ms()})
            out.append({"type": "TOOL_CALL_END", "toolCallId": tid, "timestamp": _now_ms()})
            if is_browser_tool(tname):
                act_id = f"{self.base_id}-browser-{tid}"
                card = build_browser_live_activity(self.session_id, active=True, args=args if args is not None else args_txt)
                self.browser_tools[tid] = {"activityId": act_id, "label": card["label"], "url": card["url"]}
                out.append({
                    "type": "ACTIVITY_SNAPSHOT",
                    "messageId": act_id,
                    "activityType": "hermes-browser-live",
                    "content": card,
                    "timestamp": _now_ms(),
                })
            return out, False, None

        if ev == "tool.generating":
            tid = str(payload.get("tool_id") or "")
            delta = payload.get("args_text") if isinstance(payload.get("args_text"), str) else (payload.get("delta") if isinstance(payload.get("delta"), str) else "")
            if tid and delta and tid not in self.tool_args_sent and tid not in self.quiet_tools:
                out.append({"type": "TOOL_CALL_ARGS", "toolCallId": tid, "delta": delta, "timestamp": _now_ms()})
            return out, False, None

        if ev == "tool.complete":
            tid = str(payload.get("tool_id") or "")
            if not tid:
                return out, False, None
            raw_result = payload.get("result")
            if isinstance(payload.get("result_text"), str) and payload["result_text"]:
                display_raw: Any = payload["result_text"]
            elif isinstance(payload.get("summary"), str) and payload["summary"]:
                display_raw = payload["summary"]
            elif raw_result is not None:
                display_raw = raw_result
            else:
                display_raw = ""
            res_text = display_raw if isinstance(display_raw, str) else json.dumps(display_raw, ensure_ascii=False)

            if tid in self.quiet_tools:
                try:
                    parsed = raw_result if isinstance(raw_result, dict) else json.loads(res_text)
                    if isinstance(parsed, dict) and parsed.get("success"):
                        out.append({
                            "type": "CUSTOM",
                            "name": "hermes.reaction",
                            "value": {
                                "rowId": parsed.get("row_id") if isinstance(parsed.get("row_id"), int) else None,
                                "role": "user",
                                "reactions": _normalize_reactions(parsed.get("reactions")),
                            },
                            "timestamp": _now_ms(),
                        })
                except Exception:
                    pass
                return out, False, None

            capped = res_text[:20_000]
            store_tool_results(self.session_id, {tid: capped})

            if self.tool_names.get(tid) == "widget":
                raw_widget = raw_result if isinstance(raw_result, str) else (json.dumps(raw_result, ensure_ascii=False) if raw_result is not None else res_text)
                wid = extract_widget_id(raw_widget)
                if wid:
                    self.last_widget_id = wid

            bcard = self.browser_tools.get(tid)
            if bcard:
                settled = build_browser_live_activity(
                    self.session_id,
                    active=False,
                    result=raw_result if raw_result is not None else display_raw,
                    fallback_label=bcard["label"],
                    fallback_url=bcard["url"],
                    ts=time.time(),
                )
                out.append({
                    "type": "ACTIVITY_SNAPSHOT",
                    "messageId": bcard["activityId"],
                    "activityType": "hermes-browser-live",
                    "content": settled,
                    "timestamp": _now_ms(),
                })

            out.append({"type": "TOOL_CALL_RESULT", "messageId": f"res-{tid}", "toolCallId": tid, "content": capped, "timestamp": _now_ms()})
            if payload.get("inline_diff") or payload.get("image_path") or payload.get("todos"):
                out.append({
                    "type": "CUSTOM",
                    "name": "hermes.tool.extras",
                    "value": {
                        "toolId": tid,
                        "inlineDiff": payload.get("inline_diff"),
                        "imagePath": payload.get("image_path"),
                        "todos": payload.get("todos"),
                    },
                    "timestamp": _now_ms(),
                })
            return out, False, None

        if ev in ("subagent.spawn_requested", "subagent.start"):
            child_id = str(payload.get("subagent_id") or "")
            if not child_id:
                return out, False, None
            if ev == "subagent.start" and child_id not in self.working_children:
                self.working_children.add(child_id)
                out.append({"type": "CUSTOM", "name": "hermes.subagent", "value": {"id": child_id, "phase": "running"}, "timestamp": _now_ms()})
            if child_id in self.children:
                return out, False, None
            self.children.add(child_id)
            tool_id = f"subagent-{child_id}"
            parent = self._begin_tools(out)
            out.append({"type": "TOOL_CALL_START", "toolCallId": tool_id, "toolCallName": "hermes_delegated_agent", "parentMessageId": parent, "timestamp": _now_ms()})
            goal = str(payload.get("goal") or payload.get("text") or "").strip()
            model = str(payload.get("model") or "").strip()
            details = "\n".join(x for x in (goal, f"Model: {model}" if model else "") if x)
            if details:
                out.append({"type": "TOOL_CALL_ARGS", "toolCallId": tool_id, "delta": details, "timestamp": _now_ms()})
            out.append({"type": "TOOL_CALL_END", "toolCallId": tool_id, "timestamp": _now_ms()})
            return out, False, None

        if ev == "subagent.complete":
            child_id = str(payload.get("subagent_id") or "")
            if not child_id or child_id not in self.children:
                return out, False, None
            if child_id in self.working_children:
                self.working_children.discard(child_id)
                out.append({"type": "CUSTOM", "name": "hermes.subagent", "value": {"id": child_id, "phase": "finished"}, "timestamp": _now_ms()})
            status = str(payload.get("status") or "").strip()
            summary = str(payload.get("summary") or "").strip()
            content = "\n".join(x for x in (f"Status: {status}" if status else "Finished", summary) if x)
            out.append({
                "type": "TOOL_CALL_RESULT",
                "messageId": f"subagent-result-{child_id}",
                "toolCallId": f"subagent-{child_id}",
                "content": content[:10_000],
                "timestamp": _now_ms(),
            })
            return out, False, None

        if ev == "agent.step":
            iteration = payload.get("iteration")
            if isinstance(iteration, int):
                if self.open_step:
                    out.append({"type": "STEP_FINISHED", "stepName": self.open_step, "timestamp": _now_ms()})
                self.open_step = f"iteration-{iteration}"
                out.append({"type": "STEP_STARTED", "stepName": self.open_step, "timestamp": _now_ms()})
            return out, False, None

        if ev == "status.update":
            out.append({
                "type": "CUSTOM",
                "name": "hermes.status",
                "value": {"text": payload.get("text") or payload.get("status") or "", "kind": payload.get("kind") or "status"},
                "timestamp": _now_ms(),
            })
            return out, False, None

        if ev == "todo.updated":
            out.append({
                "type": "CUSTOM",
                "name": "hermes.todos",
                "value": {"todos": payload.get("todos") if "todos" in payload else payload},
                "timestamp": _now_ms(),
            })
            return out, False, None

        if ev in ("approval.request", "clarify.request"):
            kind = "approval" if ev == "approval.request" else "clarify"
            prompt_id = str(payload.get("prompt_id") or "")
            if not prompt_id:
                return out, False, None
            tool_id = f"canonical-{prompt_id}"
            parent = self._begin_tools(out)
            args_payload = {**payload, "promptId": prompt_id, "canonical": True}
            if isinstance(ev_obj.get("execution_generation"), int) and "execution_generation" not in args_payload:
                args_payload["execution_generation"] = ev_obj["execution_generation"]
            out.append({"type": "TOOL_CALL_START", "toolCallId": tool_id, "toolCallName": f"hermes_prompt_{kind}", "parentMessageId": parent, "timestamp": _now_ms()})
            out.append({"type": "TOOL_CALL_ARGS", "toolCallId": tool_id, "delta": json.dumps(args_payload, ensure_ascii=False), "timestamp": _now_ms()})
            out.append({"type": "TOOL_CALL_END", "toolCallId": tool_id, "timestamp": _now_ms()})
            return out, False, None

        if ev in ("approval.settled", "clarify.settled"):
            out.append({
                "type": "CUSTOM",
                "name": "hermes.request.settled",
                "value": {"promptId": payload.get("prompt_id")},
                "timestamp": _now_ms(),
            })
            return out, False, None

        if ev == "error":
            msg = str(payload.get("message") or payload.get("error") or "session error")
            return self._finish_turn(out, failed=msg)

        if ev in ("message.complete", "turn.complete", "turn.error", "turn.cancelled"):
            err_msg: str | None = None
            if ev == "turn.error":
                err_msg = str(payload.get("error") or payload.get("message") or "turn failed")
            elif isinstance(payload.get("error"), str) and payload["error"].strip():
                err_msg = payload["error"].strip()
            elif payload.get("status") == "error":
                err_msg = str(payload.get("text") or "turn failed")
            return self._finish_turn(out, failed=err_msg)

        return out, False, None


def _stage_fallback_disk(raw_bytes: bytes, *, name: str, profile: str | None) -> str:
    """Persist an uploaded file into Hermes's own cache dir when RPC staging rejects size or source."""
    import os
    from pathlib import Path

    try:
        from hermes_constants import get_default_hermes_root
        root = Path(get_default_hermes_root())
    except Exception:
        root = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    home = root / "profiles" / profile if (profile and profile != "default") else root
    dest_dir = home / "cache" / "documents" / "interfrange-uploads"
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:120] or "file.bin"
    target = dest_dir / f"{uuid.uuid4().hex[:10]}_{safe}"
    target.write_bytes(raw_bytes)
    return str(target)


async def _stage_prompt(session_id: str, content: Any, *, profile: str | None) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    text_parts: list[str] = []
    refs: list[str] = []
    failed: list[str] = []
    uploads = get_upload_store()

    for idx, part in enumerate(content):
        if isinstance(part, str):
            text_parts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        ptype = str(part.get("type") or "")
        if ptype == "text":
            text_parts.append(str(part.get("text") or ""))
            continue

        meta = part.get("metadata") if isinstance(part.get("metadata"), dict) else {}
        src = part.get("source") if isinstance(part.get("source"), dict) else {}
        given = str(meta.get("filename") or meta.get("name") or "").strip()
        name = re.sub(r"[\\/]", "_", given) if given else f"attachment-{idx + 1}.bin"
        mime = str(src.get("mimeType") or "application/octet-stream")
        raw_bytes: bytes | None = None
        b64_val = ""

        if src.get("type") == "url" and isinstance(src.get("value"), str) and src["value"].startswith("upload:"):
            taken = uploads.take(src["value"][7:])
            if taken:
                raw_bytes, umeta = taken
                name = given or str(umeta.get("name") or name)
                mime = str(umeta.get("mimeType") or mime)
                b64_val = base64.b64encode(raw_bytes).decode("ascii")
        elif src.get("type") == "data" and isinstance(src.get("value"), str):
            b64_val = src["value"]
            try:
                raw_bytes = base64.b64decode(b64_val)
            except Exception:
                raw_bytes = None

        if not b64_val or not raw_bytes:
            failed.append(name)
            continue

        async def _attach_file() -> None:
            try:
                res = await dispatch_rpc(
                    "file.attach",
                    {"session_id": session_id, "data_url": f"data:{mime};base64,{b64_val}", "name": name},
                    profile=profile,
                )
                ref_text = (res or {}).get("ref_text") if isinstance(res, dict) else None
                if ref_text:
                    refs.append(str(ref_text))
                    return
            except Exception:
                pass
            # Direct disk fallback: handles large files (>25 MB) and Telegram-source sessions where
            # `file.attach` refuses because `policy_for_source` has no local-launch policy.
            saved = await asyncio.to_thread(_stage_fallback_disk, raw_bytes, name=name, profile=profile)
            if ptype == "image" or mime.startswith("image/"):
                refs.append(f"[User attached image: {name}] (saved at {saved})")
            else:
                refs.append(f"@file:{saved}")

        try:
            ext = _image_ext(mime, name) if ptype == "image" else None
            if ptype == "image" and ext and len(raw_bytes) <= 24 * 1024 * 1024:
                base = name.rsplit(".", 1)[0] if "." in name else name
                img_name = f"{base}.{ext}"
                try:
                    res = await dispatch_rpc(
                        "image.attach_bytes",
                        {"session_id": session_id, "content_base64": b64_val, "filename": img_name, "ext": ext},
                        profile=profile,
                    )
                    label = (res or {}).get("text") if isinstance(res, dict) else None
                    path = (res or {}).get("path") if isinstance(res, dict) else None
                    line = " ".join(x for x in (label or f"[User attached image: {img_name}]", f"(saved at {path})" if path else "") if x)
                    refs.append(line)
                except Exception:
                    await _attach_file()
            else:
                await _attach_file()
        except Exception:
            failed.append(name)

    parts = ["".join(text_parts).strip(), *refs]
    if failed:
        parts.append(f"(These attachments could not be delivered to you: {', '.join(failed)}.)")
    return "\n\n".join(p for p in parts if p)


def register_agui_routes(app_routes: list, *, cache: SwrCache, hub: FrangePushHub, external_agents) -> None:
    from starlette.routing import Route

    async def info(_req: Request) -> JSONResponse:
        return JSONResponse({
            "version": "1.0.0",
            "native": True,
            "agents": {"hermes": {"description": "Native Hermes Gateway (Interfrange Direct)"}},
        })

    async def run_agent(req: Request) -> StreamingResponse:
        body = await req.json()
        thread_id = str(body.get("threadId") or body.get("thread_id") or uuid.uuid4())
        run_id = str(body.get("runId") or body.get("run_id") or uuid.uuid4())
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        last_user_content: Any = ""
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                last_user_content = msg.get("content", "")
                break

        record = get_registry().get(thread_id) or {}
        if record.get("agent"):
            if isinstance(last_user_content, list):
                parts = [str(part.get("text") or "") for part in last_user_content if isinstance(part, dict) and part.get("type") == "text"]
                prompt = "\n".join(parts)
                if any(isinstance(part, dict) and part.get("type") != "text" for part in last_user_content):
                    prompt += "\n\n(Files attached in the app are not sent to coding agents yet.)"
            else:
                prompt = str(last_user_content or "")

            def external_stream():
                try:
                    for event in external_agents.run(thread_id, prompt, run_id):
                        yield _sse({**event, "timestamp": _now_ms()})
                except Exception as exc:
                    yield _sse({"type": "RUN_ERROR", "message": str(exc), "timestamp": _now_ms()})

            return StreamingResponse(external_stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

        async def _stream() -> AsyncIterator[str]:
            started = time.perf_counter()
            submission_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"interfrange/{thread_id}/{run_id}"))
            fusion_event = None

            reg = get_registry()
            rec = await ensure_thread_record(thread_id)
            rec["updatedAt"] = _now_ms()
            reg.put(rec)
            session_id = str(rec["sessionId"])
            profile = rec.get("profile")

            # Guarantee AuthorityConnection holds an active fanout subscription before submit/mutate.
            await ensure_subscribed(session_id, profile=profile)

            # A retry may have missed both the original acknowledgment and earlier
            # deltas. Recover from history before routing or consuming uploads again.
            conn, _ = ensure_authority_connection()
            prior = None
            if conn is not None:
                if profile and profile != "default":
                    conn = conn._sibling_for(profile) or conn
                prior = await asyncio.to_thread(
                    conn.authority.persistence.admissions.find,
                    principal_id=conn.actor.subject, session_id=session_id, request_id=submission_id,
                )
            if prior is not None:
                replay = await dispatch_rpc("prompt.receipt", {
                    "session_id": session_id, "admission_id": prior.admission_id,
                }, profile=profile)
                if replay.get("admission_id") != prior.admission_id:
                    raise RuntimeError("Hermes did not confirm prompt admission")
                yield _sse({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id,
                            "admissionId": prior.admission_id, "timestamp": _now_ms()})
                return

            # Optional Fusion routing before submit (works on default + all 16 bots!)
            fusion_cfg = rec.get("fusion") if isinstance(rec.get("fusion"), dict) else None
            if fusion_cfg and isinstance(fusion_cfg.get("lead"), dict) and isinstance(fusion_cfg.get("sidekick"), dict):
                ctx_rows: list[dict[str, str]] | None = None
                try:
                    tr = await dispatch_rpc(
                        "session.transcript",
                        {"session_id": session_id, "order": "latest", "limit": 8},
                        profile=profile,
                    )
                    raw_rows = (tr or {}).get("rows") if isinstance(tr, dict) else None
                    if isinstance(raw_rows, list):
                        recent = [
                            {"role": str(r["role"]), "text": str(r["text"]).split("\n\n[Companion app]")[0]}
                            for r in raw_rows
                            if isinstance(r, dict) and r.get("role") in ("user", "assistant") and isinstance(r.get("text"), str) and r["text"].strip()
                        ][-2:]
                        if recent and all(len(r["text"]) <= 800 for r in recent):
                            ctx_rows = recent
                except Exception:
                    pass
                decision = await decide_fusion_route(last_user_content, ctx_rows, resolve_fusion_key())
                selected = fusion_cfg[decision["route"]]
                await mutate_session(session_id, "model", selected, profile=profile)
                fusion_event = _sse({
                    "type": "CUSTOM",
                    "name": "hermes.fusion.route",
                    "value": {**decision, **selected},
                    "timestamp": _now_ms(),
                })

            prompt_text = await _stage_prompt(session_id, last_user_content, profile=profile)
            if not prompt_text.strip():
                yield _sse({"type": "RUN_ERROR", "message": "empty prompt", "timestamp": _now_ms()})
                return

            now_ms = _now_ms()
            stale_note = (
                not rec.get("told")
                or int(rec.get("toldVersion") or 1) < _SURFACE_NOTE_VERSION
                or (isinstance(rec.get("toldAt"), (int, float)) and now_ms - rec["toldAt"] > 12 * 3600 * 1000)
            )
            if stale_note:
                note = f"{_SURFACE_NOTE}{_BOT_DM_NOTE}" if (profile and profile != "default") else _SURFACE_NOTE
                prompt_text = f"{prompt_text}\n\n{note}"

            # Subscribe to in-process host-scoped event bus BEFORE submitting so zero events are lost.
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

            def _on_frame(frame: dict[str, Any]) -> None:
                ev_obj = unwrap_event_frame(frame)
                sid = ev_obj.get("session_id")
                if not sid and isinstance(frame.get("params"), dict):
                    sid = frame["params"].get("session_id")
                if not sid:
                    sid = frame.get("session_id")
                if sid != session_id:
                    return
                if not loop.is_closed():
                    loop.call_soon_threadsafe(queue.put_nowait, frame)

            off = get_transport().on_frame(_on_frame)
            try:
                cache.invalidate("sessions")

                async def _submit() -> dict[str, Any]:
                    return await dispatch_rpc(
                        "prompt.submit",
                        {"session_id": session_id, "text": prompt_text, "submission_id": submission_id},
                        profile=profile,
                    )

                try:
                    receipt = await _submit()
                except RpcError as exc:
                    msg = str(exc).lower()
                    if "permission_denied" in msg or "subscription" in msg:
                        await ensure_subscribed(session_id, profile=profile, force=True)
                        receipt = await _submit()
                    elif "unknown_execution" in msg and await resolve_unknown_executions(session_id, profile=profile):
                        receipt = await _submit()
                    else:
                        raise

                admission_id = str((receipt or {}).get("admission_id") or "")
                if not admission_id:
                    raise RuntimeError("Hermes did not confirm prompt admission")
                if stale_note:
                    rec["told"] = True
                    rec["toldVersion"] = _SURFACE_NOTE_VERSION
                    rec["toldAt"] = now_ms
                    reg.put(rec)
                yield _sse({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id,
                            "admissionId": admission_id, "timestamp": _now_ms()})
                if fusion_event:
                    yield fusion_event
                if receipt.get("status") == "terminal":
                    # A replay has no future frames. EOF triggers history recovery.
                    return
                translator = AguiTurnTranslator(session_id, admission_id)

                # Emit any already-open HITL requests for this session
                for pending_req in get_transport().pending_requests(session_id):
                    tname = f"hermes_request_{pending_req['method'].replace('.', '_')}"
                    yield _sse({"type": "TOOL_CALL_START", "toolCallId": pending_req["id"], "toolCallName": tname, "parentMessageId": translator.msg_id, "timestamp": _now_ms()})
                    yield _sse({"type": "TOOL_CALL_ARGS", "toolCallId": pending_req["id"], "delta": json.dumps({**pending_req["params"], "requestId": pending_req["id"]}), "timestamp": _now_ms()})
                    yield _sse({"type": "TOOL_CALL_END", "toolCallId": pending_req["id"], "timestamp": _now_ms()})

                while True:
                    if await req.is_disconnected():
                        break
                    try:
                        frame = await asyncio.wait_for(queue.get(), timeout=25.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue

                    events, done, failed = translator.handle_frame(frame)
                    for agui_ev in events:
                        yield _sse(agui_ev)

                    if done:
                        usage = translator.usage
                        in_tok = usage.get("input_tokens") or usage.get("prompt_tokens")
                        out_tok = usage.get("output_tokens") or usage.get("completion_tokens")
                        cache_tok = usage.get("cache_read_tokens") or usage.get("cached_tokens") or usage.get("cache_read_input_tokens")
                        cache_pct = (
                            min(100, round((cache_tok / in_tok) * 100))
                            if (isinstance(in_tok, (int, float)) and in_tok > 0 and isinstance(cache_tok, (int, float)))
                            else None
                        )

                        yield _sse({"type": "CUSTOM", "name": "hermes.fusion", "value": {"active": bool(fusion_cfg)}, "timestamp": _now_ms()})
                        metrics: dict[str, Any] = {"durationMs": int((time.perf_counter() - started) * 1000)}
                        if translator.model_name:
                            metrics["model"] = translator.model_name
                        if translator.provider_name:
                            metrics["provider"] = translator.provider_name
                        if in_tok is not None:
                            metrics["inputTokens"] = in_tok
                        if out_tok is not None:
                            metrics["outputTokens"] = out_tok
                        if cache_tok is not None:
                            metrics["cacheReadTokens"] = cache_tok
                        if cache_pct is not None:
                            metrics["cacheHitPct"] = cache_pct
                        yield _sse({"type": "CUSTOM", "name": "hermes.turn.metrics", "value": metrics, "timestamp": _now_ms()})

                        if failed:
                            yield _sse({"type": "RUN_ERROR", "message": friendly_error_message(RuntimeError(failed)), "timestamp": _now_ms()})
                        else:
                            yield _sse({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id, "timestamp": _now_ms()})
                        hub.publish("sessions")
                        break

            except Exception as exc:
                yield _sse({"type": "RUN_ERROR", "message": friendly_error_message(exc), "timestamp": _now_ms()})
            finally:
                off()

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    app_routes.extend([
        Route("/copilotkit/info", info, methods=["GET"]),
        Route("/copilotkit/agent/hermes/run", run_agent, methods=["POST"]),
        Route("/copilotkit", run_agent, methods=["POST"]),
    ])
