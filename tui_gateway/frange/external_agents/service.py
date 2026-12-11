"""Gateway-owned external agent threads and their reconnectable transcripts."""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from tui_gateway.frange.state import ThreadRegistry, _atomic_write_json

from .catalog import AgentCatalog
from .host import AcpSession


class ExternalAgentService:
    def __init__(self, root: Path, registry: ThreadRegistry | None = None) -> None:
        self.root = root
        self.catalog = AgentCatalog(root)
        self.registry = registry or ThreadRegistry(root / "threads.json")
        self._lock = threading.RLock()
        self._sessions: dict[str, AcpSession] = {}
        self._turns: dict[str, dict[str, Any]] = {}
        self._permissions: dict[str, dict[str, Any]] = {}

    def definition(self, agent_id: str):
        return next((d for d in self.catalog.definitions() if d.id == agent_id), None)

    @staticmethod
    def _close_text(turn: dict[str, Any]) -> None:
        if turn["started"]:
            kind = "REASONING_MESSAGE_END" if turn["active_kind"] == "reasoning" else "TEXT_MESSAGE_END"
            turn["events"].put({"type": kind, "messageId": turn["message_id"]})
            turn["started"] = False
            turn["active_kind"] = None
            turn["message_id"] = str(uuid.uuid4())

    def list_agents(self) -> dict[str, Any]:
        agents = []
        for definition in self.catalog.definitions():
            present = bool(shutil.which(definition.command)) and (not definition.requires or bool(shutil.which(definition.requires)))
            # The PTY frontend is not wired yet, so do not offer a dead end.
            available = present and definition.transport == "acp"
            note = None if available else ("Embedded terminal is not available yet" if definition.transport == "terminal" else "Not installed on this PC")
            agents.append({"id": definition.id, "name": definition.name, "available": available, "note": note, "source": "builtin", "transport": definition.transport})
        return {"agents": agents, "projects": [{"name": name} for name in self.catalog.projects()]}

    def create(self, agent_id: str, project: str | None) -> dict[str, Any]:
        definition = self.definition(agent_id)
        info = next((row for row in self.list_agents()["agents"] if row["id"] == agent_id), None)
        if not definition or not info or not info["available"]:
            raise ValueError("unknown or unavailable agent")
        cwd = self.catalog.resolve_project(project)
        thread_id = str(uuid.uuid4())
        now = int(time.time() * 1000)
        self.registry.put({"threadId": thread_id, "sessionId": f"acp:{thread_id}", "createdAt": now,
                           "updatedAt": now, "agent": agent_id, "cwd": str(cwd)})
        return {"threadId": thread_id, "agent": agent_id, "transport": definition.transport, "project": project or "Scratch"}

    def _record(self, thread_id: str) -> dict[str, Any]:
        record = self.registry.get(thread_id) or self.registry.by_session(thread_id)
        if not record or not record.get("agent"):
            raise ValueError("unknown external agent thread")
        return record

    def _file(self, thread_id: str) -> Path:
        uuid.UUID(thread_id)
        return self.root / "acp" / f"{thread_id}.json"

    def _history(self, thread_id: str) -> list[dict[str, Any]]:
        try:
            rows = json.loads(self._file(thread_id).read_text(encoding="utf-8"))
            return rows if isinstance(rows, list) else []
        except (OSError, ValueError):
            return []

    def list_threads(self) -> list[dict[str, Any]]:
        projects = {str(path): name for name, path in self.catalog.projects().items()}
        records = [r for r in self.registry.list() if r.get("agent")]
        records.sort(key=lambda r: r.get("updatedAt") or r.get("createdAt") or 0, reverse=True)
        with self._lock:
            return [{"threadId": r["threadId"], "agent": r["agent"], "title": r.get("title"),
                     "updatedAt": r.get("updatedAt"), "project": projects.get(r.get("cwd")),
                     "running": r["threadId"] in self._turns} for r in records]

    def open(self, thread_id: str, *, status_only: bool = False) -> dict[str, Any]:
        record = self._record(thread_id)
        thread_id = record["threadId"]
        definition = self.definition(record["agent"])
        with self._lock:
            running = thread_id in self._turns
            messages = [] if status_only else self._history(thread_id)
        return {"threadId": thread_id, "sessionId": record["sessionId"], "messages": messages,
                "running": running, "info": {"model": record.get("model") or (definition.name if definition else record["agent"])},
                "agent": {"id": record["agent"], "name": definition.name if definition else record["agent"],
                          "transport": "terminal" if record["agent"] == "freebuff" else (definition.transport if definition else "acp")}}

    def _session(self, record: dict[str, Any]) -> AcpSession:
        thread_id = record["threadId"]
        cwd = Path(str(record.get("cwd") or "")).resolve()
        if not any(cwd == path.resolve() for path in self.catalog.projects().values()):
            raise RuntimeError("thread workspace is no longer authorized")
        existing = self._sessions.get(thread_id)
        if existing:
            return existing
        definition = self.definition(record["agent"])
        if definition is None or definition.transport != "acp":
            raise RuntimeError("agent unavailable")
        executable = shutil.which(definition.command)
        if not executable:
            raise RuntimeError(f"{definition.name} is not installed")
        argv = [executable, *definition.args]
        if os.name == "nt" and Path(executable).suffix.lower() in (".cmd", ".bat"):
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", subprocess.list2cmdline(argv)]
        session = AcpSession(argv, cwd=str(cwd), on_update=lambda update: self._update(thread_id, update),
                             on_request=lambda method, params: self._request(thread_id, method, params))
        session_id = session.open(resume_id=record.get("acpSessionId"))
        record["acpSessionId"] = session_id
        self.registry.put(record)
        self._sessions[thread_id] = session
        return session

    def _request(self, thread_id: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method != "session/request_permission":
            raise ValueError("Unsupported client request")
        options = params.get("options") or []
        by_kind = {str(option.get("kind")): str(option.get("optionId")) for option in options
                   if isinstance(option, dict) and option.get("optionId")}
        choices = {"once": by_kind.get("allow_once"), "always": by_kind.get("allow_always"),
                   "deny": by_kind.get("reject_once") or by_kind.get("reject_always")}
        choices = {key: value for key, value in choices.items() if value}
        if not choices:
            return {"outcome": {"outcome": "cancelled"}}
        prompt_id = str(uuid.uuid4())
        pending = {"thread_id": thread_id, "choices": choices, "event": threading.Event(), "value": None}
        with self._lock:
            turn = self._turns.get(thread_id)
            if not turn or not turn["accept_updates"]:
                return {"outcome": {"outcome": "cancelled"}}
            self._permissions[prompt_id] = pending
            call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            raw = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
            command = next((str(raw[k]) for k in ("command", "cmd", "path", "filePath", "url") if raw.get(k)), "")
            call_id = "canonical-" + prompt_id
            arguments = json.dumps({"promptId": prompt_id, "canonical": True,
                "description": str(call.get("title") or "The agent wants to use a tool"),
                "command": command, "choices": list(choices)})
            self._close_text(turn)
            turn["events"].put({"type": "TOOL_CALL_START", "toolCallId": call_id, "toolCallName": "hermes_prompt_approval", "parentMessageId": turn["message_id"]})
            turn["events"].put({"type": "TOOL_CALL_ARGS", "toolCallId": call_id, "delta": arguments})
            turn["events"].put({"type": "TOOL_CALL_END", "toolCallId": call_id})
            turn["rows"].append({"id": turn["message_id"], "role": "assistant", "content": "", "toolCalls": [{"id": call_id, "type": "function", "function": {"name": "hermes_prompt_approval", "arguments": arguments}}]})
            turn["message_id"] = str(uuid.uuid4())
            _atomic_write_json(self._file(thread_id), turn["rows"])
        pending["event"].wait(timeout=600)
        with self._lock:
            self._permissions.pop(prompt_id, None)
            turn = self._turns.get(thread_id)
            if turn:
                result = "answered" if pending["value"] else "cancelled"
                turn["rows"].append({"id": "res-" + call_id, "role": "tool", "toolCallId": call_id, "content": result})
                _atomic_write_json(self._file(thread_id), turn["rows"])
                turn["events"].put({"type": "CUSTOM", "name": "hermes.request.settled", "value": {"promptId": prompt_id}})
        option_id = pending["value"]
        return {"outcome": {"outcome": "selected", "optionId": option_id} if option_id else {"outcome": "cancelled"}}

    def answer(self, thread_id: str, prompt_id: str, value: str) -> bool:
        with self._lock:
            pending = self._permissions.get(prompt_id)
            if not pending or pending["thread_id"] != thread_id or value not in pending["choices"]:
                return False
            pending["value"] = pending["choices"][value]
            pending["event"].set()
            return True

    def _update(self, thread_id: str, params: dict[str, Any]) -> None:
        update = params.get("update") or {}
        if update.get("sessionUpdate") in ("tool_call", "tool_call_update"):
            self._tool_update(thread_id, update)
            return
        update_kind = update.get("sessionUpdate")
        if update_kind not in ("agent_message_chunk", "agent_thought_chunk"):
            return
        kind = "reasoning" if update_kind == "agent_thought_chunk" else "assistant"
        content = update.get("content") or {}
        text = content.get("text") if content.get("type") == "text" else None
        if not isinstance(text, str) or not text:
            return
        with self._lock:
            turn = self._turns.get(thread_id)
            if not turn or not turn["accept_updates"]:
                return
            if turn["started"] and turn["active_kind"] != kind:
                self._close_text(turn)
            if not turn["started"]:
                turn["started"] = True
                turn["active_kind"] = kind
                prefix = "REASONING_MESSAGE" if kind == "reasoning" else "TEXT_MESSAGE"
                turn["events"].put({"type": prefix + "_START", "messageId": turn["message_id"], "role": kind})
                turn["text_row"] = {"role": kind, "id": turn["message_id"], "content": ""}
                turn["rows"].append(turn["text_row"])
            turn["text_row"]["content"] += text
            _atomic_write_json(self._file(thread_id), turn["rows"])
            prefix = "REASONING_MESSAGE" if kind == "reasoning" else "TEXT_MESSAGE"
            turn["events"].put({"type": prefix + "_CONTENT", "messageId": turn["message_id"], "delta": text})

    def _tool_update(self, thread_id: str, update: dict[str, Any]) -> None:
        call_id = str(update.get("toolCallId") or "")
        if not call_id:
            return
        with self._lock:
            turn = self._turns.get(thread_id)
            if not turn or not turn["accept_updates"]:
                return
            call = turn["tools"].setdefault(call_id, {"shown": False, "completed": False})
            call.update({k: v for k, v in update.items() if v is not None})
            status = call.get("status")
            if not call["shown"] and (call.get("rawInput") or status in ("in_progress", "completed", "failed")):
                self._close_text(turn)
                name = "hermes_" + str(call.get("title") or call.get("kind") or "tool")[:48]
                arguments = json.dumps(call.get("rawInput") or {}, ensure_ascii=False)
                turn["events"].put({"type": "TOOL_CALL_START", "toolCallId": call_id, "toolCallName": name, "parentMessageId": turn["message_id"]})
                turn["events"].put({"type": "TOOL_CALL_ARGS", "toolCallId": call_id, "delta": arguments})
                turn["events"].put({"type": "TOOL_CALL_END", "toolCallId": call_id})
                turn["rows"].append({"id": turn["message_id"], "role": "assistant", "content": "", "toolCalls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]})
                turn["message_id"] = str(uuid.uuid4())
                call["shown"] = True
            if call["shown"] and not call["completed"] and status in ("completed", "failed"):
                raw = call.get("rawOutput")
                result = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False) if raw is not None else ""
                result = result[:100000]
                turn["events"].put({"type": "TOOL_CALL_RESULT", "messageId": "res-" + call_id, "toolCallId": call_id, "content": result})
                turn["rows"].append({"id": "res-" + call_id, "role": "tool", "toolCallId": call_id, "content": result})
                call["completed"] = True
            _atomic_write_json(self._file(thread_id), turn["rows"])

    def run(self, thread_id: str, text: str, run_id: str) -> Iterator[dict[str, Any]]:
        record = self._record(thread_id)
        thread_id = record["threadId"]
        if not text.strip():
            raise ValueError("empty prompt")
        events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        with self._lock:
            if thread_id in self._turns:
                raise ValueError("agent already has a running turn")
            rows = self._history(thread_id)
            rows.append({"id": str(uuid.uuid4()), "role": "user", "content": text})
            _atomic_write_json(self._file(thread_id), rows)
            self._turns[thread_id] = {"events": events, "rows": rows, "message_id": str(uuid.uuid4()), "started": False, "active_kind": None, "tools": {}, "cancel_requested": False, "prompt_sent": False, "accept_updates": False}
            record["updatedAt"] = int(time.time() * 1000)
            record["title"] = record.get("title") or " ".join(text.split())[:60]
            self.registry.put(record)
        events.put({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id})
        threading.Thread(target=self._run_worker, args=(record, text, run_id), daemon=True).start()
        while True:
            event = events.get()
            if event is None:
                break
            yield event

    def _run_worker(self, record: dict[str, Any], text: str, run_id: str) -> None:
        thread_id = record["threadId"]
        with self._lock:
            turn = self._turns[thread_id]
        try:
            session = self._session(record)
            with self._lock:
                cancelled = turn["cancel_requested"]
                if not cancelled:
                    turn["accept_updates"] = True
            if cancelled:
                turn["events"].put({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id})
                return
            def prompt_sent() -> None:
                with self._lock:
                    turn["prompt_sent"] = True
                    should_cancel = turn["cancel_requested"]
                if should_cancel:
                    session.cancel()
            result = session.prompt(text, after_send=prompt_sent)
            self._close_text(turn)
            if result.get("stopReason") == "refusal":
                raise RuntimeError("The agent declined this request")
            turn["events"].put({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id})
        except Exception as exc:
            turn["events"].put({"type": "RUN_ERROR", "message": str(exc)})
        finally:
            with self._lock:
                self._turns.pop(thread_id, None)
            turn["events"].put(None)

    def interrupt(self, thread_id: str) -> None:
        record = self._record(thread_id)
        with self._lock:
            session = self._sessions.get(record["threadId"])
            turn = self._turns.get(record["threadId"])
            if turn:
                turn["cancel_requested"] = True
            should_cancel = bool(turn and turn["prompt_sent"] and session)
            for pending in self._permissions.values():
                if pending["thread_id"] == record["threadId"]:
                    pending["event"].set()
        if should_cancel:
            session.cancel()

    def remove(self, thread_id: str) -> None:
        record = self._record(thread_id)
        thread_id = record["threadId"]
        with self._lock:
            if thread_id in self._turns:
                raise ValueError("Cannot delete a running agent conversation")
            session = self._sessions.pop(thread_id, None)
        if session:
            session.close()
        self._file(thread_id).unlink(missing_ok=True)
        self.registry.remove(thread_id)

    def close(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            for pending in self._permissions.values():
                pending["event"].set()
        for session in sessions:
            session.close()
