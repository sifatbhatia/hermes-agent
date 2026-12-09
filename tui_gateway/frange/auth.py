"""Bearer token loading/generation and LAN/Tailscale pairing links for native Interfrange.

Shares ``~/.hermes-companion/bridge.json`` with the legacy Node bridge so Windows,
iOS, and Android apps can switch seamlessly to native Hermes with zero re-pairing.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
from pathlib import Path
from typing import Any


def companion_data_dir() -> Path:
    override = os.environ.get("HERMES_COMPANION_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".hermes-companion"


def load_or_create_token(data_dir: Path | None = None) -> tuple[str, dict[str, Any]]:
    """Return ``(token, config_dict)`` from ``bridge.json``, creating one if absent."""
    env_token = os.environ.get("HERMES_FRANGE_TOKEN", "").strip()
    root = data_dir or companion_data_dir()
    cfg_path = root / "bridge.json"
    cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}
    token = env_token or str(cfg.get("token") or "").strip()
    if not token:
        token = secrets.token_urlsafe(24)
        cfg["token"] = token
        try:
            root.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(cfg_path, 0o600)
        except OSError:
            pass
    return token, cfg


def token_matches(auth_header: str | None, expected_token: str) -> bool:
    if not auth_header or not expected_token:
        return False
    want = f"Bearer {expected_token}".encode("utf-8")
    given = auth_header.encode("utf-8", errors="ignore")
    return len(given) == len(want) and hmac.compare_digest(given, want)


def pairing_links(port: int, token: str) -> list[dict[str, str]]:
    """Collect reachable localhost, LAN, and Tailscale pairing URLs."""
    links: list[dict[str, str]] = [
        {"label": "Desktop", "url": f"http://localhost:{port}/#pair={token}", "host": f"localhost:{port}"}
    ]
    seen = {"127.0.0.1", "localhost", "::1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip or ip in seen or ip.startswith("127.") or ip.startswith("169.254."):
                continue
            seen.add(ip)
            label = "Tailscale" if ip.startswith("100.") else "Network"
            links.append({"label": label, "url": f"http://{ip}:{port}/#pair={token}", "host": f"{ip}:{port}"})
    except OSError:
        pass
    return links
