"""Repeatable ACP subprocess smoke: python scripts/frange_acp_e2e.py.

Failure cases: interleaved updates and responses, reverse permission requests,
an agent exiting with a pending request, and shutdown of the child process.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

if len(sys.argv) > 1 and sys.argv[1] == "--fixture":
    for line in sys.stdin:
        msg = json.loads(line)
        method = msg.get("method")
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {}, "inheritedToken": "FRANGE_TEST_TOKEN" in os.environ}
        elif method == "session/new":
            result = {"sessionId": "fixture"}
        elif method == "session/prompt":
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "fixture", "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}}}}), flush=True)
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "fixture", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hello"}}}}), flush=True)
            grant = (msg.get("params", {}).get("prompt") or [{}])[0].get("text") == "grant"
            options = [{"optionId": "yes", "kind": "allow_once", "name": "Allow"}, {"optionId": "no", "kind": "reject_once", "name": "Deny"}] if grant else []
            if grant:
                print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "fixture", "update": {"sessionUpdate": "tool_call", "toolCallId": "tool1", "title": "Read file", "status": "in_progress", "rawInput": {"path": "demo"}}}}), flush=True)
                print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "fixture", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tool1", "status": "completed", "rawOutput": "done"}}}), flush=True)
            print(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "session/request_permission", "params": {"sessionId": "fixture", "toolCall": {"title": "Run fixture"}, "options": options}}), flush=True)
            reply = json.loads(sys.stdin.readline())
            assert reply["result"]["outcome"] == ({"outcome": "selected", "optionId": "yes"} if grant else {"outcome": "cancelled"})
            result = {"stopReason": "end_turn"}
        elif method == "fixture/exit":
            sys.exit(0)
        else:
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
    sys.exit(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tui_gateway.frange.external_agents.acp import AcpConnection
from tui_gateway.frange.external_agents.host import AcpSession
from tui_gateway.frange.external_agents.catalog import AgentCatalog
from tui_gateway.frange.external_agents.service import ExternalAgentService

with tempfile.TemporaryDirectory() as root:
    root_path = Path(root)
    project = root_path / "approved"
    project.mkdir()
    (root_path / "agents.json").write_text(json.dumps({"projects": [{"name": "allowed", "path": str(project)}]}), encoding="utf-8")
    catalog = AgentCatalog(root_path)
    assert set(("codex", "devin", "cursor", "freebuff")) <= {row.id for row in catalog.definitions()}
    assert catalog.resolve_project("allowed") == project
    try:
        catalog.resolve_project(str(project))
        raise AssertionError("request path bypassed project allowlist")
    except ValueError:
        pass

updates = []
os.environ["FRANGE_TEST_TOKEN"] = "must-not-reach-child"
conn = AcpConnection([sys.executable, str(Path(__file__).resolve()), "--fixture"], cwd=tempfile.gettempdir(), on_update=updates.append)
try:
    initialized = conn.request("initialize", {"protocolVersion": 1}, timeout=5)
    assert initialized["protocolVersion"] == 1
    assert not initialized["inheritedToken"]
    assert conn.request("session/new", {"cwd": tempfile.gettempdir(), "mcpServers": []}, timeout=5)["sessionId"] == "fixture"
    assert conn.request("session/prompt", {"sessionId": "fixture", "prompt": []}, timeout=5)["stopReason"] == "end_turn"
    assert any(update["update"]["content"]["text"] == "hello" for update in updates)
    try:
        conn.request("fixture/exit", {}, timeout=5)
        raise AssertionError("child exit did not fail pending request")
    except RuntimeError:
        pass
finally:
    conn.close()
session_updates = []
session = AcpSession([sys.executable, str(Path(__file__).resolve()), "--fixture"], cwd=tempfile.gettempdir(), on_update=session_updates.append)
try:
    assert session.open() == "fixture"
    assert session.prompt("hello")["stopReason"] == "end_turn"
    assert any(update["update"]["content"]["text"] == "hello" for update in session_updates)
finally:
    session.close()
with tempfile.TemporaryDirectory() as root:
    root_path = Path(root)
    (root_path / "agents.json").write_text(json.dumps({"agents": [{"id": "fixture", "command": sys.executable, "args": [str(Path(__file__).resolve()), "--fixture"]}]}), encoding="utf-8")
    service = ExternalAgentService(root_path)
    try:
        thread = service.create("fixture", None)
        events = list(service.run(thread["threadId"], "hello", "run-1"))
        assert any(event.get("type") == "REASONING_MESSAGE_CONTENT" and event.get("delta") == "thinking" for event in events)
        assert any(event.get("type") == "TEXT_MESSAGE_CONTENT" and event.get("delta") == "hello" for event in events)
        assert events[-1]["type"] == "RUN_FINISHED"
        opened = service.open(thread["threadId"])
        assert [row["role"] for row in opened["messages"]] == ["user", "reasoning", "assistant"]
        assert opened["messages"][-1]["content"] == "hello"
        assert service.list_threads()[0]["threadId"] == thread["threadId"]
        received = []
        for event in service.run(thread["threadId"], "grant", "run-2"):
            received.append(event)
            if event.get("type") == "TOOL_CALL_ARGS" and event.get("toolCallId", "").startswith("canonical-"):
                prompt = json.loads(event["delta"])
                reopened = service.open(thread["threadId"])
                assert any(any(call.get("id") == event["toolCallId"] for call in row.get("toolCalls", [])) for row in reopened["messages"]), "approval was lost on reconnect"
                assert service.answer(thread["threadId"], prompt["promptId"], "once")
        assert received[-1]["type"] == "RUN_FINISHED"
        assert any(event.get("type") == "TOOL_CALL_RESULT" and event.get("content") == "done" for event in received)
        assert any(event.get("type") == "CUSTOM" and event.get("name") == "hermes.request.settled" for event in received)
    finally:
        service.close()
if "--http-integration" in sys.argv:
 with tempfile.TemporaryDirectory() as root:
    from starlette.testclient import TestClient
    from tui_gateway.frange import state
    from tui_gateway.frange.app import create_frange_app
    root_path = Path(root)
    (root_path / "agents.json").write_text(json.dumps({"agents": [{"id": "fixture", "command": sys.executable, "args": [str(Path(__file__).resolve()), "--fixture"]}]}), encoding="utf-8")
    os.environ["HERMES_COMPANION_DIR"] = root
    state._REGISTRY = state.ThreadRegistry(root_path / "threads.json")
    app, _hub = create_frange_app(token="e2e-token")
    with TestClient(app) as client:
        assert client.get("/api/agents").status_code == 401
        headers = {"Authorization": "Bearer e2e-token"}
        assert any(row["id"] == "fixture" and row["available"] for row in client.get("/api/agents", headers=headers).json()["agents"])
        created = client.post("/api/agents/threads", headers=headers, json={"agentId": "fixture"}).json()
        thread_id = created["threadId"]
        response = client.post("/copilotkit/agent/hermes/run", headers=headers, json={"threadId": thread_id, "runId": "http-e2e", "messages": [{"role": "user", "content": "hello"}]})
        assert response.status_code == 200 and '"type":"RUN_FINISHED"' in response.text
        opened = client.post("/api/threads/open", headers=headers, json={"sessionId": thread_id}).json()
        assert opened["messages"][-1]["content"] == "hello"
        assert client.post("/api/agents/threads", headers=headers, json={"agentId": "fixture", "project": root}).status_code == 400
        assert client.post("/api/sessions/delete", headers=headers, json={"sessionId": thread_id}).status_code == 200
        assert all(row["threadId"] != thread_id for row in client.get("/api/agents/threads", headers=headers).json()["threads"])
artifact = Path(tempfile.gettempdir()) / "frange-acp-e2e.json"
artifact.write_text(json.dumps({"result": "passed", "update": updates[0], "permission": "cancelled", "child_exit": "reported", "native_session": "prompt complete", "http_auth_and_agui": "passed" if "--http-integration" in sys.argv else "not run"}, indent=2), encoding="utf-8")
print(artifact)
