"""Unit tests for live default -> named-profile inheritance."""

from __future__ import annotations

import time
from pathlib import Path

import yaml

from agent.secret_scope import build_profile_secret_scope
from hermes_cli.config import load_config, load_env, save_config
from hermes_cli.profile_inherit import is_inheritable_env_key
from hermes_constants import set_hermes_home_override


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _write_env(path: Path, pairs: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{k}={v}" for k, v in pairs.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_profile_inherits_models_tools_plugins_and_keeps_identity(tmp_path: Path) -> None:
    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "lumiere2"

    _write_yaml(
        root / "config.yaml",
        {
            "model": {"default": "gpt-6.2-sol", "provider": "openai-codex"},
            "custom_providers": [
                {"name": "token-plan", "base_url": "https://tp.example/v1", "models": ["deepseek-v4.1"]},
                {"name": "subq", "base_url": "https://subq.example/v1", "models": ["subq-1"]},
            ],
            "image_gen": {"provider": "openai-codex"},
            "plugins": {"enabled": ["image_gen/openai-codex", "hermes-app-widgets"]},
            "platform_toolsets": {"cli": ["file", "image_gen", "web"]},
            "prompt_caching": {"cache_ttl": "1h"},
            "skills": {"index_desc_limit": 30},
            "tools": {"tool_search": {"listing_max_tokens": 900}},
            "mcp_servers": {"docs": {"url": "https://mcp.example"}},
        },
    )
    _write_yaml(
        bot / "config.yaml",
        {
            "model": {"default": "deepseek-v4.1", "provider": "token-plan"},
            "custom_providers": [
                {"name": "token-plan", "base_url": "https://override.example/v1", "models": ["custom-override"]},
                {"name": "bot-only", "base_url": "https://bot.example/v1"},
            ],
            "plugins": {"enabled": ["bot-plugin"], "disabled": ["hermes-app-widgets"]},
            "platform_toolsets": {"cli": ["memory"]},
        },
    )

    with set_hermes_home_override(bot):
        cfg = load_config()

    # Identity stays strictly per-bot
    assert cfg["model"]["default"] == "deepseek-v4.1"
    assert cfg["model"]["provider"] == "token-plan"

    # Custom providers: union by name, profile wins on collision
    cps = {c["name"]: c for c in cfg["custom_providers"]}
    assert set(cps.keys()) == {"token-plan", "subq", "bot-only"}
    assert cps["token-plan"]["base_url"] == "https://override.example/v1"

    # Capabilities and optimizations follow the default profile.
    assert cfg["image_gen"]["provider"] == "openai-codex"
    assert cfg["prompt_caching"]["cache_ttl"] == "1h"
    assert cfg["skills"]["index_desc_limit"] == 30
    assert cfg["tools"]["tool_search"]["listing_max_tokens"] == 900
    assert cfg["mcp_servers"]["docs"]["url"] == "https://mcp.example"

    # Plugins: union enabled minus profile's disabled
    assert "image_gen/openai-codex" in cfg["plugins"]["enabled"]
    assert "bot-plugin" in cfg["plugins"]["enabled"]
    assert "hermes-app-widgets" not in cfg["plugins"]["enabled"]

    # Toolsets: unioned when not pinned
    assert set(cfg["platform_toolsets"]["cli"]) >= {"memory", "file", "image_gen", "web"}


def test_mcp_inheritance_can_be_disabled_by_a_bot(tmp_path: Path) -> None:
    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "limited"
    _write_yaml(root / "config.yaml", {"mcp_servers": {"docs": {"url": "https://mcp.example"}}})
    _write_yaml(bot / "config.yaml", {"inherit_mcp_servers": False})
    with set_hermes_home_override(bot):
        cfg = load_config()
    assert "mcp_servers" not in cfg


def test_profile_opt_out_and_pinned_toolsets(tmp_path: Path) -> None:
    root = tmp_path / "hermes_root"
    bot_optout = root / "profiles" / "isolated"
    bot_pinned = root / "profiles" / "pinned"

    _write_yaml(
        root / "config.yaml",
        {
            "image_gen": {"provider": "openai-codex"},
            "custom_providers": [{"name": "shared", "base_url": "https://shared.example/v1"}],
            "platform_toolsets": {"cli": ["file", "image_gen", "terminal"]},
        },
    )
    _write_yaml(bot_optout / "config.yaml", {"inherit_default": False, "model": {"default": "x"}})
    _write_yaml(
        bot_pinned / "config.yaml",
        {"toolsets_pinned": True, "platform_toolsets": {"cli": ["memory"]}, "model": {"default": "y"}},
    )

    with set_hermes_home_override(bot_optout):
        cfg_iso = load_config()
    assert not cfg_iso.get("image_gen")
    assert not cfg_iso.get("custom_providers")

    with set_hermes_home_override(bot_pinned):
        cfg_pin = load_config()
    assert cfg_pin["platform_toolsets"]["cli"] == ["memory"]
    assert cfg_pin["image_gen"]["provider"] == "openai-codex"


def test_cache_invalidates_when_default_config_changes(tmp_path: Path) -> None:
    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "devon"

    _write_yaml(root / "config.yaml", {"custom_providers": [{"name": "alpha", "base_url": "https://a.example/v1"}]})
    _write_yaml(bot / "config.yaml", {"model": {"default": "nemotron"}})

    with set_hermes_home_override(bot):
        first = load_config()
        assert [c["name"] for c in first["custom_providers"]] == ["alpha"]

        time.sleep(0.02)
        _write_yaml(
            root / "config.yaml",
            {
                "custom_providers": [
                    {"name": "alpha", "base_url": "https://a.example/v1"},
                    {"name": "beta", "base_url": "https://b.example/v1"},
                ],
                "image_gen": {"provider": "openai-codex"},
            },
        )
        second = load_config()
        assert [c["name"] for c in second["custom_providers"]] == ["alpha", "beta"]
        assert second["image_gen"]["provider"] == "openai-codex"


def test_save_config_does_not_bake_inherited_default_keys(tmp_path: Path) -> None:
    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "devon"

    _write_yaml(
        root / "config.yaml",
        {
            "custom_providers": [{"name": "shared", "base_url": "https://shared.example/v1"}],
            "image_gen": {"provider": "openai-codex"},
            "plugins": {"enabled": ["image_gen/openai-codex"]},
            "mcp_servers": {"docs": {"url": "https://mcp.example"}},
        },
    )
    _write_yaml(bot / "config.yaml", {"model": {"default": "old-model", "provider": "nvidia"}})

    with set_hermes_home_override(bot):
        cfg = load_config()
        assert cfg["image_gen"]["provider"] == "openai-codex"
        cfg["model"]["default"] = "new-model"
        save_config(cfg)

    raw_after = yaml.safe_load((bot / "config.yaml").read_text(encoding="utf-8"))
    assert raw_after["model"]["default"] == "new-model"
    assert "image_gen" not in raw_after
    assert "custom_providers" not in raw_after
    assert "mcp_servers" not in raw_after
    assert "plugins" not in raw_after


def test_env_and_secret_scope_inherit_api_keys_but_not_platform_tokens(tmp_path: Path) -> None:
    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "maya"

    _write_yaml(root / "config.yaml", {"model": {"default": "main"}})
    _write_yaml(bot / "config.yaml", {"model": {"default": "bot"}})
    _write_env(
        root / ".env",
        {
            "NVIDIA_API_KEY": "nv-shared-key",
            "HERMES_CUSTOM_TOKEN_PLAN_API_KEY": "tp-shared-key",
            "TELEGRAM_BOT_TOKEN": "tg-default-secret",
            "TELEGRAM_ALLOWED_USERS": "12345",
            "SIGNAL_ACCOUNT": "+15551234567",
            "API_SERVER_KEY": "srv-default-key",
            "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "dash-password",
        },
    )
    _write_env(
        bot / ".env",
        {
            "NVIDIA_API_KEY": "nv-bot-override",
            "DISCORD_BOT_TOKEN": "bot-own-discord",
        },
    )

    assert is_inheritable_env_key("NVIDIA_API_KEY") is True
    assert is_inheritable_env_key("HERMES_CUSTOM_TOKEN_PLAN_API_KEY") is True
    assert is_inheritable_env_key("TELEGRAM_BOT_TOKEN") is False
    assert is_inheritable_env_key("API_SERVER_KEY") is False
    assert is_inheritable_env_key("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD") is False

    with set_hermes_home_override(bot):
        env = load_env()
        scope = build_profile_secret_scope(bot)

    for mapping in (env, scope):
        # Inherited shared API key + profile override wins
        assert mapping["HERMES_CUSTOM_TOKEN_PLAN_API_KEY"] == "tp-shared-key"
        assert mapping["NVIDIA_API_KEY"] == "nv-bot-override"
        assert mapping["DISCORD_BOT_TOKEN"] == "bot-own-discord"
        # Platform / server / dashboard tokens NEVER bleed from default
        assert "TELEGRAM_BOT_TOKEN" not in mapping
        assert "TELEGRAM_ALLOWED_USERS" not in mapping
        assert "SIGNAL_ACCOUNT" not in mapping
        assert "API_SERVER_KEY" not in mapping
        assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" not in mapping


def test_gateway_effective_config_inherits_shared_capabilities(tmp_path: Path) -> None:
    from hermes_cli.config_effective import load_user_config_effective

    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "bot"
    bot.mkdir(parents=True)
    _write_yaml(
        root / "config.yaml",
        {
            "custom_providers": [{"name": "shared", "base_url": "https://shared.example/v1"}],
            "providers": {"nvidia": {"base_url": "https://nvidia.example/v1"}},
            "model_overrides": {"shared": {"model-a": {"context_length": 128_000}}},
            "model_catalog": {"excluded_providers": ["hidden"]},
            "skills": {"disabled": [], "external_dirs": ["shared-skills"]},
            "plugins": {"enabled": ["shared-plugin"], "disabled": []},
            "platform_toolsets": {"cli": ["file", "web"]},
        },
    )
    _write_yaml(bot / "config.yaml", {"model": {"default": "bot-model", "provider": "nvidia"}})

    effective = load_user_config_effective(bot / "config.yaml")

    custom = {entry["name"] for entry in effective["custom_providers"]}
    assert custom == {"shared"}
    assert effective["providers"]["nvidia"]["base_url"] == "https://nvidia.example/v1"
    assert effective["model_overrides"]["shared"]["model-a"]["context_length"] == 128_000
    assert effective["model_catalog"]["excluded_providers"] == ["hidden"]
    assert effective["skills"]["external_dirs"] == ["shared-skills"]
    assert "shared-plugin" in effective["plugins"]["enabled"]
    assert {"file", "web"}.issubset(set(effective["platform_toolsets"]["cli"]))
    assert effective["model"] == {"default": "bot-model", "provider": "nvidia"}

    _write_yaml(
        root / "config.yaml",
        {
            "custom_providers": [
                {"name": "shared", "base_url": "https://shared.example/v1"},
                {"name": "added", "base_url": "https://added.example/v1"},
            ]
        },
    )
    refreshed = load_user_config_effective(bot / "config.yaml")
    assert {entry["name"] for entry in refreshed["custom_providers"]} == {"shared", "added"}


def test_gateway_effective_config_tracks_env_references_from_default(tmp_path: Path, monkeypatch) -> None:
    from hermes_cli.config_effective import load_user_config_effective

    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "bot"
    bot.mkdir(parents=True)
    _write_yaml(
        root / "config.yaml",
        {"custom_providers": [{"name": "shared", "base_url": "${MODEL_PLAN_BASE_URL}"}]},
    )
    _write_yaml(bot / "config.yaml", {})
    monkeypatch.setenv("MODEL_PLAN_BASE_URL", "https://one.example/v1")

    first = load_user_config_effective(bot / "config.yaml")
    assert first["custom_providers"][0]["base_url"] == "https://one.example/v1"

    monkeypatch.setenv("MODEL_PLAN_BASE_URL", "https://two.example/v1")
    second = load_user_config_effective(bot / "config.yaml")
    assert second["custom_providers"][0]["base_url"] == "https://two.example/v1"


def test_skill_discovery_uses_and_tracks_inherited_skills_config(tmp_path: Path, monkeypatch) -> None:
    from agent import skill_utils
    from tools.skills_tool import find_all_skills

    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "bot"
    bot.mkdir(parents=True)
    _write_yaml(root / "config.yaml", {"skills": {"disabled": ["shared-skill"]}})
    _write_yaml(bot / "config.yaml", {"model": {"default": "bot-model"}})

    skill_dir = bot / "skills" / "shared-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: shared-skill\ndescription: Shared test skill\n---\n\nTest.\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(root))
    skill_utils._external_dirs_cache_clear()

    with set_hermes_home_override(bot):
        disabled = find_all_skills()
        _write_yaml(root / "config.yaml", {"skills": {"disabled": []}})
        enabled = find_all_skills()

    disabled_names = {skill["name"] for skill in disabled}
    enabled_names = {skill["name"] for skill in enabled}
    assert "shared-skill" not in disabled_names
    assert "shared-skill" in enabled_names


def test_skill_discovery_includes_default_profile_skills(tmp_path: Path, monkeypatch) -> None:
    from agent import skill_utils
    from tools.skills_tool import find_all_skills

    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "bot"
    bot.mkdir(parents=True)
    _write_yaml(root / "config.yaml", {})
    _write_yaml(bot / "config.yaml", {"model": {"default": "bot-model"}})

    skill_dir = root / "skills" / "main-only-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: main-only-skill\ndescription: Main profile test skill\n---\n\nTest.\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(root))
    skill_utils._external_dirs_cache_clear()

    with set_hermes_home_override(bot):
        inherited = {skill["name"] for skill in find_all_skills()}

    assert "main-only-skill" in inherited


def test_skill_discovery_main_profile_skills_respect_profile_opt_out(tmp_path: Path, monkeypatch) -> None:
    from agent import skill_utils
    from tools.skills_tool import find_all_skills

    root = tmp_path / "hermes_root"
    bot = root / "profiles" / "bot"
    bot.mkdir(parents=True)
    _write_yaml(root / "config.yaml", {})
    _write_yaml(bot / "config.yaml", {"inherit_default": False})

    skill_dir = root / "skills" / "main-only-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: main-only-skill\ndescription: Main profile test skill\n---\n\nTest.\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(root))
    skill_utils._external_dirs_cache_clear()

    with set_hermes_home_override(bot):
        inherited = {skill["name"] for skill in find_all_skills()}

    assert "main-only-skill" not in inherited
