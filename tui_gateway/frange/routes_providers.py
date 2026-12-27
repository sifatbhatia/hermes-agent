"""Native Interfrange `/api/providers*` routes: provider inventory, default model,
save/disconnect keys, custom providers/models CRUD, and fallback chain.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import hermes_yaml as yaml
from starlette.requests import Request
from starlette.responses import JSONResponse

from .cache import SwrCache
from .state import dispatch_rpc

_PROFILE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_CUSTOM_KEEP = (
    "name", "base_url", "api_key_env", "key_env", "models", "api_mode",
    "headers", "timeout", "default_model", "display_name", "enabled",
)


def _profile_home(profile: str | None) -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        root = Path(get_default_hermes_root())
    except Exception:
        root = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    if not profile or profile == "default":
        return root
    if not _PROFILE_RE.match(profile):
        raise ValueError("Invalid profile name")
    return root / "profiles" / profile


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


def _write_env_key(home: Path, key_env: str, api_key: str) -> None:
    env_path = home / ".env"
    escaped = f'"{api_key.replace(chr(92), chr(92)*2).replace(chr(34), chr(92)+chr(34))}"' if re.search(r'[\s#"\'\\]', api_key) else api_key
    entry = f"{key_env}={escaped}"
    lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines() if env_path.is_file() else []
    replaced = False
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s and s.split("=", 1)[0].strip() == key_env:
            out.append(entry)
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(entry)
    _atomic_write(env_path, "\n".join(out) + "\n")
    os.environ[key_env] = api_key


def _derive_custom_key_env(base_url: str) -> str:
    u = urlparse(base_url)
    slug = re.sub(r"[^A-Z0-9]+", "_", f"{u.hostname or ''}{u.path or ''}".upper()).strip("_")[:64] or "ENDPOINT"
    digest = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:8].upper()
    return f"HERMES_CUSTOM_{slug}_{digest}_API_KEY"


def _derive_custom_name(base_url: str, providers: list[dict[str, Any]]) -> str:
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        base = f"local-{parsed.port}" if parsed.port else "local"
    else:
        skip = {"www", "api", "proxy", "llm", "openai", "gateway", "v1", "ai"}
        labels = [label for label in host.split(".") if label]
        picked = next((label for label in labels if label not in skip), labels[0] if labels else "custom")
        base = re.sub(r"[^a-z0-9_-]+", "-", picked).strip("-") or "custom"
    taken = {str(p.get("name") or "").lower() for p in providers}
    candidate = base
    suffix = 2
    while candidate.lower() in taken:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate[:120]


def _discover_custom_models(base_url: str, api_key: str) -> dict[str, dict[str, Any]]:
    import httpx
    try:
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        response = httpx.get(f"{base_url.rstrip('/')}/models", headers=headers, timeout=6.0, follow_redirects=False)
        response.raise_for_status()
        payload = response.json()
        rows = payload if isinstance(payload, list) else payload.get("data", payload.get("models", [])) if isinstance(payload, dict) else []
        if not isinstance(rows, list):
            return {}
        result: dict[str, dict[str, Any]] = {}
        for row in rows[:500]:
            model = row if isinstance(row, str) else row.get("id") or row.get("name") if isinstance(row, dict) else None
            if isinstance(model, str) and model.strip():
                result[model.strip()] = {}
        return result
    except Exception:
        return {}


def _provider_row(raw: Any) -> dict[str, Any]:
    p = raw if isinstance(raw, dict) else {}
    models_raw = p.get("models") if isinstance(p.get("models"), list) else []
    models: list[str] = []
    for m in models_raw:
        if isinstance(m, str) and m.strip():
            models.append(m.strip())
        elif isinstance(m, dict) and str(m.get("id") or m.get("name") or "").strip():
            models.append(str(m.get("id") or m.get("name")).strip())
    return {
        "slug": str(p.get("slug") or ""),
        "name": str(p.get("name") or p.get("slug") or ""),
        "authenticated": p.get("authenticated") is True,
        "models": models,
        # Per-model picker metadata (reasoning levels, the account's real context budget, whether
        # thinking can be turned off). The apps show the context and thinking controls from this, so
        # dropping it here made the bot picker guess.
        "capabilities": p.get("capabilities") if isinstance(p.get("capabilities"), dict) else None,
        "modelCount": int(p.get("model_count") or len(models)),
        "isDefault": p.get("is_current") is True,
        "isUserDefined": p.get("is_user_defined") is True or str(p.get("source") or "") == "user-config",
        "authType": str(p.get("auth_type") or "") or None,
        "keyEnv": str(p.get("key_env") or "") or None,
        "source": str(p.get("source") or "") or None,
        "warning": str(p.get("warning") or "") or None,
        "apiUrl": str(p.get("api_url") or "") or None,
    }


def _sanitize_custom(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    name = str(entry.get("name") or "").strip()
    base_url = str(entry.get("base_url") or "").strip()
    if not name or not base_url:
        return None
    out: dict[str, Any] = {"name": name, "base_url": base_url}
    for k in _CUSTOM_KEEP:
        if k in ("name", "base_url"):
            continue
        if k in entry and entry[k] is not None:
            out[k] = entry[k]
    return out


def register_provider_routes(app_routes: list, *, cache: SwrCache | None = None) -> None:
    from starlette.routing import Route

    def _invalidate() -> None:
        if cache is not None:
            cache.invalidate("providers")

    async def providers_get(req: Request) -> JSONResponse:
        try:
            refresh = req.query_params.get("refresh") == "1"
            inc = req.query_params.get("include_unconfigured") != "0"
            profile = req.query_params.get("profile") or None
            if profile and profile != "default" and not _PROFILE_RE.match(profile):
                return JSONResponse({"error": "Invalid profile name"}, status_code=400)

            async def _load() -> dict[str, Any]:
                params: dict[str, Any] = {"include_unconfigured": inc}
                if refresh:
                    params["refresh"] = True
                raw = await dispatch_rpc("model.options", params, profile=profile)
                provs = [_provider_row(p) for p in ((raw or {}).get("providers") or [])]
                return {
                    "providers": provs,
                    "model": (raw or {}).get("model"),
                    "provider": (raw or {}).get("provider"),
                }

            cache_key = f"providers:{profile or 'default'}:{int(inc)}"
            if refresh:
                _invalidate()
                payload = await _load()
            elif cache is not None:
                payload = await cache.get(cache_key, 30.0, 120.0, _load)
            else:
                payload = await _load()
            return JSONResponse(payload)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def providers_default(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            model = str(body.get("model") or "").strip()
            provider = str(body.get("provider") or "").strip()
            profile = str(body.get("profile") or "").strip() or None
            if not model:
                return JSONResponse({"error": "model is required"}, status_code=400)
            home = _profile_home(profile)
            cfg_path = home / "config.yaml"

            def _save_default() -> str | None:
                cfg = _read_yaml(cfg_path)
                m = cfg.get("model")
                if not isinstance(m, dict):
                    m = {}
                    cfg["model"] = m
                m["default"] = model
                if provider:
                    m["provider"] = provider
                _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
                return provider or m.get("provider")

            resolved_provider = await asyncio.to_thread(_save_default)
            _invalidate()
            return JSONResponse({"model": model, "provider": resolved_provider})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def providers_save_key(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            slug = str(body.get("slug") or "").strip()
            api_key = str(body.get("apiKey") or "").strip()
            if not slug or not api_key:
                return JSONResponse({"error": "slug and apiKey are required"}, status_code=400)
            params: dict[str, Any] = {"slug": slug, "api_key": api_key}
            if body.get("sessionId"):
                params["session_id"] = str(body["sessionId"])
            res = await dispatch_rpc("model.save_key", params)
            _invalidate()
            return JSONResponse({"provider": _provider_row((res or {}).get("provider"))})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def providers_disconnect(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            slug = str(body.get("slug") or "").strip()
            if not slug:
                return JSONResponse({"error": "slug is required"}, status_code=400)
            params: dict[str, Any] = {"slug": slug}
            if body.get("sessionId"):
                params["session_id"] = str(body["sessionId"])
            res = await dispatch_rpc("model.disconnect", params)
            _invalidate()
            return JSONResponse({
                "slug": str((res or {}).get("slug") or slug),
                "name": str((res or {}).get("name") or slug),
                "disconnected": (res or {}).get("disconnected") is True,
            })
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def providers_custom_get(req: Request) -> JSONResponse:
        profile = req.query_params.get("profile") or None
        try:
            cfg = await asyncio.to_thread(_read_yaml, _profile_home(profile) / "config.yaml")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        items = [_sanitize_custom(p) for p in (cfg.get("custom_providers") or [])]
        return JSONResponse({"providers": [i for i in items if i is not None]})

    async def providers_custom_post(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            profile = str(body.get("profile") or "").strip() or None
            home = _profile_home(profile)
            cfg_path = home / "config.yaml"

            def _save_custom() -> list[dict[str, Any]]:
                cfg = _read_yaml(cfg_path)
                existing = [_sanitize_custom(p) for p in (cfg.get("custom_providers") or [])]
                providers = [p for p in existing if p is not None]

                if body.get("remove"):
                    target = str(body.get("name") or "").strip().lower()
                    providers = [p for p in providers if p["name"].lower() != target]
                elif isinstance(body.get("providers"), list):
                    providers = [p for p in (_sanitize_custom(x) for x in body["providers"]) if p is not None]
                else:
                    base_url = str(body.get("base_url") or "").strip()
                    parsed = urlparse(base_url)
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                        raise ValueError("base_url must be an http(s) URL without credentials")
                    name = str(body.get("name") or body.get("originalName") or "").strip() or _derive_custom_name(base_url, providers)
                    api_key = str(body.get("api_key") or body.get("apiKey") or "").strip()
                    key_env = str(body.get("api_key_env") or body.get("key_env") or "").strip()
                    if api_key:
                        if not key_env:
                            key_env = _derive_custom_key_env(base_url)
                        _write_env_key(home, key_env, api_key)
                    entry: dict[str, Any] = {"name": name, "base_url": base_url}
                    if key_env:
                        entry["api_key_env"] = key_env
                    if isinstance(body.get("models"), list):
                        entry["models"] = body["models"]
                    elif body.get("discover_models") is not False:
                        models = _discover_custom_models(base_url, api_key)
                        if models:
                            entry["models"] = models
                    if body.get("api_mode"):
                        entry["api_mode"] = str(body["api_mode"])
                    orig = str(body.get("originalName") or name).strip().lower()
                    replaced = False
                    for i, p in enumerate(providers):
                        if p["name"].lower() == orig:
                            providers[i] = {**p, **entry}
                            replaced = True
                            break
                    if not replaced:
                        providers.append(entry)

                cfg["custom_providers"] = providers
                _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))
                return providers

            providers = await asyncio.to_thread(_save_custom)
            _invalidate()
            return JSONResponse({"providers": providers})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def providers_fallback_get(req: Request) -> JSONResponse:
        profile = req.query_params.get("profile") or None
        try:
            cfg = await asyncio.to_thread(_read_yaml, _profile_home(profile) / "config.yaml")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw = cfg.get("fallback_providers")
        return JSONResponse({"providers": raw if isinstance(raw, list) else []})

    async def providers_fallback_post(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            profile = str(body.get("profile") or "").strip() or None
            provs = body.get("providers") if isinstance(body.get("providers"), list) else []
            home = _profile_home(profile)
            cfg_path = home / "config.yaml"

            def _save_fallback() -> None:
                cfg = _read_yaml(cfg_path)
                cfg["fallback_providers"] = provs
                _atomic_write(cfg_path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000))

            await asyncio.to_thread(_save_fallback)
            _invalidate()
            return JSONResponse({"providers": provs})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    app_routes.extend([
        Route("/api/providers", providers_get, methods=["GET"]),
        Route("/api/providers/default", providers_default, methods=["POST"]),
        Route("/api/providers/save-key", providers_save_key, methods=["POST"]),
        Route("/api/providers/disconnect", providers_disconnect, methods=["POST"]),
        Route("/api/providers/custom", providers_custom_get, methods=["GET"]),
        Route("/api/providers/custom", providers_custom_post, methods=["POST"]),
        Route("/api/providers/fallback", providers_fallback_get, methods=["GET"]),
        Route("/api/providers/fallback", providers_fallback_post, methods=["POST"]),
    ])
