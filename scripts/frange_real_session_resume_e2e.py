"""Check whether a real ACP session survives a service restart in a disposable root."""
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tui_gateway.frange.external_agents.service import ExternalAgentService

agent = sys.argv[1]
root = Path(tempfile.mkdtemp(prefix="frange-real-session-resume-"))
evidence = {"agent": agent, "result": "failed"}
first = ExternalAgentService(root)
try:
    thread = first.create(agent, None)["threadId"]
    events = list(first.run(thread, "Reply exactly FIRST_OK. Do not use tools.", "first"))
    assert events[-1]["type"] == "RUN_FINISHED", events[-1]
finally:
    first.close()
second = ExternalAgentService(root)
try:
    assert second.open(thread)["messages"]
    events = list(second.run(thread, "Reply exactly SECOND_OK. Do not use tools.", "second"))
    evidence["last_event"] = events[-1]
    evidence["streamed_text"] = "".join(event.get("delta", "") for event in events if event.get("type") == "TEXT_MESSAGE_CONTENT")
    assert events[-1]["type"] == "RUN_FINISHED", events[-1]
    assert "SECOND_OK" in evidence["streamed_text"]
    assert "FIRST_OK" not in evidence["streamed_text"], "session/load replay leaked into the new turn"
    evidence["result"] = "passed"
except Exception as exc:
    evidence["error"] = f"{type(exc).__name__}: {exc}"
    raise
finally:
    second.close()
    (root / "result.json").write_text(json.dumps(evidence, indent=2))
    print(root / "result.json", flush=True)
