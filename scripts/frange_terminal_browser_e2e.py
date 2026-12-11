"""Render and interact with the embedded terminal against an isolated gateway."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

root = Path(tempfile.mkdtemp(prefix="frange-terminal-browser-"))
os.environ["HERMES_COMPANION_DIR"] = str(root)
repo = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(repo))
(root / "agents.json").write_text(json.dumps({"agents": [{"id": "freebuff", "command": sys.executable, "args": [str(repo / "scripts/frange_terminal_http_e2e.py"), "--fixture"]}]}))
from tui_gateway.frange.app import create_frange_app
import uvicorn

app, _ = create_frange_app(token="browser-e2e-token")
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
    assert server.started
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/agents/threads", data=b'{"agentId":"freebuff"}', headers={"Authorization":"Bearer browser-e2e-token", "Content-Type":"application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        tid = json.load(response)["threadId"]
    js = r'''
const { chromium } = require(process.argv[3]);
(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: process.argv[4] });
  try {
    const page = await browser.newPage({ viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true });
    await page.goto(process.argv[1], {waitUntil:'load'});
    await page.waitForFunction(() => document.querySelector('.xterm-rows')?.innerText.includes('READY'), null, {timeout: 30000});
    await page.locator('#lineInput').fill('browser-check');
    await page.locator('#sendBtn').click();
    await page.waitForFunction(() => document.querySelector('.xterm-rows')?.innerText.includes('ECHO:browser-check'), null, {timeout: 15000});
    await page.screenshot({path: process.argv[2]});
    await page.getByRole('button', {name:'Stop terminal'}).click();
    await page.waitForFunction(() => document.querySelector('#status')?.innerText.includes('stopped'), null, {timeout: 15000});
    console.log('terminal browser interaction passed');
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
    url = f"http://127.0.0.1:{port}/terminal#threadId={tid}&token=browser-e2e-token"
    playwright = Path(os.environ.get("FRANGE_PLAYWRIGHT_DIR", str(Path.home() / "hermes-companion" / "node_modules" / "playwright-core")))
    edge = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe"
    result = subprocess.run(["node", "-e", js, url, str(root / "terminal.png"), str(playwright), str(edge)], capture_output=True, text=True, timeout=60)
    (root / "browser.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    print(root, flush=True)
finally:
    server.should_exit = True
    worker.join(timeout=15)
    assert not worker.is_alive()
