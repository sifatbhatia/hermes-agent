"""Live runtime inheritance from the default profile into named bot profiles.

When a named profile under ``<hermes_root>/profiles/<name>/`` loads ``config.yaml``
or ``.env``, shared capability sections (custom providers, providers, model_overrides,
model_catalog, image_gen, tools.tool_search, skills, prompt_caching, mcp_servers,
plugins.enabled, and unpinned platform_toolsets) are automatically inherited from
``<hermes_root>/config.yaml`` and ``<hermes_root>/.env`` — while per-bot identity
(``model``, ``fallback_providers``, ``platforms``, ``cron``, ``hosted_rooms``,
``delegation``, ``ui_meta``, ``SOUL.md``, ``MEMORY.md``, ``state.db``) and platform
bot credentials (Telegram/Discord/Slack/Signal tokens, allowlists, server keys)
remain strictly profile-owned.

Opt out on any profile with ``inherit_default: false`` in its ``config.yaml``.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

# Scalar/dict sections inherited whole when unset or merged key-by-key (profile wins on conflict).
# Note: ``mcp_servers`` is intentionally opt-in (``inherit_mcp_servers: true``) so a multiplexed
# gateway with 15+ bot profiles does not eagerly spawn 16x copies of heavy stdio MCP servers on boot.
_DICT_MERGE_KEYS = (
    "providers",
    "model_overrides",
    "model_catalog",
    "image_gen",
    "tools",
    "skills",
    "prompt_caching",
)

# Env key prefixes and suffixes that belong strictly to a single profile's identity /
# messaging platform / HTTP server and must NEVER bleed from default/.env into bot profiles.
_NON_INHERITABLE_ENV_PREFIXES = (
    "TELEGRAM_",
    "DISCORD_",
    "SLACK_",
    "WHATSAPP_",
    "SIGNAL_",
    "TEAMS_",
    "MATRIX_",
    "PHOTON_",
    "SPECTRUM_",
    "BLUEBUBBLES_",
    "IMESSAGE_",
    "TWILIO_",
    "QQBOT_",
    "WEIXIN_",
    "YUANBAO_",
    "GOOGLE_CHAT_",
    "HOMEASSISTANT_",
    "API_SERVER_",
    "GATEWAY_",
    "HERMES_DASHBOARD_",
    "HERMES_HOME",
    "HERMES_PROFILE",
    "HERMES_WEB_",
    "HERMES_GATEWAY_",
)

_NON_INHERITABLE_ENV_SUFFIXES = (
    "_ALLOWED_USERS",
    "_ALLOWED_CHATS",
    "_HOME_CHANNEL",
    "_BOT_TOKEN",
    "_APP_TOKEN",
    "_SIGNING_SECRET",
    "_ALLOW_ALL_USERS",
)


def is_inheritable_env_key(key: str) -> bool:
    """Return True if *key* from ``default/.env`` is safe to inherit into bot profiles."""
    if not key:
        return False
    upper = key.upper()
    if upper.startswith(_NON_INHERITABLE_ENV_PREFIXES):
        return False
    if upper.endswith(_NON_INHERITABLE_ENV_SUFFIXES):
        return False
    return True


def _default_root_dir() -> Path | None:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root()).resolve()
    except Exception:
        return None


def _is_named_profile_file(path: Path, filename: str) -> Path | None:
    """Return ``<root>/<filename>`` if *path* is ``<root>/profiles/<name>/<filename>``, else None."""
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if resolved.name != filename:
        return None
    # Expect: <root>/profiles/<name>/<filename>
    if resolved.parent.parent.name != "profiles":
        return None
    candidate_root = resolved.parent.parent.parent
    root_dir = _default_root_dir()
    if root_dir is not None and candidate_root != root_dir:
        # Allow synthetic tmp roots ONLY if they have an explicit sibling file
        # AND the caller constructed `<tmp>/profiles/<name>/<filename>`.
        if not (candidate_root / filename).is_file():
            return None
    target = candidate_root / filename
    return target if target.is_file() and target != resolved else None


def default_config_sig_for_profile(config_path: Path) -> tuple[int, int, int]:
    """Stat signature of the parent default ``config.yaml`` (or zeros if not a named profile)."""
    parent_cfg = _is_named_profile_file(config_path, "config.yaml")
    if parent_cfg is None:
        return (0, 0, 0)
    try:
        st = parent_cfg.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return (0, 0, 0)


def _deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _merge_custom_providers(base_list: Any, profile_list: Any) -> list[Any]:
    """Union custom_providers by ``name`` (profile entry wins on collision)."""
    base = [c for c in (base_list or []) if isinstance(c, dict)]
    prof = [c for c in (profile_list or []) if isinstance(c, dict)]
    by_name: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    anon: list[dict[str, Any]] = []
    for item in base:
        name = str(item.get("name") or "").strip()
        if name:
            if name not in by_name:
                order.append(name)
            by_name[name] = copy.deepcopy(item)
        else:
            anon.append(copy.deepcopy(item))
    for item in prof:
        name = str(item.get("name") or "").strip()
        if name:
            if name not in by_name:
                order.append(name)
            by_name[name] = copy.deepcopy(item)
        else:
            anon.append(copy.deepcopy(item))
    return [by_name[n] for n in order] + anon


def _merge_plugins(base_plugins: Any, prof_plugins: Any) -> dict[str, Any]:
    """Union default enabled plugins minus anything the profile explicitly disables."""
    base = base_plugins if isinstance(base_plugins, dict) else {}
    prof = prof_plugins if isinstance(prof_plugins, dict) else {}
    out = _deep_merge_dict(base, prof)
    prof_disabled = {str(x) for x in (prof.get("disabled") or []) if x}
    base_enabled = [str(x) for x in (base.get("enabled") or []) if x]
    prof_enabled = [str(x) for x in (prof.get("enabled") or []) if x]
    merged_enabled: list[str] = []
    seen: set[str] = set()
    for name in [*base_enabled, *prof_enabled]:
        if name in prof_disabled or name in seen:
            continue
        seen.add(name)
        merged_enabled.append(name)
    out["enabled"] = merged_enabled
    out["disabled"] = sorted(prof_disabled)
    return out


def _merge_platform_toolsets(
    base_pt: Any, prof_pt: Any, *, pinned: bool, disabled_toolsets: set[str]
) -> dict[str, Any]:
    """Union default platform_toolsets unless the profile pinned its toolsets."""
    base = base_pt if isinstance(base_pt, dict) else {}
    prof = prof_pt if isinstance(prof_pt, dict) else {}
    if pinned:
        return copy.deepcopy(prof)
    out: dict[str, Any] = {}
    for plat in dict.fromkeys([*base.keys(), *prof.keys()]):
        b_list = base.get(plat)
        p_list = prof.get(plat)
        if isinstance(b_list, list) and isinstance(p_list, list):
            merged = list(dict.fromkeys([*p_list, *b_list]))
            out[plat] = [t for t in merged if t not in disabled_toolsets]
        elif isinstance(p_list, list):
            out[plat] = [t for t in p_list if t not in disabled_toolsets]
        elif isinstance(b_list, list):
            out[plat] = [t for t in b_list if t not in disabled_toolsets]
        elif plat in prof:
            out[plat] = copy.deepcopy(prof[plat])
        else:
            out[plat] = copy.deepcopy(base[plat])
    return out


def _read_default_config(config_path: Path) -> dict[str, Any] | None:
    parent_path = _is_named_profile_file(config_path, "config.yaml")
    if parent_path is None:
        return None
    try:
        from hermes_cli.config_backend import read_config_doc
        default_cfg = read_config_doc(parent_path) or {}
    except Exception:
        return None
    return default_cfg if isinstance(default_cfg, dict) and default_cfg else None


def merge_default_into_profile(config_path: Path, profile_cfg: dict[str, Any]) -> dict[str, Any]:
    """Overlay shared sections from default ``config.yaml`` under *profile_cfg*."""
    if not isinstance(profile_cfg, dict):
        return profile_cfg
    if profile_cfg.get("inherit_default") is False:
        return profile_cfg
    default_cfg = _read_default_config(config_path)
    if default_cfg is None:
        return profile_cfg

    merged = copy.deepcopy(profile_cfg)

    # 1. Custom providers (union by name, profile wins)
    if default_cfg.get("custom_providers") or merged.get("custom_providers"):
        merged["custom_providers"] = _merge_custom_providers(
            default_cfg.get("custom_providers"), merged.get("custom_providers")
        )

    # 2. Shared dict sections (providers, image_gen, tools, skills, prompt_caching, etc.)
    dict_keys = _DICT_MERGE_KEYS + (("mcp_servers",) if merged.get("inherit_mcp_servers") is True else ())
    for key in dict_keys:
        d_val = default_cfg.get(key)
        p_val = merged.get(key)
        if isinstance(d_val, dict) and isinstance(p_val, dict):
            merged[key] = _deep_merge_dict(d_val, p_val)
        elif isinstance(d_val, dict) and p_val is None:
            merged[key] = copy.deepcopy(d_val)

    # 3. Plugins (union enabled, subtract profile's disabled)
    if isinstance(default_cfg.get("plugins"), dict) or isinstance(merged.get("plugins"), dict):
        merged["plugins"] = _merge_plugins(default_cfg.get("plugins"), merged.get("plugins"))

    # 4. Platform toolsets (union unless toolsets_pinned is true on the profile)
    if isinstance(default_cfg.get("platform_toolsets"), dict):
        pinned = bool(merged.get("toolsets_pinned"))
        disabled_ts = {str(x) for x in (merged.get("disabled_toolsets") or []) if x}
        merged["platform_toolsets"] = _merge_platform_toolsets(
            default_cfg.get("platform_toolsets"),
            merged.get("platform_toolsets"),
            pinned=pinned,
            disabled_toolsets=disabled_ts,
        )

    return merged


def _strip_dict_matching_default(
    current: dict[str, Any], default_sec: dict[str, Any], raw_sec: dict[str, Any]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in current.items():
        if k in raw_sec:
            if isinstance(v, dict) and isinstance(default_sec.get(k), dict) and isinstance(raw_sec.get(k), dict):
                sub = _strip_dict_matching_default(v, default_sec[k], raw_sec[k])
                if sub:
                    out[k] = sub
            else:
                out[k] = v
            continue
        if k in default_sec and default_sec[k] == v:
            continue
        if isinstance(v, dict) and isinstance(default_sec.get(k), dict):
            sub = _strip_dict_matching_default(v, default_sec[k], {})
            if sub:
                out[k] = sub
        else:
            out[k] = v
    return out


def strip_inherited_for_save(
    config_path: Path, normalized: dict[str, Any], raw_profile: dict[str, Any] | None
) -> dict[str, Any]:
    """Prevent ``save_config()`` on a bot profile from baking inherited ``default`` keys to disk.

    Any key/entry that matches ``default/config.yaml`` verbatim and was NOT already explicitly
    present in the profile's raw on-disk file is stripped before writing. Explicit profile
    overrides (values that differ from ``default`` or already lived in raw profile config) are
    always preserved.
    """
    if not isinstance(normalized, dict):
        return normalized
    if normalized.get("inherit_default") is False:
        return normalized
    default_cfg = _read_default_config(config_path)
    if default_cfg is None:
        return normalized

    raw = raw_profile if isinstance(raw_profile, dict) else {}
    out = copy.deepcopy(normalized)

    # 1. Custom providers: drop entries copied verbatim from default that weren't in raw
    if isinstance(out.get("custom_providers"), list) and isinstance(default_cfg.get("custom_providers"), list):
        raw_names = {
            str(c.get("name") or "").strip()
            for c in (raw.get("custom_providers") or [])
            if isinstance(c, dict) and c.get("name")
        }
        default_by_name = {
            str(c.get("name") or "").strip(): c
            for c in default_cfg["custom_providers"]
            if isinstance(c, dict) and c.get("name")
        }
        kept = []
        for item in out["custom_providers"]:
            if not isinstance(item, dict):
                kept.append(item)
                continue
            name = str(item.get("name") or "").strip()
            if name and name not in raw_names and default_by_name.get(name) == item:
                continue
            kept.append(item)
        if kept or "custom_providers" in raw:
            out["custom_providers"] = kept
        else:
            out.pop("custom_providers", None)

    # 2. Dict merge sections
    dict_keys = _DICT_MERGE_KEYS + (("mcp_servers",) if out.get("inherit_mcp_servers") is True else ())
    for key in dict_keys:
        d_val = default_cfg.get(key)
        c_val = out.get(key)
        if isinstance(d_val, dict) and isinstance(c_val, dict):
            r_val = raw.get(key) if isinstance(raw.get(key), dict) else {}
            stripped = _strip_dict_matching_default(c_val, d_val, r_val)
            if stripped:
                out[key] = stripped
            elif key not in raw:
                out.pop(key, None)

    # 3. Plugins: strip enabled entries that came only from default
    if isinstance(out.get("plugins"), dict) and isinstance(default_cfg.get("plugins"), dict):
        raw_plugins = raw.get("plugins") if isinstance(raw.get("plugins"), dict) else {}
        def_plugins = default_cfg["plugins"]
        p_out = copy.deepcopy(out["plugins"])
        if isinstance(p_out.get("enabled"), list):
            def_enabled = {str(x) for x in (def_plugins.get("enabled") or []) if x}
            raw_enabled = {str(x) for x in (raw_plugins.get("enabled") or []) if x}
            kept_enabled = [x for x in p_out["enabled"] if x in raw_enabled or x not in def_enabled]
            if kept_enabled or "enabled" in raw_plugins:
                p_out["enabled"] = kept_enabled
            else:
                p_out.pop("enabled", None)
        if p_out.get("disabled") == [] and "disabled" not in raw_plugins:
            p_out.pop("disabled", None)
        # Strip any other sub-keys matching default verbatim
        p_out = _strip_dict_matching_default(p_out, def_plugins, raw_plugins)
        if p_out:
            out["plugins"] = p_out
        elif "plugins" not in raw:
            out.pop("plugins", None)

    # 4. Platform toolsets: if not pinned and not in raw, strip entries matching merged default
    if (
        not out.get("toolsets_pinned")
        and isinstance(out.get("platform_toolsets"), dict)
        and isinstance(default_cfg.get("platform_toolsets"), dict)
    ):
        raw_pt = raw.get("platform_toolsets") if isinstance(raw.get("platform_toolsets"), dict) else {}
        def_pt = default_cfg["platform_toolsets"]
        kept_pt: dict[str, Any] = {}
        for plat, val in out["platform_toolsets"].items():
            if plat in raw_pt:
                kept_pt[plat] = val
            elif def_pt.get(plat) != val:
                kept_pt[plat] = val
        if kept_pt:
            out["platform_toolsets"] = kept_pt
        elif "platform_toolsets" not in raw:
            out.pop("platform_toolsets", None)

    return out


def merge_default_env(env_path: Path, profile_env: dict[str, str]) -> dict[str, str]:
    """Load inheritable keys from parent default ``.env`` beneath *profile_env* (profile wins)."""
    parent_env_path = _is_named_profile_file(env_path, ".env")
    if parent_env_path is None:
        return profile_env
    # Respect opt-out in sibling config.yaml if set.
    try:
        sibling_cfg = env_path.parent / "config.yaml"
        if sibling_cfg.is_file():
            from hermes_cli.config_backend import read_config_doc
            raw = read_config_doc(sibling_cfg) or {}
            if isinstance(raw, dict) and raw.get("inherit_default") is False:
                return profile_env
    except Exception:
        pass
    try:
        from agent.secret_scope import load_env_file
        base = load_env_file(parent_env_path)
    except Exception:
        return profile_env
    if not base:
        return profile_env
    combined = {k: v for k, v in base.items() if is_inheritable_env_key(k)}
    combined.update(profile_env)
    return combined
