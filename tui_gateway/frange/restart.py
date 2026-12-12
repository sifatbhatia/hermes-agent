"""Restart the local Hermes gateway and wait for a fresh ready event."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any

from .state import get_transport, unwrap_event_frame

RESTART_TIMEOUT_MS = 120_000


def gateway_restart_command(
    platform: str | None = None,
    com_spec: str | None = None,
) -> list[str]:
    """Build the platform-specific ``hermes gateway restart`` invocation."""
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        com_spec = (os.environ.get("ComSpec") if com_spec is None else com_spec) or "cmd.exe"
        return [com_spec, "/d", "/s", "/c", "hermes", "gateway", "restart"]
    return ["hermes", "gateway", "restart"]


async def _run_gateway_restart(timeout_s: float) -> None:
    command = gateway_restart_command()
    try:
        process = await asyncio.create_subprocess_exec(*command)
    except OSError as exc:
        raise RuntimeError(f"hermes gateway restart failed: {exc}") from exc
    try:
        returncode = await asyncio.wait_for(process.wait(), timeout=max(0.001, timeout_s))
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise RuntimeError("hermes gateway restart timed out waiting for the restart command") from exc
    if returncode != 0:
        raise RuntimeError(f"hermes gateway restart failed: exited with code {returncode}")


async def restart_gateway(timeout_ms: int = RESTART_TIMEOUT_MS) -> None:
    """Run the local gateway restart command and wait at most ``timeout_ms`` for readiness."""
    ready = asyncio.Event()
    restart_started = False

    def on_frame(frame: Any) -> None:
        if not restart_started or not isinstance(frame, dict):
            return
        event = unwrap_event_frame(frame)
        if event.get("type") == "gateway.ready":
            ready.set()

    unsubscribe = get_transport().on_frame(on_frame)
    deadline = time.monotonic() + timeout_ms / 1000
    try:
        restart_started = True
        await _run_gateway_restart(max(0.001, deadline - time.monotonic()))
        if ready.is_set():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("hermes gateway restart timed out waiting for the gateway to reconnect")
        try:
            await asyncio.wait_for(ready.wait(), timeout=remaining)
        except TimeoutError as exc:
            raise RuntimeError("hermes gateway restart timed out waiting for the gateway to reconnect") from exc
    finally:
        unsubscribe()
