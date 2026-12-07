"""A mid-turn provider fallback continues the in-flight turn; it never replays it.

The primary completes tool rounds, then fails on a later API call. The fallback must receive
the assistant tool_calls and tool results those rounds already produced, and the tool functions
must not run a second time — the property cron/Kanban runs depend on.

Two failure shapes are covered:

* an error on the call after completed tool rounds (the normal retry/fallback path), and
* a content-filter stream stall after completed tool rounds (the truncation fallback path).
  The second one used to roll the transcript back to the previous assistant turn, which cut
  the completed tool rounds out of the fallback's view and re-executed their tools.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hermes_constants import PARTIAL_STREAM_STUB_ID
from run_agent import AIAgent


def _tool_defs(*names):
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"{name} tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in names
    ]


def _tool_call(call_id, path):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name="write_file", arguments=f'{{"path": "{path}"}}'),
    )


def _response(*, content=None, tool_calls=None, finish_reason="stop"):
    message = SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        reasoning=None,
        reasoning_content=None,
        reasoning_details=None,
    )
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], model="test/model", usage=None)


def _content_filter_stall():
    """A partial-stream stub whose failure is content-deterministic, so the loop escalates
    straight to the fallback instead of retrying the primary."""
    response = _response(content=None, finish_reason="length")
    response.id = PARTIAL_STREAM_STUB_ID
    response._content_filter_terminated = True
    response._dropped_tool_names = []
    return response


class _RateLimitError(Exception):
    status_code = 429

    def __init__(self):
        super().__init__("Error code: 429 - rate limited")
        self.response = SimpleNamespace(headers={})
        self.body = {"error": {"message": "rate limited"}}


def _wire_view(messages):
    """The role/tool-call/result shape of a request, without provider-specific decoration."""
    view = []
    for message in messages:
        if message.get("role") == "system":
            continue  # the prompt is stable across the swap except its Model/Provider identity lines
        if message.get("role") == "assistant" and message.get("tool_calls"):
            view.append((
                "assistant_tool_calls",
                tuple(
                    (tc["id"], tc["function"]["name"], json.loads(tc["function"]["arguments"]))
                    for tc in message["tool_calls"]
                ),
                message.get("content"),
            ))
        elif message.get("role") == "tool":
            view.append(("tool", message.get("tool_call_id"), message.get("content")))
        else:
            view.append((message.get("role"), message.get("content")))
    return view


def _make_agent():
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_tool_defs("write_file")),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.context_compressor.get_model_context_length", return_value=200_000),
        patch("agent.chat_completion_helpers._fallback_entry_unavailable_without_network", return_value=None),
    ):
        agent = AIAgent(
            api_key="primary-key",
            base_url="https://primary.example/v1",
            provider="custom",
            model="primary-model",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            max_iterations=10,
            fallback_model={
                "provider": "custom",
                "model": "fallback-model",
                "base_url": "https://fallback.example/v1",
                "api_key": "fallback-key",
            },
        )

    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent._disable_streaming = True
    agent.compression_enabled = False
    agent.save_trajectories = False
    agent._session_db = None
    agent.valid_tool_names = {"write_file"}
    return agent


def _run_turn(agent, primary, fallback, record_tool):
    agent.client = primary
    with (
        patch("tools.calls.handle_function_call", side_effect=record_tool),
        # Keep the real try_activate_fallback -> bind_route_entry -> client swap; only its
        # provider resolution is replaced by the fake fallback client.
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(fallback, "fallback-model")),
        patch("agent.model_metadata.get_model_context_length", return_value=200_000),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        return agent.run_conversation("do the task")


def _fake_fallback_client():
    fallback = MagicMock()
    fallback.base_url = "https://fallback.example/v1"
    fallback.api_key = "fallback-key"
    return fallback


def test_fallback_continues_after_completed_tool_rounds_without_reexecuting_tools():
    agent = _make_agent()
    invocations = []

    def record_tool(name, args, *a, **kw):
        invocations.append((name, dict(args)))
        return f"wrote {args['path']}"

    primary = MagicMock()
    # The primary completes two side-effecting tool rounds, then the next API call fails.
    primary.chat.completions.create.side_effect = [
        _response(content="step 1", tool_calls=[_tool_call("c1", "a.txt")], finish_reason="tool_calls"),
        _response(content="step 2", tool_calls=[_tool_call("c2", "b.txt")], finish_reason="tool_calls"),
        _RateLimitError(),
    ]
    fallback = _fake_fallback_client()
    fallback.chat.completions.create.side_effect = [
        _response(content="fallback step", tool_calls=[_tool_call("c3", "c.txt")], finish_reason="tool_calls"),
        _response(content="all done"),
    ]

    result = _run_turn(agent, primary, fallback, record_tool)

    assert result["completed"] is True
    assert result["final_response"] == "all done"
    assert primary.chat.completions.create.call_count == 3
    assert fallback.chat.completions.create.call_count == 2

    # The fallback's first request is the whole in-progress turn: the user ask, then both
    # completed assistant tool_calls with their tool results. Nothing is trimmed or restarted.
    first_fallback_request = fallback.chat.completions.create.call_args_list[0].kwargs["messages"]
    assert first_fallback_request[0]["role"] == "system"
    assert "You are helpful." in first_fallback_request[0]["content"]
    assert _wire_view(first_fallback_request) == [
        ("user", "do the task"),
        (
            "assistant_tool_calls",
            (("c1", "write_file", {"path": "a.txt"}),),
            "step 1",
        ),
        ("tool", "c1", "wrote a.txt"),
        (
            "assistant_tool_calls",
            (("c2", "write_file", {"path": "b.txt"}),),
            "step 2",
        ),
        ("tool", "c2", "wrote b.txt"),
    ]

    # Each completed tool ran exactly once. Replaying the turn from the user message would
    # invoke write_file for a.txt/b.txt a second time (and c.txt would not exist).
    assert invocations == [
        ("write_file", {"path": "a.txt"}),
        ("write_file", {"path": "b.txt"}),
        ("write_file", {"path": "c.txt"}),
    ]


def test_content_filter_fallback_keeps_completed_tool_rounds():
    agent = _make_agent()
    invocations = []

    def record_tool(name, args, *a, **kw):
        invocations.append((name, dict(args)))
        return f"wrote {args['path']}"

    primary = MagicMock()
    # A length-truncated text answer leaves continuation scaffolding behind; then a tool
    # round completes; then the primary's stream dies on a content-filter stall.
    primary.chat.completions.create.side_effect = [
        _response(content="a long partial answer", finish_reason="length"),
        _response(content=None, tool_calls=[_tool_call("c1", "a.txt")], finish_reason="tool_calls"),
        _content_filter_stall(),
    ]
    fallback = _fake_fallback_client()
    fallback.chat.completions.create.side_effect = [_response(content="fallback done")]

    result = _run_turn(agent, primary, fallback, record_tool)

    assert result["completed"] is True
    assert result["final_response"] == "fallback done"
    assert fallback.chat.completions.create.call_count == 1

    # Regression: the old rollback kept only the prefix before the last assistant turn, which
    # deleted the completed tool round. The fallback now sees the assistant tool_calls and its
    # tool result; only the continuation scaffolding is collapsed.
    first_fallback_request = fallback.chat.completions.create.call_args_list[0].kwargs["messages"]
    assert _wire_view(first_fallback_request) == [
        ("user", "do the task"),
        (
            "assistant_tool_calls",
            (("c1", "write_file", {"path": "a.txt"}),),
            "",
        ),
        ("tool", "c1", "wrote a.txt"),
        ("assistant", "a long partial answer"),
    ]

    # The completed tool ran once; it was not re-executed from a replayed turn.
    assert invocations == [("write_file", {"path": "a.txt"})]