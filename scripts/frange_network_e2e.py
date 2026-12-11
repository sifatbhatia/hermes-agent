"""Isolated loopback gateway smoke. Leaves a JSON evidence artifact in its temp directory."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

root = Path(tempfile.mkdtemp(prefix="frange-network-e2e-"))
os.environ["HERMES_COMPANION_DIR"] = str(root)
repo = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(repo))
(root / "agents.json").write_text(json.dumps({"agents": [{"id": "fixture", "command": sys.executable, "args": [str(repo / "scripts/frange_acp_e2e.py"), "--fixture"]}]}))
from tui_gateway.frange.app import create_frange_app
import uvicorn

app, _ = create_frange_app(token="isolated-network-token")
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen(128)
port = sock.getsockname()[1]
server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
worker = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
worker.start()
try:
    for _ in range(100):
        if server.started:
            break
        time.sleep(.05)
    assert server.started, "isolated gateway did not start"
    base = f"http://127.0.0.1:{port}"
    def request(path, data=None, auth=True):
        headers = {"Authorization": "Bearer isolated-network-token"} if auth else {}
        body = None if data is None else json.dumps(data).encode()
        if body is not None:
            headers["Content-Type"] = "application/json"
        with urllib.request.urlopen(urllib.request.Request(base + path, data=body, headers=headers), timeout=20) as response:
            return response.read().decode()
    try:
        request("/api/agents", auth=False)
        raise AssertionError("unauthenticated request accepted")
    except urllib.error.HTTPError as error:
        assert error.code == 401
    assert json.loads(request("/health"))
    catalog = json.loads(request("/api/agents"))
    assert {"fixture", "freebuff", "codex", "devin", "cursor"} <= {a["id"] for a in catalog["agents"]}
    created = json.loads(request("/api/agents/threads", {"agentId": "fixture"}))
    thread = created["threadId"]
    stream = request("/copilotkit/agent/hermes/run", {"threadId": thread, "runId": "network-e2e", "messages": [{"role": "user", "content": "hello"}]})
    assert '"type":"RUN_FINISHED"' in stream and '"delta":"hello"' in stream
    opened = json.loads(request("/api/threads/open", {"sessionId": thread}))
    assert opened["messages"][-1]["content"] == "hello"
    evidence = {"result": "passed", "checks": ["loopback HTTP", "auth", "catalog", "fixture ACP streaming", "reopen transcript"], "actual_agent_turn": False}
    (root / "result.json").write_text(json.dumps(evidence, indent=2))
    print(root / "result.json")
finally:
    server.should_exit = True
    worker.join(timeout=10)
    assert not worker.is_alive(), "isolated gateway did not stop"
