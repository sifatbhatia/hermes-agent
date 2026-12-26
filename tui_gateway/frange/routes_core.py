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

import hermes_yaml as yaml
from starlette.requests import Request
from starlette.responses import JSONResponse

from .auth import pairing_links
from .cache import SwrCache
from .presence import collect_bot_presence
from .push_sse import FrangePushHub
from .state import (
    bind_runner,
    dispatch_rpc,
    get_registry,
    mutate_session,
)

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


# The effort ladder `hermes_constants.VALID_REASONING_EFFORTS` plus `none`, which the gateway also
# accepts (it disables thinking). Anything else is refused rather than stored as a level no turn reads.
REASONING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
# Below this a pin is a typo, not a budget: every current model clears it comfortably.
MIN_CONTEXT_PIN = 4_096


def check_reasoning_setting(body: dict[str, Any]) -> str | None:
    """Validated `reasoningEffort` from a bot-config body: a level, or None to clear it."""
    if "reasoningEffort" not in body:
        return None
    raw = body.get("reasoningEffort")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str) or raw.strip().lower() not in REASONING_LEVELS:
        raise ValueError(f"reasoningEffort must be one of {', '.join(REASONING_LEVELS)}")
    return raw.strip().lower()


def check_context_setting(body: dict[str, Any]) -> int | None:
    """Validated `contextLength` from a bot-config body: a token count, or None to clear the pin."""
    if "contextLength" not in body:
        return None
    raw = body.get("contextLength")
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < MIN_CONTEXT_PIN:
        raise ValueError(f"contextLength must be a whole number of tokens, at least {MIN_CONTEXT_PIN}")
    return raw


def _write_reasoning_setting(cfg: dict[str, Any], level: str | None) -> None:
    """Store (or clear) `agent.reasoning_effort`, leaving every other agent key alone."""
    agent = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
    if level is None:
        agent.pop("reasoning_effort", None)
    else:
        agent["reasoning_effort"] = level
    if agent:
        cfg["agent"] = agent
    else:
        cfg.pop("agent", None)


def _write_context_setting(model: dict[str, Any], tokens: int | None) -> None:
    """Store (or clear) the `model.context_length` pin for the profile's configured default model."""
    if tokens is None:
        model.pop("context_length", None)
    else:
        model["context_length"] = tokens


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


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    # Never turn a malformed existing config into an empty settings update.
    data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Expected a settings mapping")
    return data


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


def register_core_routes(app_routes: list, *, runner: Any, cache: SwrCache, hub: FrangePushHub, port: int, token: str, delete_external) -> None:
    from starlette.routing import Route

    bind_runner(runner)
    started_at = time.time()
    restart_in_progress = False

    async def restart_gateway_route(_req: Request) -> JSONResponse:
        nonlocal restart_in_progress
        if restart_in_progress:
            return JSONResponse({"error": "hermes gateway restart already in progress"}, status_code=502)
        restart_in_progress = True
        try:
            from .restart import restart_gateway
            await restart_gateway()
        except Exception as exc:
            return JSONResponse({"error": str(exc) or exc.__class__.__name__}, status_code=502)
        finally:
            restart_in_progress = False
        return JSONResponse({"ok": True})

    async def health(_req: Request) -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "gateway": True,
            "hermes": "running",
            "native": True,
            "push": True,
            "service": "hermes-native-frange",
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
                else dispatch_rpc("session.list", {"limit": 200, "picker": True})
            )
            stored, live = await asyncio.gather(stored_task, live_task, return_exceptions=True)
            if isinstance(stored, Exception):
                raise stored
            sessions = list((stored or {}).get("sessions") or [])
            if isinstance(live, dict):
                by_id = {s["id"]: s for s in sessions if s.get("id")}
                ql = query.lower() if query else None
                for s in live.get("sessions") or []:
                    existing = by_id.get(s.get("id"))
                    if existing is not None:
                        if s.get("running") is not None:
                            existing["running"] = s["running"]
                        existing["last_active_at"] = max(
                            existing.get("last_active_at") or 0, s.get("last_active_at") or 0
                        )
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
            # Tell clients they can skip their legacy follow-up session.list RPC.
            return {"sessions": cleaned, "next_cursor": (stored or {}).get("next_cursor"),
                    "livePicker": isinstance(live, dict) and isinstance(live.get("sessions"), list)}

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
            rec = get_registry().get(sid) or get_registry().by_session(sid) or {}
            if rec.get("agent"):
                await delete_external(rec)
                cache.invalidate("sessions")
                hub.publish("sessions")
                return JSONResponse({"ok": True})
            await mutate_session(rec.get("sessionId") or sid, "delete", {}, profile=rec.get("profile"))
            get_registry().remove(sid)
            cache.invalidate("sessions")
            hub.publish("sessions")
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def list_bots(_req: Request) -> JSONResponse:
        def _enrich_bots(profiles: list[dict[str, Any]], presence: dict[str, str]) -> list[dict[str, Any]]:
            root_cfg = _read_yaml(_hermes_root() / "config.yaml")
            root_model = str((root_cfg.get("model") or {}).get("default") or "") if isinstance(root_cfg.get("model"), dict) else ""
            bots = []
            for p in profiles:
                meta = (p.get("ui_meta") or {}).get("hermes-bots") or {}
                name = str(p.get("name") or "")
                canon = p.get("canonical_session") or {}
                model_val = p.get("model") or None
                if not model_val and name:
                    try:
                        pcfg = _read_yaml(_profile_home(name) / "config.yaml")
                        pm = pcfg.get("model") if isinstance(pcfg.get("model"), dict) else {}
                        model_val = str(pm.get("default") or "").strip() or root_model or None
                    except Exception:
                        model_val = root_model or None
                bots.append({
                    "name": name,
                    "title": str(meta.get("title") or p.get("display_name") or name),
                    "description": p.get("description"),
                    "model": model_val,
                    "isDefault": bool(p.get("is_default")),
                    "canonicalId": canon.get("id"),
                    "preview": canon.get("preview"),
                    "presence": presence.get(name, "idle"),
                })
            return bots

        async def _load() -> dict[str, Any]:
            r = await dispatch_rpc("profiles.list", {})
            presence = collect_bot_presence(runner)
            profiles = list((r or {}).get("profiles") or [])
            bots = await asyncio.to_thread(_enrich_bots, profiles, presence)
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

        def _read_bot() -> dict[str, Any]:
            cfg = _read_yaml(home / "config.yaml")
            root_cfg = _read_yaml(_hermes_root() / "config.yaml")
            model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
            agent = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
            soul_path = home / "SOUL.md"
            soul = soul_path.read_text(encoding="utf-8") if soul_path.is_file() else ""
            fbs = cfg.get("fallback_providers") if isinstance(cfg.get("fallback_providers"), list) else []
            effort = agent.get("reasoning_effort")
            ctx = model.get("context_length")
            return {
                "profile": profile,
                "provider": str(model.get("provider") or ""),
                "model": str(model.get("default") or ""),
                "baseUrl": str(model.get("base_url") or ""),
                # The profile's own thinking level and context pin, so the app can show and edit what
                # every turn for this bot runs on rather than guessing from the model id.
                "reasoningEffort": effort.strip().lower() if isinstance(effort, str) and effort.strip() else "",
                "contextLength": ctx if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx > 0 else None,
                "fallbackProviders": [
                    {"provider": str(f.get("provider") or ""), "model": str(f.get("model") or "")}
                    for f in fbs if isinstance(f, dict)
                ],
                "soul": soul,
                "seatable": _is_seatable(root_cfg, profile),
            }

        return JSONResponse(await asyncio.to_thread(_read_bot))

    async def save_bot_config(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            profile = str(body.get("profile") or "").strip()
            home = _profile_home(profile)
            # Both settings are validated before anything is written, so a bad effort never leaves a
            # half-saved bot (SOUL updated, model refused, or the reverse).
            check_reasoning_setting(body)
            check_context_setting(body)

            def _write_bot() -> None:
                cfg_path = home / "config.yaml"
                cfg = _read_yaml(cfg_path)
                update_rooms = isinstance(body.get("seatable"), bool) and profile != "default"
                if update_rooms:
                    _read_yaml(_hermes_root() / "config.yaml")
                home.mkdir(parents=True, exist_ok=True)
                if isinstance(body.get("soul"), str):
                    _atomic_write(home / "SOUL.md", body["soul"])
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
                if "reasoningEffort" in body:
                    _write_reasoning_setting(cfg, check_reasoning_setting(body))
                if "contextLength" in body:
                    _write_context_setting(cfg.setdefault("model", model), check_context_setting(body))
                _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
                if update_rooms:
                    _set_seatable(_hermes_root(), profile, body["seatable"])

            await asyncio.to_thread(_write_bot)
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
            effort = check_reasoning_setting(body)
            context_tokens = check_context_setting(body)

            def _create_sync() -> None:
                if seatable:
                    _read_yaml(_hermes_root() / "config.yaml")
                home.mkdir(parents=True, exist_ok=True)
                _atomic_write(home / "SOUL.md", soul + "\n")
                cfg = {
                    "model": {
                        "provider": provider, "default": model,
                        **({"base_url": base_url} if base_url else {}),
                        **({"context_length": context_tokens} if context_tokens else {}),
                    },
                    "fallback_providers": fbs,
                }
                if effort:
                    _write_reasoning_setting(cfg, effort)
                _atomic_write(home / "config.yaml", yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
                if provider in PROVIDER_ENV_KEY:
                    _copy_env_key(_hermes_root(), home, PROVIDER_ENV_KEY[provider])
                if seatable:
                    _set_seatable(_hermes_root(), name, True)

            await asyncio.to_thread(_create_sync)
            cache.invalidate("bots")
            cache.invalidate("rooms")
            hub.publish("bots")
            return JSONResponse({"ok": True, "profile": name, "provider": provider, "model": model, "seatable": seatable})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    async def mcp_servers(req: Request) -> JSONResponse:
        prof = (req.query_params.get("profile") or "").strip()
        profile = None if (not prof or prof == "default") else prof
        try:
            home = _profile_home(profile or "default")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        rpc_params = {"profile": profile} if profile else {}
        status_res, list_res, cfg = await asyncio.gather(
            dispatch_rpc("mcp.servers.status", rpc_params, profile=profile),
            dispatch_rpc("mcp.servers.list", rpc_params, profile=profile),
            asyncio.to_thread(_read_yaml, home / "config.yaml"),
            return_exceptions=True,
        )
        merged: dict[str, dict[str, Any]] = {}
        if isinstance(list_res, dict) and isinstance(list_res.get("servers"), list):
            for s in list_res["servers"]:
                if isinstance(s, dict) and s.get("name"):
                    merged[str(s["name"])] = dict(s)
        if isinstance(status_res, dict) and isinstance(status_res.get("servers"), list):
            for s in status_res["servers"]:
                if isinstance(s, dict) and s.get("name"):
                    cur = merged.setdefault(str(s["name"]), {})
                    cur.update(s)
        raw = cfg.get("mcp_servers") if isinstance(cfg, dict) else None
        if isinstance(raw, dict):
            for name, entry in raw.items():
                e = entry if isinstance(entry, dict) else {}
                cur = merged.setdefault(str(name), {"name": str(name)})
                cur.setdefault("enabled", e.get("enabled") is not False)
                cur.setdefault("transport", "http" if e.get("url") else "stdio")
                cur.setdefault("command", str(e.get("command") or ""))
                cur.setdefault("url", str(e.get("url") or ""))
        return JSONResponse({"servers": list(merged.values())})

    async def mcp_toggle(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            name = str(body.get("name") or "").strip()
            enabled = bool(body.get("enabled"))
            prof = str(body.get("profile") or "").strip()
            home = _profile_home(prof or "default")
            cfg_path = home / "config.yaml"

            def _toggle_sync() -> bool:
                cfg = _read_yaml(cfg_path)
                raw = cfg.get("mcp_servers")
                if not isinstance(raw, dict) or name not in raw or not isinstance(raw[name], dict):
                    return False
                raw[name]["enabled"] = enabled
                _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
                return True

            if not await asyncio.to_thread(_toggle_sync):
                return JSONResponse({"error": f"Unknown MCP server '{name}'."}, status_code=404)
            return JSONResponse({"ok": True, "name": name, "enabled": enabled})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def mcp_test(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            name = str(body.get("name") or "").strip()
            prof = str(body.get("profile") or "").strip()
            profile = None if (not prof or prof == "default") else prof
            t0 = time.perf_counter()
            params: dict[str, Any] = {"name": name}
            if profile:
                params["profile"] = profile
            r = await dispatch_rpc("mcp.servers.test", params, profile=profile)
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
            params = dict(body.get("params")) if isinstance(body.get("params"), dict) else {}
            thread_id = str(body.get("threadId") or "").strip()
            profile: str | None = params.get("profile") if isinstance(params.get("profile"), str) and params["profile"].strip() else None
            if thread_id:
                rec = get_registry().get(thread_id) or get_registry().by_session(thread_id)
                if rec:
                    params.setdefault("session_id", rec["sessionId"])
                    if not profile and rec.get("profile"):
                        profile = str(rec["profile"])
                else:
                    params.setdefault("session_id", thread_id)
            if profile == "default":
                profile = None
            result = await dispatch_rpc(method, params, profile=profile)
            return JSONResponse({"result": result})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def threads_list(_req: Request) -> JSONResponse:
        rows = [{**r, "profileConnected": True} for r in get_registry().list()]
        return JSONResponse({"threads": rows})

    async def photon_edge_inbound(req: Request) -> JSONResponse:
        """Internal Phase 2 intake for `hermes-edge` durable Photon 2.0 queue."""
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        event = body.get("event") if isinstance(body, dict) else None
        if not isinstance(event, dict):
            return JSONResponse({"error": "missing event object"}, status_code=400)
        adapters = getattr(runner, "adapters", None) or {}
        adapter = None
        for plat, ad in adapters.items():
            name = getattr(plat, "value", str(plat)).lower()
            if name == "photon" and callable(getattr(ad, "_handle_event", None)):
                adapter = ad
                break
        if adapter is None:
            return JSONResponse({"error": "photon v2 adapter not ready"}, status_code=503)
        try:
            await adapter._handle_event(event)
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    app_routes.extend([
        Route("/health", health, methods=["GET"]),
        Route("/api/pairing", pairing, methods=["GET"]),
        Route("/api/restart", restart_gateway_route, methods=["POST"]),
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
        Route("/api/internal/photon/inbound", photon_edge_inbound, methods=["POST"]),
    ])
