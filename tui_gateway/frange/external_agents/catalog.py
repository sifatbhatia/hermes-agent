"""Host-controlled agent and project catalogue for Interfrange."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AgentDefinition:
    id: str
    name: str
    command: str
    args: tuple[str, ...] = ()
    requires: str | None = None
    transport: str = "acp"


_BUILTINS = (
    AgentDefinition("codex", "Codex", "npx", ("-y", "@agentclientprotocol/codex-acp@2.12.1"), "codex"),
    AgentDefinition("devin", "Devin", "devin", ("acp",)),
    AgentDefinition("cursor", "Cursor", "cursor-agent", ("acp",)),
    AgentDefinition("freebuff", "Freebuff", "freebuff", transport="terminal"),
)
_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


class AgentCatalog:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def _config(self) -> dict:
        try:
            value = json.loads((self.data_dir / "agents.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def definitions(self) -> list[AgentDefinition]:
        result = {entry.id: entry for entry in _BUILTINS}
        entries = self._config().get("agents")
        for item in entries if isinstance(entries, list) else []:
            if not isinstance(item, dict):
                continue
            agent_id, command = item.get("id"), item.get("command")
            args = item.get("args", [])
            if not isinstance(agent_id, str) or not _SAFE_ID.fullmatch(agent_id):
                continue
            if not isinstance(command, str) or not command or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                continue
            result[agent_id] = AgentDefinition(agent_id, str(item.get("name") or agent_id), command, tuple(args),
                                               item.get("requires") if isinstance(item.get("requires"), str) else None,
                                               "terminal" if item.get("transport") == "terminal" else "acp")
        return list(result.values())

    def projects(self) -> dict[str, Path]:
        result = {"Scratch": self.data_dir / "workspace"}
        entries = self._config().get("projects")
        for item in entries if isinstance(entries, list) else []:
            if not isinstance(item, dict):
                continue
            name, path = item.get("name"), item.get("path")
            if isinstance(name, str) and name and name != "Scratch" and isinstance(path, str) and Path(path).is_dir():
                result[name] = Path(path)
        return result

    def resolve_project(self, name: str | None) -> Path:
        project = self.projects().get(name or "Scratch")
        if project is None:
            raise ValueError("unknown project")
        project.mkdir(parents=True, exist_ok=True)
        return project
