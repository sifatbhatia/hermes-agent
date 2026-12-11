"""Bounded, reconnectable Windows ConPTY sessions for native external agents.

This host accepts only already-authorized command and cwd values from its caller.
HTTP admission must resolve both from the server-owned agent catalogue.
"""
from __future__ import annotations

from collections import deque
import os
import re
import subprocess
import threading
from typing import Any

_DENY = re.compile(r"API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.I)
_PREFIX = ("FRANGE_", "BRIDGE_", "FUSION_", "OPENROUTER_")
_LIMIT = 2_000_000


def terminal_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _DENY.search(k) and not k.upper().startswith(_PREFIX)}
    env['TERM'] = 'xterm-256color'
    return env


class _Session:
    def __init__(self, process: Any):
        self.process = process
        self.lock = threading.Lock()
        self.chunks: deque[dict[str, Any]] = deque()
        self.size = 0
        self.sequence = 0
        self.running = True
        threading.Thread(target=self._read, daemon=True, name='frange-terminal-reader').start()

    def _read(self) -> None:
        try:
            while True:
                data = self.process.read(16384)
                if not data:
                    break
                with self.lock:
                    self.sequence += 1
                    self.chunks.append({'seq': self.sequence, 'data': data})
                    self.size += len(data)
                    while self.size > _LIMIT and len(self.chunks) > 1:
                        self.size -= len(self.chunks.popleft()['data'])
        except (EOFError, OSError):
            pass
        finally:
            with self.lock:
                self.running = False


class TerminalHost:
    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()

    def has_session(self, thread_id: str) -> bool:
        with self._lock:
            return thread_id in self._sessions

    def start(self, thread_id: str, argv: list[str], cwd: str) -> int:
        if not thread_id or not argv or not os.path.isdir(cwd):
            raise ValueError('invalid terminal session')
        with self._lock:
            old = self._sessions.get(thread_id)
            if old and old.running:
                return old.process.pid
            from winpty import PtyProcess
            proc = PtyProcess.spawn(subprocess.list2cmdline(argv), cwd=cwd, env=terminal_env(), dimensions=(30, 100))
            session = _Session(proc)
            self._sessions[thread_id] = session
            return proc.pid

    def _get(self, thread_id: str) -> _Session:
        with self._lock:
            session = self._sessions.get(thread_id)
        if session is None:
            raise ValueError('terminal is not running')
        return session

    def output(self, thread_id: str, after: int) -> dict[str, Any]:
        session = self._get(thread_id)
        with session.lock:
            return {'chunks': [c.copy() for c in session.chunks if c['seq'] > after], 'running': session.running}

    def input(self, thread_id: str, data: str) -> None:
        session = self._get(thread_id)
        if len(data) > 64000 or not session.running:
            raise ValueError('invalid terminal input')
        session.process.write(data)

    def resize(self, thread_id: str, cols: int, rows: int) -> None:
        session = self._get(thread_id)
        if not session.running or not 20 <= cols <= 500 or not 5 <= rows <= 300:
            raise ValueError('invalid terminal size')
        session.process.setwinsize(rows, cols)

    def stop(self, thread_id: str) -> None:
        session = self._get(thread_id)
        session.process.close(force=True)
        with session.lock:
            session.running = False

    def close(self) -> None:
        with self._lock:
            ids = list(self._sessions)
        for thread_id in ids:
            self.stop(thread_id)
