"""Exercise real Freebuff via an isolated loopback gateway and disposable profile."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import urllib.request

root = Path(tempfile.mkdtemp(prefix="frange-real-terminal-http-"))
os.environ["HERMES_COMPANION_DIR"] = str(root / "companion")
for key in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
    path = root / key
    path.mkdir()
    os.environ[key] = str(path)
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
evidence = {"result": "failed"}
try:
    for _ in range(100):
        if server.started:
            break
        time.sleep(.05)
    assert server.started
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    def request(path, data=None):
        headers = {"Authorization": "Bearer isolated-token"}
        body = None if data is None else json.dumps(data).encode()
        if body is not None:
            headers["Content-Type"] = "application/json"
        with urllib.request.urlopen(urllib.request.Request(base + path, data=body, headers=headers), timeout=15) as response:
            return json.load(response)
    available = next(a for a in request("/api/agents")["agents"] if a["id"] == "freebuff")
    assert available["available"]
    thread = request("/api/agents/threads", {"agentId": "freebuff"})["threadId"]
    assert request("/api/threads/open", {"sessionId": thread})["agent"]["transport"] == "terminal"
    request("/api/terminal/start", {"threadId": thread})
    deadline = time.monotonic() + 100
    output = ""
    while time.monotonic() < deadline:
        state = request(f"/api/terminal/output?threadId={thread}&after=0")
        output = "".join(c["data"] for c in state["chunks"])
        lower = output.lower()
        if any(text in lower for text in ("welcome to freebuff", "sign in", "log in", "press enter")) or not state["running"]:
            break
        time.sleep(.3)
    (root / "terminal-output.txt").write_text(output, encoding="utf-8")
    assert state["running"] and len(output) > 0, "terminal did not produce live output"
    cursor = state["chunks"][-1]["seq"]
    request("/api/terminal/resize", {"threadId": thread, "cols": 90, "rows": 25})
    request("/api/terminal/input", {"threadId": thread, "data": "\r"})
    time.sleep(1)
    replay = request(f"/api/terminal/output?threadId={thread}&after={cursor}")
    assert all(c["seq"] > cursor for c in replay["chunks"])
    request("/api/terminal/stop", {"threadId": thread})
    assert not request(f"/api/terminal/output?threadId={thread}&after=0")["running"]
    evidence.update(result="passed", discovery=True, start=True, output_bytes=len(output.encode()), input=True, resize=True, reconnect_cursor=True, stop=True, authenticated_turn=False)
except Exception as exc:
    evidence["error"] = f"{type(exc).__name__}: {exc}"
    raise
finally:
    server.should_exit = True
    worker.join(timeout=15)
    evidence["gateway_stopped"] = not worker.is_alive()
    (root / "result.json").write_text(json.dumps(evidence, indent=2))
    print(root / "result.json", flush=True)
