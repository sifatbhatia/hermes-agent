"""Exercise a real ACP turn, disconnect, reopen and interrupt over isolated HTTP."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import urllib.request

root = Path(tempfile.mkdtemp(prefix="frange-real-reconnect-"))
os.environ["HERMES_COMPANION_DIR"] = str(root)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tui_gateway.frange.app import create_frange_app
import uvicorn

app, _ = create_frange_app(token="isolated-token")
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen(128)
server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
worker = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
worker.start()
agent = sys.argv[1] if len(sys.argv) > 1 else "devin"
early = "--early" in sys.argv
evidence = {"result": "failed", "agent": agent}
response = None
try:
    for _ in range(100):
        if server.started:
            break
        time.sleep(.05)
    assert server.started
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    def post(path, data):
        req = urllib.request.Request(base + path, data=json.dumps(data).encode(), headers={"Authorization": "Bearer isolated-token", "Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=150)
    with post("/api/agents/threads", {"agentId": agent}) as response:
        thread = json.load(response)["threadId"]
    response = post("/copilotkit/agent/hermes/run", {"threadId": thread, "runId": "real-reconnect", "messages": [{"role": "user", "content": "Write 100 numbered lines, each containing a different short sentence. Do not use tools."}]})
    seen = []
    for raw in response:
        if raw.startswith(b"data:"):
            event = json.loads(raw[5:])
            seen.append(event.get("type"))
            if event.get("type") == ("RUN_STARTED" if early else "TEXT_MESSAGE_CONTENT"):
                break
            assert event.get("type") not in ("RUN_ERROR", "RUN_FINISHED"), event
    assert ("RUN_STARTED" if early else "TEXT_MESSAGE_CONTENT") in seen
    response.close()
    with post("/api/threads/open", {"sessionId": thread}) as response:
        reopened = json.load(response)
    evidence["stream_received"] = True
    evidence["reopened_running"] = reopened.get("running") is True
    evidence["reopened_messages"] = bool(reopened.get("messages"))
    assert evidence["reopened_running"] and evidence["reopened_messages"], reopened
    with post("/api/threads/interrupt", {"threadId": thread}) as response:
        evidence["interrupt_accepted"] = response.status == 200
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with post("/api/threads/open", {"sessionId": thread, "statusOnly": True}) as response:
            status = json.load(response)
        if not status.get("running"):
            break
        time.sleep(.2)
    evidence["stopped"] = not status.get("running")
    assert evidence["stopped"], status
    evidence["result"] = "passed"
except Exception as exc:
    evidence["error"] = f"{type(exc).__name__}: {exc}"
    raise
finally:
    if response is not None:
        response.close()
    server.should_exit = True
    worker.join(timeout=15)
    evidence["gateway_stopped"] = not worker.is_alive()
    (root / "result.json").write_text(json.dumps(evidence, indent=2))
    print(root / "result.json", flush=True)
