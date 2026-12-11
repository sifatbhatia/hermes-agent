"""Run one real agent in a disposable workspace through the native service."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tui_gateway.frange.external_agents.service import ExternalAgentService

agent = sys.argv[1]
root = Path(tempfile.mkdtemp(prefix="frange-real-acp-"))
service = ExternalAgentService(root)
result = {"agent": agent, "started": False, "finished": False, "events": [], "text": ""}
try:
    thread = service.create(agent, None)
    result["started"] = True
    for event in service.run(thread["threadId"], "Reply with exactly FRANGE_OK. Do not use tools.", "probe"):
        kind = event.get("type")
        result["events"].append(kind)
        if kind == "TEXT_MESSAGE_CONTENT":
            result["text"] += event.get("delta", "")
        if kind == "RUN_ERROR":
            result["error"] = event.get("message")
        if kind == "RUN_FINISHED":
            result["finished"] = True
    result["reopened"] = bool(service.open(thread["threadId"])["messages"])
except Exception as exc:
    result["error"] = f"{type(exc).__name__}: {exc}"
finally:
    service.close()
    result["timestamp"] = int(time.time())
    artifact = root / "result.json"
    artifact.write_text(json.dumps(result, indent=2))
    print(json.dumps({"artifact": str(artifact), **result}), flush=True)
