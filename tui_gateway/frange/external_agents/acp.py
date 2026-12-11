"""Concurrent JSON-RPC transport for a local ACP agent subprocess.

The renderer may disconnect while a turn is running, so connection ownership belongs
to the gateway, not to an individual HTTP request. Agent-initiated permissions are
cancelled unless the caller supplies an explicit responder.
"""
from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import threading
from collections.abc import Callable
from typing import Any

_PRIVATE_PREFIX = ("FRANGE_", "HERMES_FRANGE_", "BRIDGE_", "FUSION_")


def child_environment(base: dict[str, str]) -> dict[str, str]:
    """Keep gateway credentials private while preserving the agent's provider login."""
    return {name: value for name, value in base.items()
            if not name.upper().startswith(_PRIVATE_PREFIX)}


class AcpConnection:
    def __init__(
        self,
        argv: list[str],
        *,
        cwd: str,
        on_update: Callable[[dict[str, Any]], None],
        on_request: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._ids = itertools.count(1)
        self._on_update = on_update
        self._on_request = on_request
        self._closed = False
        self._process = subprocess.Popen(
            argv, cwd=cwd, env=child_environment(dict(os.environ) if env is None else env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            bufsize=1, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self._reader = threading.Thread(target=self._read, name="frange-acp-reader", daemon=True)
        self._reader.start()

    def _send(self, frame: dict[str, Any]) -> None:
        payload = json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            if self._closed or self._process.stdin is None:
                raise RuntimeError("ACP connection closed")
            try:
                self._process.stdin.write(payload)
                self._process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise RuntimeError("ACP connection closed") from exc

    def request(self, method: str, params: dict[str, Any], *, timeout: float = 30, after_send: Callable[[], None] | None = None) -> dict[str, Any]:
        request_id = next(self._ids)
        result: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._pending_lock:
            if self._closed:
                raise RuntimeError("ACP connection closed")
            self._pending[request_id] = result
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            if after_send:
                after_send()
            try:
                frame = result.get(timeout=timeout)
            except queue.Empty as exc:
                raise TimeoutError(f"ACP {method} timed out") from exc
            if "error" in frame:
                raise RuntimeError(str(frame["error"]))
            return frame.get("result") or {}
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _respond(self, frame: dict[str, Any]) -> None:
        method = frame["method"]
        params = frame.get("params") or {}
        if self._on_request is None:
            if method == "session/request_permission":
                response = {"result": {"outcome": {"outcome": "cancelled"}}}
            else:
                response = {"error": {"code": -32601, "message": "Unsupported client request"}}
        else:
            try:
                response = {"result": self._on_request(method, params)}
            except Exception as exc:
                response = {"error": {"code": -32603, "message": str(exc)}}
        try:
            self._send({"jsonrpc": "2.0", "id": frame["id"], **response})
        except RuntimeError:
            return

    def _read(self) -> None:
        assert self._process.stdout is not None
        try:
            for line in self._process.stdout:
                try:
                    frame = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(frame, dict):
                    continue
                if "method" in frame:
                    if "id" in frame:
                        threading.Thread(target=self._respond, args=(frame,), daemon=True).start()
                    elif frame["method"] == "session/update":
                        self._on_update(frame.get("params") or {})
                elif "id" in frame:
                    with self._pending_lock:
                        pending = self._pending.get(frame["id"])
                        if pending is not None and pending.empty():
                            pending.put_nowait(frame)
        finally:
            with self._pending_lock:
                self._closed = True
                for pending in self._pending.values():
                    if pending.empty():
                        pending.put_nowait({"error": "ACP process exited"})

    def close(self) -> None:
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=3)
        self._reader.join(timeout=3)
        if self._process.stdin:
            self._process.stdin.close()
