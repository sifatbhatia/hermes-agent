"""Unit tests for native Interfrange companion gateway (tui_gateway/frange)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from starlette.testclient import TestClient

from tui_gateway.frange.app import create_frange_app
from tui_gateway.frange.presence import collect_bot_presence
from tui_gateway.frange.widgets import render_widget_card, split_cards_and_text


def test_collect_bot_presence_ranks_states_in_memory():
    auth_default = SimpleNamespace(
        profile_id="/home/hermes",
        sessions={"s1": SimpleNamespace(running=False, pending=[], pending_prompts=[])},
    )
    auth_devon = SimpleNamespace(
        profile_id="/home/hermes/profiles/devon",
        sessions={"s2": SimpleNamespace(running=True, pending=[], pending_prompts=[])},
    )
    auth_maya = SimpleNamespace(
        profile_id="/home/hermes/profiles/maya",
        sessions={"s3": SimpleNamespace(running=True, pending=[], pending_prompts=[{"id": "p1"}])},
    )
    runner = SimpleNamespace(
        session_authority=auth_default,
        _profile_authorities={"devon": auth_devon, "maya": auth_maya},
    )
    presence = collect_bot_presence(runner)
    assert presence["default"] == "idle"
    assert presence["devon"] == "working"
    assert presence["maya"] == "needsAnswer"


def test_widget_directive_and_fence_render_to_frange_cards(tmp_path: Path):
    widget_id = "w_test123456"
    sample = {
        "id": widget_id,
        "type": "metric",
        "revisions": [{
            "type": "metric",
            "v": 1,
            "id": widget_id,
            "title": "Jamie / website package",
            "items": [
                {"label": "Project fee", "value": {"value": 900, "format": "currency", "currency": "USD"}},
                {"label": "December start", "value": {"value": 637.5, "format": "currency", "currency": "USD"},
                 "delta": {"value": -0.2917, "good": "down", "period": "after credit"}},
            ],
        }],
    }
    (tmp_path / f"{widget_id}.json").write_text(json.dumps(sample), encoding="utf-8")

    # 1. Explicit ::widget{id="..."}
    pieces = split_cards_and_text(f'Here it is:\n\n::widget{{id="{widget_id}"}}\n\nDone.', widgets_dir=tmp_path)
    assert [p["kind"] for p in pieces] == ["text", "activity", "text"]
    assert pieces[1]["content"]["status"] == "ready"
    assert "Jamie / website package" in pieces[1]["content"]["html"]
    assert "$637.50" in pieces[1]["content"]["html"]

    # 2. Bare ::widget with fallback_widget_id
    pieces2 = split_cards_and_text("Look:\n::widget\nNice.", fallback_widget_id=widget_id, widgets_dir=tmp_path)
    assert [p["kind"] for p in pieces2] == ["text", "activity", "text"]
    assert "$900" in pieces2[1]["content"]["html"]

    # 3. Model puts widget JSON inside ```ui-spec
    fenced = '```ui-spec\n' + json.dumps(sample["revisions"][0]) + '\n```\n'
    pieces3 = split_cards_and_text(fenced, widgets_dir=tmp_path)
    assert len(pieces3) == 1 and pieces3[0]["kind"] == "activity"
    assert pieces3[0]["content"]["status"] == "ready"
    assert "Jamie / website package" in pieces3[0]["content"]["html"]

    # 4. Direct render_widget_card helper
    card = render_widget_card(sample)
    assert card["status"] == "ready"
    assert "--frange-bg" in card["css"]


def test_frange_app_auth_health_presence_and_copilotkit_info():
    runner = SimpleNamespace(
        session_authority=SimpleNamespace(profile_id="/home/hermes", sessions={}),
        _profile_authorities={
            "devon": SimpleNamespace(
                profile_id="/home/hermes/profiles/devon",
                sessions={"s1": SimpleNamespace(running=True, pending=[], pending_prompts=[])},
            )
        },
    )
    app, hub = create_frange_app(runner=runner, token="secret-test-token", port=8788)
    client = TestClient(app)

    # /health is unauthenticated
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["native"] is True
    assert r_health.json()["push"] is True

    # Protected route requires bearer token
    assert client.get("/api/bots/presence").status_code == 401
    assert client.get("/api/bots/presence", headers={"Authorization": "Bearer wrong"}).status_code == 401

    headers = {"Authorization": "Bearer secret-test-token"}
    r_pres = client.get("/api/bots/presence", headers=headers)
    assert r_pres.status_code == 200
    assert r_pres.json()["presence"]["devon"] == "working"

    r_mach = client.get("/api/system/machines", headers=headers)
    assert r_mach.status_code == 200
    assert r_mach.json()["machines"][0]["native"] is True

    r_info = client.get("/copilotkit/info", headers=headers)
    assert r_info.status_code == 200
    assert r_info.json()["native"] is True

    r_threads = client.get("/api/threads", headers=headers)
    assert r_threads.status_code == 200
    assert any(t["profile"] == "devon" and t["profileConnected"] is True for t in r_threads.json()["threads"])
    hub.close()
