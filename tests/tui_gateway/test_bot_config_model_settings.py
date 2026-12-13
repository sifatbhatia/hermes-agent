"""A bot profile's own thinking level and context pin, as the apps read and write them.

The app edits `agent.reasoning_effort` and `model.context_length` beside the model, so these are the
two settings that decide what every turn for that bot actually runs on.
"""

import pytest

from tui_gateway.frange import routes_core


def test_reasoning_setting_accepts_levels_and_clear():
    assert routes_core.check_reasoning_setting({"reasoningEffort": " XHigh "}) == "xhigh"
    assert routes_core.check_reasoning_setting({"reasoningEffort": "ultra"}) == "ultra"
    assert routes_core.check_reasoning_setting({"reasoningEffort": ""}) is None
    assert routes_core.check_reasoning_setting({"reasoningEffort": None}) is None
    assert routes_core.check_reasoning_setting({}) is None


@pytest.mark.parametrize("value", ["hgih", "Extra High", 7, ["high"]])
def test_reasoning_setting_refuses_anything_but_a_level(value):
    with pytest.raises(ValueError):
        routes_core.check_reasoning_setting({"reasoningEffort": value})


def test_context_setting_takes_tokens_and_refuses_junk():
    assert routes_core.check_context_setting({"contextLength": 512_000}) == 512_000
    assert routes_core.check_context_setting({"contextLength": None}) is None
    assert routes_core.check_context_setting({}) is None
    for bad in (0, 100, True, "512k", 1.5):
        with pytest.raises(ValueError):
            routes_core.check_context_setting({"contextLength": bad})


def test_settings_keep_every_sibling_key():
    cfg = {
        "agent": {"max_turns": 5, "reasoning_effort": "high"},
        "model": {"default": "gpt-6-luna", "context_length": 900_000},
    }
    routes_core._write_reasoning_setting(cfg, None)
    assert cfg["agent"] == {"max_turns": 5}
    routes_core._write_reasoning_setting(cfg, "xhigh")
    assert cfg["agent"] == {"max_turns": 5, "reasoning_effort": "xhigh"}

    routes_core._write_context_setting(cfg["model"], None)
    assert cfg["model"] == {"default": "gpt-6-luna"}
    routes_core._write_context_setting(cfg["model"], 512_000)
    assert cfg["model"]["context_length"] == 512_000


def test_clearing_the_only_agent_key_drops_the_section():
    cfg = {"agent": {"reasoning_effort": "low"}}
    routes_core._write_reasoning_setting(cfg, None)
    assert "agent" not in cfg