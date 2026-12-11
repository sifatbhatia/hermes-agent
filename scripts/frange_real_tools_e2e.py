"""Check real ACP tool events in a disposable workspace without editing files."""
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tui_gateway.frange.external_agents.service import ExternalAgentService

agent = sys.argv[1]
root = Path(tempfile.mkdtemp(prefix="frange-real-tools-"))
service = ExternalAgentService(root)
evidence = {"agent": agent, "result": "failed", "event_types": [], "approved": 0, "denied": 0}
try:
    thread = service.create(agent, None)["threadId"]
    for event in service.run(thread, "Use a shell tool to run exactly pwd, then report the result. Do not edit any files or run other commands.", "tool-probe"):
        kind = event.get("type")
        evidence["event_types"].append(kind)
        if kind == "TOOL_CALL_ARGS" and str(event.get("toolCallId", "")).startswith("canonical-"):
            prompt = json.loads(event["delta"])
            command = prompt.get("command", "").strip().lower()
            choices = prompt.get("choices", [])
            safe = command in ("pwd", "get-location", "cd")
            answer = "once" if safe and "once" in choices else "deny"
            assert service.answer(thread, prompt["promptId"], answer)
            evidence["approved" if answer == "once" else "denied"] += 1
        if kind == "RUN_ERROR":
            evidence["error"] = event.get("message")
    assert evidence["event_types"][-1] == "RUN_FINISHED", evidence.get("error")
    assert "TOOL_CALL_START" in evidence["event_types"], "agent did not produce a tool call"
    rows = service.open(thread)["messages"]
    assert any(row.get("toolCalls") for row in rows), "tool call missing from reopened transcript"
    evidence["result"] = "passed"
except Exception as exc:
    evidence["error"] = f"{type(exc).__name__}: {exc}"
    raise
finally:
    service.close()
    (root / "result.json").write_text(json.dumps(evidence, indent=2))
    print(root / "result.json", flush=True)
