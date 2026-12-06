"""Provenance for delegation briefs: the text-level form of provenance-routed hand-off (ProvKV).

A lead agent reads things a sub-agent may not be entitled to: other chats (``session_search``), memory,
files outside the task's workspace, and secrets. Hermes cannot follow the lead's attention the way a
KV-cache hand-off can, so it traces the brief by text overlap instead: every run of ``_SHINGLE`` words in a
task's goal or context that also appears in a recorded source is attributed to that source. Secrets are
found by the redactor in the brief itself (registered vault values included).

``delegation.provenance.mode``:

- ``off``: nothing is recorded or checked.
- ``warn`` (default): the brief passes unchanged; what crossed is logged and reported in the tool result.
- ``withhold``: attributed passages become ``[withheld: <source>]`` and secrets are masked.
- ``block``: a delegation whose brief carries any attributed passage is refused.

``delegation.provenance.sources`` lists the sources a sub-agent is NOT entitled to (default: all four).
In ``withhold``/``block`` a sub-agent not entitled to other chats also loses ``session_search``. A
sub-agent keeps the lead's terminal and file tools, so a file it can open itself is not hidden from it.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Optional

logger = logging.getLogger(__name__)

Mode = Literal["off", "warn", "withhold", "block"]
SOURCES = ("secret", "other_chat", "memory", "private_file")
LABELS = {"secret": "secret", "other_chat": "other chat", "memory": "memory", "private_file": "private file"}
MODES: tuple[Mode, ...] = ("off", "warn", "withhold", "block")
DEFAULT_MODE: Mode = "warn"
_ACTIONS = {"warn": "passed unchanged", "withhold": "withheld", "block": "refused"}

# Eight words in a row is long enough that ordinary phrasing does not collide, short enough to catch a
# pasted sentence.
_SHINGLE = 8
_MAX_ENTRIES = 200
_MAX_ENTRY_CHARS = 50_000
_MAX_MEMORY_CHARS = 100_000
_SETTINGS_TTL_S = 5.0
_WORD_RE = re.compile(r"\S+")
_EDGE_PUNCT_RE = re.compile(r"^\W+|\W+$")


# ── settings ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Settings:
    """``delegation.provenance``: the mode, and the sources a sub-agent is not entitled to."""

    mode: Mode = DEFAULT_MODE
    sources: frozenset[str] = frozenset(SOURCES)

    @classmethod
    def parse(cls, delegation_cfg: Any) -> "Settings":
        raw = delegation_cfg.get("provenance") if isinstance(delegation_cfg, dict) else None
        if not isinstance(raw, dict):
            return cls()
        mode = str(raw.get("mode", DEFAULT_MODE)).strip().lower()
        if mode not in MODES:
            logger.warning("delegation.provenance.mode %r is not one of %s; using %r", mode, MODES, DEFAULT_MODE)
            mode = DEFAULT_MODE
        listed = raw.get("sources")
        sources = (frozenset(str(x) for x in listed if str(x) in SOURCES) if isinstance(listed, (list, tuple))
                   else frozenset(SOURCES))
        return cls(mode=mode, sources=sources)  # type: ignore[arg-type]

    @property
    def active(self) -> bool:
        return self.mode != "off" and bool(self.sources)


# Tool results are recorded on every call: re-read the config at most every few seconds.
_settings_cache: tuple[float, Settings] | None = None


def settings(delegation_cfg: Optional[dict] = None) -> Settings:
    global _settings_cache
    if delegation_cfg is not None:
        return Settings.parse(delegation_cfg)
    cached = _settings_cache
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]
    from agent.subagents import config as delegate_tool_config
    parsed = Settings.parse(delegate_tool_config._load_config())
    _settings_cache = (time.monotonic() + _SETTINGS_TTL_S, parsed)
    return parsed


def clear_settings_cache() -> None:
    global _settings_cache
    _settings_cache = None


# ── text helpers ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Entry:
    source: str
    label: str
    shingles: frozenset[int]


def _words(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, normalised word)`` for every word; punctuation at a word's edges is ignored."""
    out = []
    for m in _WORD_RE.finditer(text):
        norm = _EDGE_PUNCT_RE.sub("", m.group().lower())
        if norm:
            out.append((m.start(), m.end(), norm))
    return out


def _shingles(text: str) -> frozenset[int]:
    words = [w[2] for w in _words(text)]
    return frozenset(hash(tuple(words[i:i + _SHINGLE])) for i in range(len(words) - _SHINGLE + 1))


def _strings(value: Any, out: list[str], depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _strings(v, out, depth + 1)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _strings(v, out, depth + 1)


def _result_text(result: Any) -> str:
    """A tool result as plain text: JSON results are unpacked so escaped newlines do not glue words."""
    if result is None:
        return ""
    value = result
    if isinstance(result, str):
        if result.strip()[:1] not in ("{", "["):
            return result
        try:
            value = json.loads(result)
        except ValueError:
            return result
    parts: list[str] = []
    _strings(value, parts)
    return "\n".join(parts)


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _trace(text: str, entries: Iterable[_Entry]) -> dict[str, list[tuple[int, int]]]:
    """Character spans of ``text`` attributed to each source."""
    entries = list(entries)
    words = _words(text)
    if not entries or len(words) < _SHINGLE:
        return {}
    hits: dict[str, list[tuple[int, int]]] = {}
    for i in range(len(words) - _SHINGLE + 1):
        h = hash(tuple(w[2] for w in words[i:i + _SHINGLE]))
        for entry in entries:
            if h in entry.shingles:
                hits.setdefault(entry.source, []).append((words[i][0], words[i + _SHINGLE - 1][1]))
                break
    return {source: _merge(spans) for source, spans in hits.items()}


def _redact(text: str) -> str:
    """The brief with secrets masked (registered vault values included), or the brief itself when the
    redactor reports it is unavailable."""
    from agent.redact import REDACTION_UNAVAILABLE, redact_sensitive_text

    redacted = redact_sensitive_text(text, force=True)
    return text if redacted == REDACTION_UNAVAILABLE else redacted


# ── the lead's ledger ───────────────────────────────────────────────────────

class Ledger:
    """Sensitive text the lead has read this session, as shingle sets (no raw copy is kept)."""

    def __init__(self) -> None:
        self._entries: deque[_Entry] = deque(maxlen=_MAX_ENTRIES)
        self._lock = threading.Lock()

    def record(self, source: str, label: str, text: str) -> None:
        shingles = _shingles(text[:_MAX_ENTRY_CHARS])
        if shingles:
            with self._lock:
                self._entries.append(_Entry(source, label, shingles))

    def entries(self) -> list[_Entry]:
        with self._lock:
            return list(self._entries)


_ledger_lock = threading.Lock()


def ledger(agent: Any) -> Ledger:
    with _ledger_lock:
        existing = getattr(agent, "_provenance_ledger", None)
        if isinstance(existing, Ledger):
            return existing
        created = Ledger()
        agent._provenance_ledger = created
        return created


def _hermes_home(agent: Any) -> Optional[Path]:
    """The lead's own profile home, from its storage handle. No ambient fallback: a hand-off runs on a
    thread that may have lost the session's profile scope, and the launch profile is the wrong answer."""
    home = getattr(getattr(getattr(agent, "persistence", None), "scope", None), "profile_dir", None)
    return Path(home) if isinstance(home, (str, Path)) else None


def _workspace(agent: Any) -> Optional[Path]:
    from agent.subagents.progress import _resolve_workspace_hint

    hint = _resolve_workspace_hint(agent)
    return Path(hint).resolve(strict=False) if hint else None


def _is_private_file(agent: Any, raw_path: Any) -> bool:
    """A file read from the lead's Hermes home (profiles, sessions, memories, credentials) or, when the task
    has a known workspace, from anywhere outside it."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False
    workspace = _workspace(agent)
    path = Path(raw_path).expanduser()
    if not path.is_absolute() and workspace is not None:
        path = workspace / path
    path = path.resolve(strict=False)
    home = _hermes_home(agent)
    if home is not None and (path == home or home.resolve(strict=False) in path.parents):
        return True
    return workspace is not None and not (path == workspace or workspace in path.parents)


def _record_session_search(agent: Any, args: Any, result: Any, cfg: Settings) -> None:
    if "other_chat" not in cfg.sources:
        return
    if getattr(agent, "_delegate_depth", 0) > 0:
        logger.warning("provenance: a sub-agent searched other chats with session_search "
                       "(delegation.provenance.mode=%s)", cfg.mode)
    ledger(agent).record("other_chat", "session_search", _result_text(result))


def _record_read_file(agent: Any, args: Any, result: Any, cfg: Settings) -> None:
    path = args.get("path") if isinstance(args, dict) else None
    if "private_file" in cfg.sources and _is_private_file(agent, path):
        ledger(agent).record("private_file", str(path), _result_text(result))


_RECORDERS: dict[str, Callable[[Any, Any, Any, Settings], None]] = {
    "session_search": _record_session_search,
    "read_file": _record_read_file,
}


def observe_tool_result(agent: Any, tool_name: str, args: Any, result: Any) -> None:
    """Record a successful tool result the lead will read."""
    recorder = _RECORDERS.get(tool_name)
    if recorder is None:
        return
    cfg = settings()
    if cfg.active:
        recorder(agent, args, result, cfg)


def _memory_entries(agent: Any) -> list[_Entry]:
    """MEMORY.md and USER.md of the lead's profile: memory reaches the lead through its system prompt, not a
    tool result, so it is read at hand-off time."""
    home = _hermes_home(agent)
    if home is None:
        return []
    entries = []
    for name in ("MEMORY.md", "USER.md"):
        try:
            text = (home / "memories" / name).read_text(encoding="utf-8", errors="replace")[:_MAX_MEMORY_CHARS]
        except OSError:
            continue
        shingles = _shingles(text)
        if shingles:
            entries.append(_Entry("memory", name, shingles))
    return entries


# ── hand-off review ─────────────────────────────────────────────────────────

def _withhold(text: str, spans: dict[str, list[tuple[int, int]]]) -> str:
    marks = sorted(((s, e, src) for src, ss in spans.items() for s, e in ss), reverse=True)
    for start, end, source in marks:
        text = text[:start] + f"[withheld: {LABELS[source]}]" + text[end:]
    return text


def _review_field(text: str, entries: list[_Entry], policy: Settings) -> tuple[dict[str, int], str]:
    """``(counts by source label, the text the child receives)`` for one goal or context string."""
    spans = _trace(text, entries)
    counts = {LABELS[source]: len(found) for source, found in spans.items()}
    masked = _redact(text) if "secret" in policy.sources else text
    secret_found = masked != text
    if secret_found:
        counts[LABELS["secret"]] = 1
    if policy.mode != "withhold" or not counts:
        return counts, text
    rewritten = _withhold(text, spans)
    return counts, (_redact(rewritten) if secret_found else rewritten)


def review_tasks(parent_agent: Any, task_list: list[dict[str, Any]], cfg: Optional[dict] = None) -> Optional[dict]:
    """Check every task's goal and context before any child is built.

    Returns ``None`` when nothing crossed (or provenance is off), else a report for the tool result:
    ``{"mode", "tasks": [{"task", "sources", "action"}], "note"}``; in ``block`` mode it also carries
    ``"refused": True`` and ``"message"``. In ``withhold`` mode the task dicts are rewritten in place.
    """
    policy = settings(cfg)
    if not policy.active:
        return None
    entries = [e for e in ledger(parent_agent).entries() if e.source in policy.sources]
    if "memory" in policy.sources:
        entries += _memory_entries(parent_agent)
    action = _ACTIONS[policy.mode]
    reported = []
    for index, task in enumerate(task_list):
        counts: dict[str, int] = {}
        for field_name in ("goal", "context"):
            text = task.get(field_name)
            if not isinstance(text, str) or not text.strip():
                continue
            found, task[field_name] = _review_field(text, entries, policy)
            for label, n in found.items():
                counts[label] = counts.get(label, 0) + n
        if counts:
            reported.append({"task": index, "sources": counts, "action": action})
            logger.warning("delegate_task: brief for task %d carries %s; %s (delegation.provenance.mode=%s)",
                           index, ", ".join(f"{n} from {s}" for s, n in counts.items()), action, policy.mode)
    if not reported:
        return None
    return _report(policy.mode, reported)


def _report(mode: str, reported: list[dict[str, Any]]) -> dict[str, Any]:
    report: dict[str, Any] = {"mode": mode, "tasks": reported}
    if mode == "warn":
        report["note"] = ("These briefs repeat text from sources a sub-agent is not entitled to. They were sent "
                          "unchanged; set delegation.provenance.mode to 'withhold' to strip them.")
    elif mode == "withhold":
        report["note"] = "Passages from those sources were replaced with [withheld: ...] before the hand-off."
    else:
        report["refused"] = True
        report["message"] = ("Delegation refused: the brief repeats text from " +
                             ", ".join(sorted({s for t in reported for s in t["sources"]})) +
                             " (delegation.provenance.mode=block). Rewrite the brief without it.")
    return report


def attach_report(result: str, report: Optional[dict]) -> str:
    """Add the report to the delegate_task JSON result the lead reads."""
    if not report:
        return result
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return result
    if not isinstance(payload, dict):
        return result
    payload["provenance"] = report
    return json.dumps(payload, ensure_ascii=False)


def child_disabled_toolsets(cfg: Optional[dict] = None) -> list[str]:
    """Tools a sub-agent loses because it is not entitled to what they reach (withhold/block only)."""
    policy = settings(cfg)
    if policy.mode in ("withhold", "block") and "other_chat" in policy.sources:
        return ["session_search"]
    return []
