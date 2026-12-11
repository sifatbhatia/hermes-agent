"""A gateway-owned ACP session, independent of a connected HTTP client."""
from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from .acp import AcpConnection


class AcpSession:
    def __init__(
        self, argv: list[str], *, cwd: str,
        on_update: Callable[[dict[str, Any]], None],
        on_request: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.cwd = cwd
        self._connection = AcpConnection(argv, cwd=cwd, on_update=on_update, on_request=on_request, env=env)
        self._turn_lock = threading.Lock()
        self.session_id: str | None = None
        self.capabilities: dict[str, Any] = {}

    def open(self, *, resume_id: str | None = None) -> str:
        try:
            info = self._connection.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "frange", "title": "Interfrange", "version": "1.0.0"},
            }, timeout=60)
            self.capabilities = info.get("agentCapabilities") or {}
            if resume_id:
                if not self.capabilities.get("loadSession"):
                    raise RuntimeError("This agent cannot resume an existing session")
                self._connection.request("session/load", {"sessionId": resume_id, "cwd": self.cwd, "mcpServers": []}, timeout=60)
                self.session_id = resume_id
            else:
                result = self._connection.request("session/new", {"cwd": self.cwd, "mcpServers": []}, timeout=60)
                self.session_id = str(result["sessionId"])
            return self.session_id
        except Exception:
            self.close()
            raise

    def prompt(self, text: str, *, timeout: float = 3600, after_send: Callable[[], None] | None = None) -> dict[str, Any]:
        if self.session_id is None:
            raise RuntimeError("ACP session has not been opened")
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("ACP session already has a running turn")
        try:
            return self._connection.request("session/prompt", {
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": text}],
            }, timeout=timeout, after_send=after_send)
        finally:
            self._turn_lock.release()

    def cancel(self) -> None:
        if self.session_id is not None:
            self._connection.notify("session/cancel", {"sessionId": self.session_id})

    def close(self) -> None:
        self._connection.close()
