"""Opt-in foreground launcher: python -m hermes_cli.frange.

Use as the sole supervisor for the local Frange gateway on port 8788.
Set FRANGE_RECOVERY=1 in the Windows logon environment for the installed Python gateway task.
Only the launch profile's file-backed configuration participates in recovery.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener

from hermes_cli.config_backend import drop_other_access, read_config_doc, supports_file_tooling
from hermes_constants import get_hermes_home

log = logging.getLogger("frange.gateway")
_http = build_opener(ProxyHandler({}))


def ready() -> bool:
    try:
        with _http.open("http://127.0.0.1:8788/health", timeout=2) as response:
            result = json.loads(response.read(16384))
        return (isinstance(result, dict) and result.get("gateway") is True
                and result.get("service") == "hermes-native-frange")
    except (OSError, ValueError):
        return False


def valid(path: Path) -> bool:
    try:
        return isinstance(read_config_doc(path), dict)
    except OSError:
        raise
    except Exception:
        return False


def snapshot(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def restore(config: Path, healthy: Path, failed: bytes) -> bool:
    if not healthy.is_file() or healthy.is_symlink() or not valid(healthy):
        return False
    saved = healthy.read_bytes()
    if saved == failed or config.is_symlink() or config.read_bytes() != failed:
        return False
    # Preserve the exact edit, including comments. A concurrent edit takes priority.
    rejected = healthy.with_name(f"rejected-{time.time_ns()}.yaml")
    snapshot(rejected, failed)
    if config.read_bytes() != failed:
        return False
    snapshot(config, saved)
    drop_other_access(config)
    log.warning("Restored healthy gateway settings. Previous edit saved as %s", rejected.name)
    return True


def supervise(config: Path, launch, probe=ready, delay=time.sleep) -> int:
    healthy = config.parent / "backups" / "frange" / "healthy.yaml"
    failures = 0
    previous = None
    while True:
        if probe():
            log.error("A gateway is already listening. Refusing to start another.")
            return 1
        if config.is_symlink() or not config.is_file():
            log.error("Recovery requires an existing local configuration file.")
            return 78
        candidate = config.read_bytes()
        if not valid(config):
            if not restore(config, healthy, candidate):
                log.error("No valid recovery configuration available.")
                return 78
            candidate = config.read_bytes()
        child = launch()
        stable = 0
        try:
            while child.poll() is None:
                try:
                    child.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if stable >= 15:
                    continue
                stable = stable + 1 if probe() else 0
                if stable == 15 and child.poll() is None:
                    failures = 0
                    previous = None
                    if (config.is_file() and not config.is_symlink()
                            and config.read_bytes() == candidate and valid(config)):
                        snapshot(healthy, candidate)
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        code = child.returncode
        if code == 0:
            return 0
        failures += 1
        if failures >= 5:
            log.error("Gateway failed five times. Stopping automatic restarts.")
            return code
        if stable < 15 and (code == 78 or previous == candidate):
            if restore(config, healthy, candidate):
                previous = None
            elif code == 78:
                return code
        else:
            previous = candidate if stable < 15 else None
        delay(2 ** failures)


def main() -> int:
    if not supports_file_tooling():
        return 78
    command = [sys.executable, "-m", "hermes_cli.main", "gateway", "run"]
    child_env = os.environ.copy()
    child_env.pop("FRANGE_RECOVERY", None)
    return supervise(get_hermes_home() / "config.yaml", lambda: subprocess.Popen(command, env=child_env))


def run_logon_task() -> int:
    # The installed Windows wrapper parks exit 78. Avoid stacking Task Scheduler's
    # restart policy on top of the supervisor's retry budget.
    try:
        code = main()
    except OSError:
        log.exception("Unable to start Frange recovery")
        return 78
    return 78 if code else 0


if __name__ == "__main__":
    raise SystemExit(main())
