"""Native real-time AG-UI SSE turn streaming directly inside Hermes.

Exposes ``GET /copilotkit/info``, ``POST /copilotkit/agent/hermes/run``, and
``POST /copilotkit`` with full Interfrange parity:
- Host-scoped default + all 16 bot profiles
- Out-of-band attachment staging (``image.attach_bytes`` + ``file.attach``)
- Fusion lead/sidekick routing (``CUSTOM hermes.fusion.route``)
- Automatic ``unknown_execution`` recovery via ``prompt.resolve_unknown``
- Incremental streaming text deltas, reasoning deltas, tool calls, HITL approvals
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
    ensure_subscribed,
    friendly_error_message,
    get_registry,
    get_transport,
    learn_fences,
    mutate_session,
    resolve_unknown_executions,
)
from .widgets import extract_widget_id, split_cards_and_text

_SURFACE_NOTE_VERSION = 3
_SURFACE_NOTE = (
    "[Companion app] You are chatting inside Interfrange (native desktop/mobile client). "
    "Inline media: put `MEDIA:<abs-path>` on its own standalone line (never inside backticks). "
    "Interactive cards: use `widget` tool + `::widget{id=\"...\"}` or fenced ```ui-spec JSON blocks. "
    "Browser: start `browser_exec` code with a concise `# <step>` comment (max 60 chars); built-in "
    "`see()`, `click_mark()`, `watch_clip()`, `scroll_feed()`, and `media_watch` tool are available."
)
_IMAGE_EXTS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
_REACT_TOOL = "react_to_message"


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

        if not b64_val:
            failed.append(name)
            continue

        async def _attach_file() -> None:
            res = await dispatch_rpc(
                "file.attach",
                {"session_id": session_id, "data_url": f"data:{mime};base64,{b64_val}", "name": name},
                profile=profile,
            )
            ref_text = (res or {}).get("ref_text") if isinstance(res, dict) else None
            if ref_text:
                refs.append(str(ref_text))
            else:
                failed.append(name)

        try:
            ext = _image_ext(mime, name) if ptype == "image" else None
            if ptype == "image" and ext:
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


def register_agui_routes(app_routes: list, *, cache: SwrCache, hub: FrangePushHub) -> None:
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

        async def _stream() -> AsyncIterator[str]:
            started = time.perf_counter()
            yield _sse({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id, "timestamp": _now_ms()})

            reg = get_registry()
            rec = await ensure_thread_record(thread_id)
            rec["updatedAt"] = _now_ms()
            reg.put(rec)
            session_id = str(rec["sessionId"])
            profile = rec.get("profile")

            # Guarantee AuthorityConnection is subscribed to this session before submit/mutate
            # (prevents `permission_denied` / SUBSCRIPTION_REQUIRED on tabs opened before a gateway restart).
            await ensure_subscribed(session_id, profile=profile)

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
                yield _sse({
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
                prompt_text = f"{prompt_text}\n\n{_SURFACE_NOTE}"
                rec["told"] = True
                rec["toldVersion"] = _SURFACE_NOTE_VERSION
                rec["toldAt"] = now_ms
                reg.put(rec)

            # Subscribe to in-process host-scoped event bus BEFORE submitting so zero events are lost.
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

            def _on_frame(frame: dict[str, Any]) -> None:
                sid = frame.get("session_id")
                if not sid and isinstance(frame.get("params"), dict):
                    sid = frame["params"].get("session_id")
                if sid and sid != session_id:
                    return
                if not loop.is_closed():
                    loop.call_soon_threadsafe(queue.put_nowait, frame)

            off = get_transport().on_frame(_on_frame)
            try:
                cache.invalidate("sessions")

                async def _submit() -> dict[str, Any]:
                    return await dispatch_rpc(
                        "prompt.submit",
                        {"session_id": session_id, "text": prompt_text, "submission_id": str(uuid.uuid4())},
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
                base_id = f"m-{uuid.uuid4().hex[:10]}"
                msg_id = base_id
                seg_n = 0
                text_open = False
                reasoning_open = False
                buf_text: list[str] = []
                in_special_block = False
                last_widget_id: str | None = None
                model_name: str | None = None
                provider_name: str | None = None
                usage: dict[str, Any] = {}
                tool_names: dict[str, str] = {}
                quiet_tools: set[str] = set()
                browser_tools: dict[str, dict[str, str]] = {}

                # Emit any already-open HITL requests for this session
                for pending_req in get_transport().pending_requests(session_id):
                    tname = f"hermes_request_{pending_req['method'].replace('.', '_')}"
                    yield _sse({"type": "TOOL_CALL_START", "toolCallId": pending_req["id"], "toolCallName": tname, "parentMessageId": msg_id, "timestamp": _now_ms()})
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

                    # HITL server->client request arriving mid-turn
                    if "method" in frame and frame.get("id") is not None and "result" not in frame and "error" not in frame:
                        rid = str(frame["id"])
                        tname = f"hermes_request_{str(frame['method']).replace('.', '_')}"
                        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
                        yield _sse({"type": "TOOL_CALL_START", "toolCallId": rid, "toolCallName": tname, "parentMessageId": msg_id, "timestamp": _now_ms()})
                        yield _sse({"type": "TOOL_CALL_ARGS", "toolCallId": rid, "delta": json.dumps({**params, "requestId": rid}), "timestamp": _now_ms()})
                        yield _sse({"type": "TOOL_CALL_END", "toolCallId": rid, "timestamp": _now_ms()})
                        continue

                    frame_aid = frame.get("admission_id")
                    if admission_id and frame_aid and str(frame_aid) != admission_id:
                        continue

                    ev = str(frame.get("event") or frame.get("type") or "")
                    payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
                    if isinstance(payload.get("model"), str) and payload["model"]:
                        model_name = payload["model"]
                    if isinstance(payload.get("provider"), str) and payload["provider"]:
                        provider_name = payload["provider"]
                    if isinstance(payload.get("usage"), dict):
                        usage = payload["usage"]

                    if ev in ("reasoning.delta", "reasoning.available"):
                        delta = payload.get("text")
                        if isinstance(delta, str) and delta:
                            if not reasoning_open:
                                reasoning_open = True
                                yield _sse({"type": "REASONING_MESSAGE_START", "messageId": f"{msg_id}-reasoning", "role": "reasoning", "timestamp": _now_ms()})
                            yield _sse({"type": "REASONING_MESSAGE_CONTENT", "messageId": f"{msg_id}-reasoning", "delta": delta, "timestamp": _now_ms()})

                    elif ev == "message.delta":
                        delta = payload.get("text")
                        if isinstance(delta, str) and delta:
                            if reasoning_open:
                                reasoning_open = False
                                yield _sse({"type": "REASONING_MESSAGE_END", "messageId": f"{msg_id}-reasoning", "timestamp": _now_ms()})
                            buf_text.append(delta)
                            joined = "".join(buf_text)
                            # Hold streaming if inside a ```ui-spec / ```widget / ::widget / MEDIA: line so cards/images never flash raw syntax.
                            if not in_special_block and ("```ui-spec" in joined or "```widget" in joined or "::widget" in joined or "MEDIA:" in joined):
                                in_special_block = True
                            if not in_special_block:
                                if not text_open:
                                    text_open = True
                                    yield _sse({"type": "TEXT_MESSAGE_START", "messageId": msg_id, "role": "assistant", "timestamp": _now_ms()})
                                yield _sse({"type": "TEXT_MESSAGE_CONTENT", "messageId": msg_id, "delta": delta, "timestamp": _now_ms()})

                    elif ev == "tool.start":
                        tid = str(payload.get("tool_id") or uuid.uuid4().hex[:8])
                        tname = str(payload.get("name") or "tool")
                        if tname == _REACT_TOOL:
                            quiet_tools.add(tid)
                            continue
                        if text_open:
                            text_open = False
                            yield _sse({"type": "TEXT_MESSAGE_END", "messageId": msg_id, "timestamp": _now_ms()})
                            seg_n += 1
                            msg_id = f"{base_id}-s{seg_n}"
                            buf_text.clear()
                            in_special_block = False
                        if reasoning_open:
                            reasoning_open = False
                            yield _sse({"type": "REASONING_MESSAGE_END", "messageId": f"{msg_id}-reasoning", "timestamp": _now_ms()})
                        tool_names[tid] = tname
                        yield _sse({"type": "TOOL_CALL_START", "toolCallId": tid, "toolCallName": f"hermes_{tname}", "parentMessageId": msg_id, "timestamp": _now_ms()})
                        args = payload.get("args")
                        args_txt = payload.get("args_text") or (json.dumps(args, ensure_ascii=False) if args is not None else "")
                        if args_txt:
                            yield _sse({"type": "TOOL_CALL_ARGS", "toolCallId": tid, "delta": str(args_txt), "timestamp": _now_ms()})
                        yield _sse({"type": "TOOL_CALL_END", "toolCallId": tid, "timestamp": _now_ms()})

                        if is_browser_tool(tname):
                            act_id = f"{base_id}-browser-{tid}"
                            card = build_browser_live_activity(session_id, active=True, args=args if args is not None else args_txt)
                            browser_tools[tid] = {"activityId": act_id, "label": card["label"], "url": card["url"]}
                            yield _sse({
                                "type": "ACTIVITY_SNAPSHOT",
                                "messageId": act_id,
                                "activityType": "hermes-browser-live",
                                "content": card,
                                "timestamp": _now_ms(),
                            })

                    elif ev == "tool.complete":
                        tid = str(payload.get("tool_id") or "")
                        if not tid:
                            continue
                        raw_res = payload.get("result_text") or payload.get("summary") or payload.get("result") or ""
                        res_text = raw_res if isinstance(raw_res, str) else json.dumps(raw_res, ensure_ascii=False)
                        if tid in quiet_tools:
                            try:
                                parsed = json.loads(res_text)
                                if isinstance(parsed, dict) and parsed.get("success"):
                                    yield _sse({"type": "CUSTOM", "name": "hermes.reaction", "value": parsed, "timestamp": _now_ms()})
                            except Exception:
                                pass
                            continue
                        if tool_names.get(tid) == "widget":
                            wid = extract_widget_id(res_text)
                            if wid:
                                last_widget_id = wid
                        bcard = browser_tools.get(tid)
                        if bcard:
                            settled = build_browser_live_activity(
                                session_id,
                                active=False,
                                result=raw_res,
                                fallback_label=bcard["label"],
                                fallback_url=bcard["url"],
                                ts=time.time(),
                            )
                            yield _sse({
                                "type": "ACTIVITY_SNAPSHOT",
                                "messageId": bcard["activityId"],
                                "activityType": "hermes-browser-live",
                                "content": settled,
                                "timestamp": _now_ms(),
                            })
                        yield _sse({"type": "TOOL_CALL_RESULT", "messageId": f"res-{tid}", "toolCallId": tid, "content": res_text[:20_000], "timestamp": _now_ms()})

                    elif ev in ("message.complete", "turn.complete", "turn.error", "turn.cancelled"):
                        if reasoning_open:
                            reasoning_open = False
                            yield _sse({"type": "REASONING_MESSAGE_END", "messageId": f"{msg_id}-reasoning", "timestamp": _now_ms()})

                        full_text = "".join(buf_text)
                        if in_special_block and full_text.strip():
                            if text_open:
                                text_open = False
                                yield _sse({"type": "TEXT_MESSAGE_END", "messageId": msg_id, "timestamp": _now_ms()})
                            rewritten = rewrite_agent_media(full_text)
                            pieces = split_cards_and_text(rewritten, fallback_widget_id=last_widget_id)
                            part_i = 0
                            for piece in pieces:
                                if piece["kind"] == "text" and piece["text"].strip():
                                    pid = f"{msg_id}-r{part_i}"
                                    part_i += 1
                                    yield _sse({"type": "TEXT_MESSAGE_START", "messageId": pid, "role": "assistant", "timestamp": _now_ms()})
                                    yield _sse({"type": "TEXT_MESSAGE_CONTENT", "messageId": pid, "delta": piece["text"], "timestamp": _now_ms()})
                                    yield _sse({"type": "TEXT_MESSAGE_END", "messageId": pid, "timestamp": _now_ms()})
                                elif piece["kind"] == "activity":
                                    yield _sse({
                                        "type": "ACTIVITY_SNAPSHOT",
                                        "messageId": f"{msg_id}-ui{piece['index']}",
                                        "activityType": "open-generative-ui",
                                        "content": piece["content"],
                                        "timestamp": _now_ms(),
                                    })
                        elif text_open:
                            text_open = False
                            yield _sse({"type": "TEXT_MESSAGE_END", "messageId": msg_id, "timestamp": _now_ms()})

                        in_tok = usage.get("input_tokens") or usage.get("prompt_tokens")
                        out_tok = usage.get("output_tokens") or usage.get("completion_tokens")
                        cache_tok = usage.get("cache_read_tokens") or usage.get("cached_tokens") or usage.get("cache_read_input_tokens")
                        cache_pct = min(100, round((cache_tok / in_tok) * 100)) if (isinstance(in_tok, (int, float)) and in_tok > 0 and isinstance(cache_tok, (int, float))) else None

                        yield _sse({"type": "CUSTOM", "name": "hermes.fusion", "value": {"active": bool(fusion_cfg)}, "timestamp": _now_ms()})
                        metrics: dict[str, Any] = {"durationMs": int((time.perf_counter() - started) * 1000)}
                        if model_name:
                            metrics["model"] = model_name
                        if provider_name:
                            metrics["provider"] = provider_name
                        if in_tok is not None:
                            metrics["inputTokens"] = in_tok
                        if out_tok is not None:
                            metrics["outputTokens"] = out_tok
                        if cache_tok is not None:
                            metrics["cacheReadTokens"] = cache_tok
                        if cache_pct is not None:
                            metrics["cacheHitPct"] = cache_pct
                        yield _sse({"type": "CUSTOM", "name": "hermes.turn.metrics", "value": metrics, "timestamp": _now_ms()})

                        if ev == "turn.error":
                            err_raw = str(payload.get("error") or "turn failed")
                            yield _sse({"type": "RUN_ERROR", "message": friendly_error_message(RuntimeError(err_raw)), "timestamp": _now_ms()})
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
