"""Core native Interfrange REST routes backed directly by Hermes in-process state:
/health, /api/pairing, /api/sessions, /api/sessions/delete, /api/threads, /api/bots,
/api/bots/presence, /api/bots/config, /api/bots/create, /api/mcp/*, /api/system/machines, /api/rpc.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import socket
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml
from starlette.requests import Request
from starlette.responses import JSONResponse

from .auth import pairing_links
from .cache import SwrCache
from .presence import collect_bot_presence
from .push_sse import FrangePushHub

PROFILE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
PROVIDER_DEFAULT_URL = {
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "token-plan": "https://token-plan.maas.qwencloudapi.com/compatible-mode/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}
PROVIDER_ENV_KEY = {
    "nvidia": "NVIDIA_API_KEY",
    "token-plan": "HERMES_CUSTOM_TOKEN_PLAN_MAAS_QWENCLOUDAPI_COM_COMPATIBLE_MODE_V1_454A5CB9_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}


def _hermes_root() -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
        return home.parent.parent if home.parent.name == "profiles" else home


def _profile_home(profile: str) -> Path:
    if profile == "default":
        return _hermes_root()
    if not PROFILE_RE.match(profile):
        raise ValueError("Invalid profile name")
    return _hermes_root() / "profiles" / profile


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _clean_note(val: Any) -> Any:
    if not isinstance(val, str):
        return val
    idx = val.find("[Companion app]")
    return (val[:idx] if idx >= 0 else val).strip()


_BOUND_RUNNER: Any = None
_AUTH_CONN: Any = None


def bind_runner(runner: Any) -> None:
    global _BOUND_RUNNER, _AUTH_CONN
    _BOUND_RUNNER = runner
    _AUTH_CONN = None


class _NullTransport:
    desktop_local = True

    def write(self, _frame: Any) -> None:
        pass

    def close(self) -> None:
        pass


def _ensure_authority_connection() -> tuple[Any, Any]:
    global _AUTH_CONN
    transport = _NullTransport()
    runner = _BOUND_RUNNER
    authority = getattr(runner, "session_authority", None) if runner is not None else None
    if authority is None:
        return None, transport
    if _AUTH_CONN is not None and getattr(_AUTH_CONN, "authority", None) is authority:
        return _AUTH_CONN, getattr(_AUTH_CONN, "transport", transport)
    try:
        from gateway.session_controls import AuthorityConnection
        from gateway.session_contract import OPERATOR_CAPABILITIES
        caps = sorted(OPERATOR_CAPABILITIES)
    except Exception:
        from gateway.session_controls import AuthorityConnection
        caps = ["session:read", "session:write", "session:create", "session:delete", "profile:read", "profile:write", "groups:read", "groups:write"]
    _AUTH_CONN = AuthorityConnection(
        authority,
        transport,
        {
            "user_id": "frange",
            "provider": "local",
            "profile_id": getattr(authority, "profile_id", ""),
            "capabilities": caps,
            "native_bootstrap": True,
            "profile_scope": "all",
        },
        operator=True,
    )
    # Register as a native legacy transport so `session.list (scope=stored)` lists local conversations.
    try:
        native_map = getattr(authority, "_native_legacy_transports", None)
        if isinstance(native_map, dict):
            native_map[_AUTH_CONN.actor.transport_id] = _AUTH_CONN.actor
    except Exception:
        pass
    return _AUTH_CONN, transport


async def dispatch_rpc(method: str, params: dict[str, Any] | None = None) -> Any:
    """Invoke a gateway JSON-RPC method through the real ``AuthorityConnection`` + legacy fallback."""
    from tui_gateway import server as gw_server
    from tui_gateway.ws_legacy_fallback import dispatch_legacy

    req = {"id": f"frange-{time.monotonic_ns()}", "method": method, "params": params or {}}
    conn, transport = _ensure_authority_connection()
    if conn is not None:
        from gateway.session_authorities import owner_scope
        with owner_scope(conn.authority):
            resp = await conn.dispatch(req)
            err = resp.get("error") if isinstance(resp, dict) else None
            if isinstance(err, dict) and err.get("code") == -32601 and method in getattr(gw_server, "_methods", {}):
                resp = await asyncio.to_thread(dispatch_legacy, gw_server, req, transport, conn.actor)
    else:
        resp = await asyncio.to_thread(gw_server.dispatch, req, transport)
    if not isinstance(resp, dict):
        return {}
    if resp.get("error"):
        err = resp["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RuntimeError(msg or f"RPC {method} failed")
    return resp.get("result") if "result" in resp else resp


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_seatable(root_cfg: dict[str, Any], profile: str) -> bool:
    hr = root_cfg.get("hosted_rooms")
    if not isinstance(hr, dict):
        return False
    profs = hr.get("profiles")
    if isinstance(profs, dict):
        return profile in profs
    if isinstance(profs, list):
        return profile in profs
    return False


def _set_seatable(root_home: Path, profile: str, seatable: bool) -> None:
    cfg_path = root_home / "config.yaml"
    cfg = _read_yaml(cfg_path)
    hr = cfg.setdefault("hosted_rooms", {})
    if not isinstance(hr, dict):
        hr = {}
        cfg["hosted_rooms"] = hr
    profs = hr.get("profiles")
    if isinstance(profs, list):
        profs = {str(p): str((root_home / "profiles" / str(p)).as_posix()) for p in profs}
    elif not isinstance(profs, dict):
        profs = {}
    if seatable:
        profs[profile] = (root_home / "profiles" / profile).as_posix()
    else:
        profs.pop(profile, None)
    hr["profiles"] = profs
    _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))


def _copy_env_key(root_home: Path, target_home: Path, key_name: str) -> None:
    src = root_home / ".env"
    if not src.is_file():
        return
    line_to_copy = None
    for line in src.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.strip().startswith(f"{key_name}="):
            line_to_copy = line
            break
    if not line_to_copy:
        return
    dst = target_home / ".env"
    lines = dst.read_text(encoding="utf-8", errors="ignore").splitlines() if dst.is_file() else []
    if any(l.strip().startswith(f"{key_name}=") for l in lines):
        return
    lines.append(line_to_copy)
    _atomic_write(dst, "\n".join(lines) + "\n")


def register_core_routes(app_routes: list, *, runner: Any, cache: SwrCache, hub: FrangePushHub, port: int, token: str) -> None:
    from starlette.routing import Route

    bind_runner(runner)
    started_at = time.time()

    async def health(_req: Request) -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "hermes": "running",
            "native": True,
            "push": True,
            "uptimeSeconds": int(time.time() - started_at),
        })

    async def pairing(_req: Request) -> JSONResponse:
        return JSONResponse({"port": port, "links": pairing_links(port, token)})

    async def list_sessions(req: Request) -> JSONResponse:
        try:
            limit = min(200, max(1, int(req.query_params.get("limit", "40"))))
        except ValueError:
            limit = 40
        query = (req.query_params.get("query") or "").strip()[:200] or None
        cursor = (req.query_params.get("cursor") or "").strip() or None

        async def _load() -> dict[str, Any]:
            params: dict[str, Any] = {"scope": "stored", "picker": True, "limit": limit}
            if query:
                params["query"] = query
            if cursor:
                params["cursor"] = cursor
            stored_task = dispatch_rpc("session.list", params)
            live_task = (
                asyncio.sleep(0, result=None)
                if cursor
                else dispatch_rpc("session.list", {"limit": 200})
            )
            stored, live = await asyncio.gather(stored_task, live_task, return_exceptions=True)
            if isinstance(stored, Exception):
                raise stored
            sessions = list((stored or {}).get("sessions") or [])
            if isinstance(live, dict):
                seen = {s.get("id") for s in sessions}
                ql = query.lower() if query else None
                for s in live.get("sessions") or []:
                    if s.get("id") in seen:
                        continue
                    if ql and ql not in f"{s.get('title') or ''} {s.get('preview') or ''}".lower():
                        continue
                    sessions.append(s)

            def _at(s: dict[str, Any]) -> float:
                return float(max(
                    s.get("last_active_at") or 0,
                    s.get("last_active") or 0,
                    s.get("started_at") or 0,
                ))

            sessions.sort(key=_at, reverse=True)
            cleaned: list[dict[str, Any]] = []
            for s in sessions:
                row = dict(s)
                row["last_active_at"] = _at(row)
                row["title"] = _clean_note(row.get("title"))
                row["preview"] = _clean_note(row.get("preview"))
                row["last_reply"] = _clean_note(row.get("last_reply"))
                if row.get("message_count") == 0 and not row.get("running") and not row.get("title") and not row.get("preview"):
                    continue
                cleaned.append(row)
            return {"sessions": cleaned, "next_cursor": (stored or {}).get("next_cursor")}

        try:
            payload = (
                await cache.get(f"sessions:{limit}", 5.0, 45.0, _load)
                if not cursor and not query
                else await _load()
            )
            return JSONResponse(payload)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def delete_session(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            sid = str(body.get("sessionId") or "").strip()
            if not sid:
                return JSONResponse({"error": "missing sessionId"}, status_code=400)
            await dispatch_rpc("session.mutate", {"session_id": sid, "action": "delete"})
            cache.invalidate("sessions")
            hub.publish("sessions")
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def list_bots(_req: Request) -> JSONResponse:
        async def _load() -> dict[str, Any]:
            r = await dispatch_rpc("profiles.list", {})
            presence = collect_bot_presence(runner)
            bots = []
            for p in (r or {}).get("profiles") or []:
                meta = (p.get("ui_meta") or {}).get("hermes-bots") or {}
                name = str(p.get("name") or "")
                canon = p.get("canonical_session") or {}
                bots.append({
                    "name": name,
                    "title": str(meta.get("title") or p.get("display_name") or name),
                    "description": p.get("description"),
                    "model": p.get("model") or None,
                    "isDefault": bool(p.get("is_default")),
                    "canonicalId": canon.get("id"),
                    "preview": canon.get("preview"),
                    "presence": presence.get(name, "idle"),
                })
            return {"bots": bots}

        try:
            return JSONResponse(await cache.get("bots", 15.0, 90.0, _load))
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def bots_presence(_req: Request) -> JSONResponse:
        return JSONResponse({"presence": collect_bot_presence(runner)})

    async def get_bot_config(req: Request) -> JSONResponse:
        profile = (req.query_params.get("profile") or "").strip()
        try:
            home = _profile_home(profile)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        cfg = _read_yaml(home / "config.yaml")
        root_cfg = _read_yaml(_hermes_root() / "config.yaml")
        model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
        soul_path = home / "SOUL.md"
        soul = soul_path.read_text(encoding="utf-8") if soul_path.is_file() else ""
        fbs = cfg.get("fallback_providers") if isinstance(cfg.get("fallback_providers"), list) else []
        return JSONResponse({
            "profile": profile,
            "provider": str(model.get("provider") or ""),
            "model": str(model.get("default") or ""),
            "baseUrl": str(model.get("base_url") or ""),
            "fallbackProviders": [
                {"provider": str(f.get("provider") or ""), "model": str(f.get("model") or "")}
                for f in fbs if isinstance(f, dict)
            ],
            "soul": soul,
            "seatable": _is_seatable(root_cfg, profile),
        })

    async def save_bot_config(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            profile = str(body.get("profile") or "").strip()
            home = _profile_home(profile)
            home.mkdir(parents=True, exist_ok=True)
            if isinstance(body.get("soul"), str):
                _atomic_write(home / "SOUL.md", body["soul"])
            cfg_path = home / "config.yaml"
            cfg = _read_yaml(cfg_path)
            model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
            if isinstance(body.get("provider"), str) and body["provider"].strip():
                prov = body["provider"].strip()
                model["provider"] = prov
                if prov in PROVIDER_DEFAULT_URL and not body.get("baseUrl"):
                    model["base_url"] = PROVIDER_DEFAULT_URL[prov]
                if prov in PROVIDER_ENV_KEY and profile != "default":
                    _copy_env_key(_hermes_root(), home, PROVIDER_ENV_KEY[prov])
            if isinstance(body.get("model"), str) and body["model"].strip():
                model["default"] = body["model"].strip()
            if isinstance(body.get("baseUrl"), str) and body["baseUrl"].strip():
                model["base_url"] = body["baseUrl"].strip()
            cfg["model"] = model
            if isinstance(body.get("fallbackProviders"), list):
                cfg["fallback_providers"] = [
                    {"provider": str(f.get("provider") or "").strip(), "model": str(f.get("model") or "").strip()}
                    for f in body["fallbackProviders"]
                    if isinstance(f, dict) and str(f.get("provider") or "").strip() and str(f.get("model") or "").strip()
                ]
            _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
            if isinstance(body.get("seatable"), bool) and profile != "default":
                _set_seatable(_hermes_root(), profile, body["seatable"])
            cache.invalidate("bots")
            cache.invalidate("rooms")
            hub.publish("bots")
            return JSONResponse({"ok": True, "profile": profile})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def create_bot(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            name = str(body.get("name") or "").strip().lower()
            if not name or name == "default" or not PROFILE_RE.match(name):
                return JSONResponse({"error": "Invalid bot profile name."}, status_code=400)
            home = _profile_home(name)
            if home.exists():
                return JSONResponse({"error": f"Bot '{name}' already exists."}, status_code=409)
            provider = str(body.get("provider") or "nvidia").strip() or "nvidia"
            model = str(body.get("model") or "nvidia/nemotron-3.5-lightning-30b-a3b").strip()
            base_url = str(body.get("baseUrl") or PROVIDER_DEFAULT_URL.get(provider, "")).strip()
            soul = str(body.get("soul") or f"You are {name}, a friend in the group chat.").strip()
            seatable = body.get("seatable") is not False
            fbs = body.get("fallbackProviders")
            if not isinstance(fbs, list):
                fbs = [{"provider": "openai-codex", "model": "gpt-6-luna"}]
            home.mkdir(parents=True, exist_ok=True)
            _atomic_write(home / "SOUL.md", soul + "\n")
            cfg = {
                "model": {"provider": provider, "default": model, **({"base_url": base_url} if base_url else {})},
                "fallback_providers": fbs,
            }
            _atomic_write(home / "config.yaml", yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
            if provider in PROVIDER_ENV_KEY:
                _copy_env_key(_hermes_root(), home, PROVIDER_ENV_KEY[provider])
            if seatable:
                _set_seatable(_hermes_root(), name, True)
            cache.invalidate("bots")
            cache.invalidate("rooms")
            hub.publish("bots")
            return JSONResponse({"ok": True, "profile": name, "provider": provider, "model": model, "seatable": seatable})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    async def mcp_servers(_req: Request) -> JSONResponse:
        cfg = _read_yaml(_hermes_root() / "config.yaml")
        raw = cfg.get("mcp_servers")
        servers = []
        if isinstance(raw, dict):
            for name, entry in raw.items():
                e = entry if isinstance(entry, dict) else {}
                transport = "http" if e.get("url") else "stdio"
                servers.append({
                    "name": str(name),
                    "enabled": e.get("enabled") is not False,
                    "transport": transport,
                    "command": str(e.get("command") or ""),
                    "url": str(e.get("url") or ""),
                })
        return JSONResponse({"servers": servers})

    async def mcp_toggle(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            name = str(body.get("name") or "").strip()
            enabled = bool(body.get("enabled"))
            cfg_path = _hermes_root() / "config.yaml"
            cfg = _read_yaml(cfg_path)
            raw = cfg.get("mcp_servers")
            if not isinstance(raw, dict) or name not in raw or not isinstance(raw[name], dict):
                return JSONResponse({"error": f"Unknown MCP server '{name}'."}, status_code=404)
            raw[name]["enabled"] = enabled
            _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
            return JSONResponse({"ok": True, "name": name, "enabled": enabled})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def mcp_test(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            name = str(body.get("name") or "").strip()
            t0 = time.perf_counter()
            r = await dispatch_rpc("mcp.test", {"name": name})
            return JSONResponse({"ok": True, "name": name, "latencyMs": int((time.perf_counter() - t0) * 1000), "result": r})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=200)

    async def system_machines(_req: Request) -> JSONResponse:
        presence = collect_bot_presence(runner)
        return JSONResponse({
            "machines": [{
                "id": "local",
                "name": socket.gethostname(),
                "platform": f"{platform.system()} {platform.release()}",
                "status": "online",
                "native": True,
                "port": port,
                "profiles": len(presence),
                "workingProfiles": sum(1 for v in presence.values() if v == "working"),
                "uptimeSeconds": int(time.time() - started_at),
            }]
        })

    async def generic_rpc(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            method = str(body.get("method") or "")
            if not re.match(r"^[a-z][a-z0-9_.]*$", method):
                return JSONResponse({"error": "invalid method"}, status_code=400)
            params = body.get("params") if isinstance(body.get("params"), dict) else {}
            result = await dispatch_rpc(method, params)
            return JSONResponse({"result": result})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def threads_list(_req: Request) -> JSONResponse:
        presence = collect_bot_presence(runner)
        # Every profile authority in-process is already connected with zero cold WS attaches.
        rows = [
            {"threadId": f"profile:{name}", "sessionId": f"profile:{name}", "profile": name, "profileConnected": True, "presence": st}
            for name, st in presence.items()
        ]
        return JSONResponse({"threads": rows})

    app_routes.extend([
        Route("/health", health, methods=["GET"]),
        Route("/api/pairing", pairing, methods=["GET"]),
        Route("/api/sessions", list_sessions, methods=["GET"]),
        Route("/api/sessions/delete", delete_session, methods=["POST"]),
        Route("/api/threads", threads_list, methods=["GET"]),
        Route("/api/bots", list_bots, methods=["GET"]),
        Route("/api/bots/presence", bots_presence, methods=["GET"]),
        Route("/api/bots/config", get_bot_config, methods=["GET"]),
        Route("/api/bots/config", save_bot_config, methods=["POST"]),
        Route("/api/bots/create", create_bot, methods=["POST"]),
        Route("/api/mcp/servers", mcp_servers, methods=["GET"]),
        Route("/api/mcp/toggle", mcp_toggle, methods=["POST"]),
        Route("/api/mcp/test", mcp_test, methods=["POST"]),
        Route("/api/system/machines", system_machines, methods=["GET"]),
        Route("/api/rpc", generic_rpc, methods=["POST"]),
    ])
