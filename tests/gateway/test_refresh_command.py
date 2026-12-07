"""``/refresh`` reloads the current chat in place instead of starting a new session."""
import contextlib
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import SessionEntry, SessionSource, build_session_key


@contextlib.asynccontextmanager
async def _null_scope():
    yield


def _make_event(text: str = "/refresh") -> MessageEvent:
    source = SessionSource(
        platform=Platform.TELEGRAM,
        user_id="u1",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )
    return MessageEvent(text=text, source=source, message_id="m1")


def _make_runner(*, with_session: bool = True):
    from gateway.run import GatewayRunner

    runner = object.__new__(type("_RefreshRunner", (GatewayRunner,), {"persistence": None}))
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")}
    )
    runner.adapters = {Platform.TELEGRAM: MagicMock()}
    runner.adapters[Platform.TELEGRAM].send = AsyncMock()
    runner._is_user_authorized = lambda _source: True
    runner._run_in_executor_with_context = AsyncMock(side_effect=lambda fn, *a, **k: fn(*a, **k))
    runner._evict_cached_agent = MagicMock()
    runner._execute_mcp_reload = AsyncMock(return_value="MCP reloaded")
    runner._handle_reload_skills_command = AsyncMock(return_value="Skills reloaded")
    runner._read_user_config = lambda: {"approvals": {"mcp_reload_confirm": False}}
    runner._async_profile_scope_for_source = lambda _source: _null_scope()
    runner.persistence = MagicMock()
    runner.persistence.aio.sessions.request_prompt_refresh = AsyncMock(return_value=7)
    source = _make_event().source
    entry = SessionEntry(
        session_key=build_session_key(source),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner.session_store = MagicMock()
    runner.session_store.peek_session_id.return_value = "sess-1" if with_session else None
    runner.session_store.get_or_create_session.return_value = entry
    runner._session_key_for_source = lambda _source: entry.session_key
    return runner, entry


@pytest.mark.asyncio
async def test_refresh_requests_current_session_prompt_and_reloads_tools():
    runner, entry = _make_runner()

    out = await runner._handle_refresh_command(_make_event())

    runner.persistence.aio.sessions.request_prompt_refresh.assert_awaited_once_with("sess-1")
    runner._handle_reload_skills_command.assert_awaited_once()
    runner._execute_mcp_reload.assert_awaited_once()
    runner._evict_cached_agent.assert_not_called()
    assert "Refreshed" in out
    assert "sess-1" in out


@pytest.mark.asyncio
async def test_refresh_without_a_live_session_does_not_create_one():
    runner, _entry = _make_runner(with_session=False)

    out = await runner._handle_refresh_command(_make_event())

    runner.persistence.aio.sessions.request_prompt_refresh.assert_not_awaited()
    runner._handle_reload_skills_command.assert_not_awaited()
    runner._execute_mcp_reload.assert_not_awaited()
    runner.session_store.get_or_create_session.assert_not_called()
    assert "No active session" in out


@pytest.mark.asyncio
async def test_refresh_command_is_registered_for_telegram():
    from hermes_cli.commands import GATEWAY_KNOWN_COMMANDS, resolve_command
    from hermes_cli.commands_platforms import telegram_bot_commands

    cmd = resolve_command("refresh")
    assert cmd is not None
    assert cmd.name == "refresh"
    assert "refresh" in GATEWAY_KNOWN_COMMANDS
    assert "refresh" in {name for name, _desc in telegram_bot_commands()}