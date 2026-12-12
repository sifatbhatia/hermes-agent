"""Codex Responses HTTP-200 soft failures (``response.status == "failed"``) must reach the
same-provider credential pool before cross-provider fallback (#24159).

The SDK never raises on these, so the exception path's ``_recover_with_credential_pool`` never
sees them; ``retry_invalid_response`` has to classify ``response.error`` itself.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
import base64
import json
import time

import pytest

from agent.agent_runtime_helpers import recover_with_credential_pool
from agent.credential_pool import STATUS_EXHAUSTED, CredentialPool, PooledCredential
from agent.turn_response_check import retry_invalid_response
from agent.turn_retry_state import TurnRetryState

_BASE_URL = "https://chatgpt.com/backend-api/codex"


@pytest.fixture(autouse=True)
def no_installed_payload_activation(monkeypatch):
    # This checkout lives under the real Hermes home; never inspect the installed payload.
    import pm.environments
    monkeypatch.setattr(pm.environments, "activate_dependencies", lambda *_args, **_kwargs: None)


def _entry(i: int, account: str | None = None) -> PooledCredential:
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    token = f"{part({'alg': 'none'})}.{part({'exp': time.time() + 7200, 'sub': f'user-{i}', 'https://api.openai.com/auth': {'chatgpt_account_id': account or f'account-{i}'}})}.sig"
    return PooledCredential(
        provider="openai-codex", id=f"cred-{i}", label=f"acct-{i}", auth_type="oauth", priority=i,
        source="manual", access_token=token, base_url=_BASE_URL,
    )


class _Agent:
    log_prefix = ""
    quiet_mode = True
    api_mode = "codex_responses"
    provider = "openai-codex"
    model = "gpt-5.1-codex"
    base_url = _BASE_URL
    _fallback_chain = ()
    _fallback_index = 0
    _credential_pool_revert_id = None

    def __init__(self, pool: CredentialPool) -> None:
        self._credential_pool = pool
        self.api_key = pool.select().access_token
        self.swapped_to: list = []
        self._try_activate_fallback = MagicMock(return_value=False)

    def _recover_with_credential_pool(self, **kwargs):
        return recover_with_credential_pool(self, **kwargs)

    def _extract_api_error_context(self, error):
        from agent.agent_runtime_helpers import extract_api_error_context

        return extract_api_error_context(error)

    def _swap_credential(self, entry):
        self.swapped_to.append(entry.id)
        self.api_key = entry.access_token
        return True

    def _has_pending_fallback(self):
        return False

    def _clean_error_message(self, msg):
        return msg

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def _soft_failure(code: str, message: str) -> SimpleNamespace:
    # The SDK types ``response.error`` as ``ResponseError(code=..., message=...)``, not a dict.
    return SimpleNamespace(status="failed", output=[], output_text="", error=SimpleNamespace(code=code, message=message))


def _run(agent: _Agent, response: SimpleNamespace, messages=None):
    if messages is None:
        messages = [{"role": "user", "content": "do the work"}]
    return retry_invalid_response(
        agent, response=response, error_details=["response.status=failed"], _retry=TurnRetryState(),
        thinking_spinner=None, messages=messages, api_messages=[], api_kwargs=None, active_system_prompt=None,
        conversation_history=None, retry_count=0, max_retries=3, compression_attempts=0, api_call_count=1,
        api_request_id="r", api_start_time=0.0, api_duration=0.4, effective_task_id="t", turn_id="turn",
        current_turn_user_idx=0,
    )


def test_quota_soft_failure_rotates_pool_before_provider_fallback():
    pool = CredentialPool("openai-codex", [_entry(0), _entry(1)])
    agent = _Agent(pool)

    verdict = _run(agent, _soft_failure("usage_limit_reached", "You've hit your usage limit. Try again at 3:00 PM."))

    assert verdict.action == "continue"
    assert agent.swapped_to == ["cred-1"] and agent.api_key == pool.entries()[1].access_token
    benched = next(e for e in pool.entries() if e.id == "cred-0")
    assert benched.last_status == STATUS_EXHAUSTED and benched.last_error_reason == "usage_limit_reached"
    agent._try_activate_fallback.assert_not_called()


def test_content_policy_soft_failure_leaves_pool_alone():
    pool = CredentialPool("openai-codex", [_entry(0), _entry(1)])
    agent = _Agent(pool)

    verdict = _run(agent, _soft_failure("content_policy_violation", "Your request was rejected by our safety system."))

    assert verdict.action == "return"
    assert agent.swapped_to == [] and agent.api_key == pool.entries()[0].access_token
    assert all(e.last_status is None for e in pool.entries())
    agent._try_activate_fallback.assert_not_called()


# Failure modes: a plain throttle, an authorization rejection, an already-streamed answer,
# a tool already executed during this turn, and an exhausted last account must never switch
# accounts, replay the turn, or silently fall back to a different provider/model.
def test_plain_rate_limit_does_not_switch_account_or_provider():
    agent = _Agent(CredentialPool("openai-codex", [_entry(0), _entry(1)]))
    verdict = _run(agent, _soft_failure("rate_limit_exceeded", "Too many requests"))
    assert verdict.action == "return"
    assert agent.swapped_to == []
    agent._try_activate_fallback.assert_not_called()


def test_usage_limit_after_tool_action_does_not_rotate_or_replay():
    agent = _Agent(CredentialPool("openai-codex", [_entry(0), _entry(1)]))
    messages = [{"role": "user", "content": "do the work"},
                {"role": "assistant", "tool_calls": [{"id": "one"}]},
                {"role": "tool", "tool_call_id": "one", "content": "done"}]
    verdict = _run(agent, _soft_failure("usage_limit_reached", "The usage limit has been reached"), messages)
    assert verdict.action == "return"
    assert agent.swapped_to == []
    agent._try_activate_fallback.assert_not_called()


def test_usage_limit_after_streamed_output_does_not_rotate_or_replay():
    agent = _Agent(CredentialPool("openai-codex", [_entry(0), _entry(1)]))
    agent._current_streamed_assistant_text = "already sent"
    verdict = _run(agent, _soft_failure("usage_limit_reached", "The usage limit has been reached"))
    assert verdict.action == "return"
    assert agent.swapped_to == []
    agent._try_activate_fallback.assert_not_called()


def test_usage_limit_with_no_sibling_returns_recoverable_failure():
    agent = _Agent(CredentialPool("openai-codex", [_entry(0)]))
    verdict = _run(agent, _soft_failure("usage_limit_reached", "The usage limit has been reached"))
    assert verdict.action == "return"
    assert verdict.result and verdict.result.get("failed")
    assert agent.swapped_to == []
    agent._try_activate_fallback.assert_not_called()


def test_missing_turn_boundary_is_never_assumed_safe():
    from agent.turn_recovery_codex import codex_turn_pristine
    agent = _Agent(CredentialPool("openai-codex", [_entry(0), _entry(1)]))
    assert not codex_turn_pristine(agent, [{"role": "user", "content": "hello"}], None)


def test_quota_skips_alias_of_exhausted_account():
    pool = CredentialPool("openai-codex", [_entry(0, "same"), _entry(1, "same"), _entry(2, "other")])
    agent = _Agent(pool)
    verdict = _run(agent, _soft_failure("usage_limit_reached", "The usage limit has been reached"))
    assert verdict.action == "continue" and agent.swapped_to == ["cred-2"]


def test_unknown_account_identity_fails_closed():
    unknown = _entry(1)
    unknown.access_token = "synthetic-opaque-token"
    pool = CredentialPool("openai-codex", [_entry(0), unknown])
    agent = _Agent(pool)
    verdict = _run(agent, _soft_failure("usage_limit_reached", "The usage limit has been reached"))
    assert verdict.action == "return" and agent.swapped_to == []


class _FakeHttpError(Exception):
    def __init__(self, status, code):
        super().__init__("synthetic provider rejection")
        self.status_code = status
        self.body = {"error": {"type": code, "message": "synthetic provider rejection"}}


def _http_run(agent, error):
    from agent.turn_api_error import handle_api_error
    messages = [{"role": "user", "content": "do the work"}]
    return handle_api_error(
        agent, api_error=error, _retry=TurnRetryState(), thinking_spinner=None,
        messages=messages, api_messages=messages.copy(), api_kwargs={}, system_message=None,
        active_system_prompt=None, conversation_history=None, approx_tokens=1, retry_count=0,
        max_retries=2, compression_attempts=0, max_compression_attempts=0, api_call_count=1,
        api_request_id="fake", api_start_time=0, effective_task_id="fake", turn_id="fake",
        current_turn_user_idx=0,
    )


def test_http_quota_rejection_retries_on_distinct_fake_account():
    pool = CredentialPool("openai-codex", [_entry(0), _entry(1)])
    agent = _Agent(pool)
    result = _http_run(agent, _FakeHttpError(429, "usage_limit_reached"))
    assert result.action == "continue" and agent.swapped_to == ["cred-1"]
    assert agent.provider == "openai-codex" and agent.model == "gpt-5.1-codex"


def test_http_401_refreshes_only_the_matching_fake_account(monkeypatch):
    from agent import turn_api_error
    monkeypatch.setattr(turn_api_error, "recover_before_classification", lambda *_args, **_kwargs: (False, None))
    pool = CredentialPool("openai-codex", [_entry(0), _entry(1)])
    agent = _Agent(pool)
    agent._auth_pool_refresh_counts = {}
    refreshed = _entry(0)
    requests = []
    def refresh_matching(**kwargs):
        requests.append(kwargs.get("credential_id"))
        return refreshed
    monkeypatch.setattr(pool, "try_refresh_matching", refresh_matching)
    result = _http_run(agent, _FakeHttpError(401, "invalid_api_key"))
    assert result.action == "continue" and requests == ["cred-0"]
    assert agent.swapped_to == ["cred-0"]
    assert agent.provider == "openai-codex" and agent.model == "gpt-5.1-codex"
