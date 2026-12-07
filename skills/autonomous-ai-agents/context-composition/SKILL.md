---
name: context-composition
description: Use when inspecting context sizes and provenance.
---
# Context composition

Bundled in the shared Hermes checkout; normal CLI/gateway startup syncs bundled skills into each profile. Profile opt-out, suppression, an external same-name skill, or user-modified copies can prevent or shadow sync. Existing sessions need a fresh start to see the index; no running session is modified. The shared script can also be run directly with `HERMES_HOME` set to the intended profile, without installing a skill; it refuses an unset `HERMES_HOME`.

Use the profile-local, read-only inspector for a private aggregate view; it cannot inspect the in-memory model request. Resolve `<skill_dir>` from `skill_view` instead of assuming a profile-local copy; a same-name skill can shadow the bundled one. Run:

```bash
python "<skill_dir>/scripts/inspect_context.py"
python "<skill_dir>/scripts/inspect_context.py" --baseline
```

The first uses `HERMES_SESSION_ID` as an **unverified environment reference**, not proof of this child agent's identity. `--session ID` selects an exact profile DB record instead; no fallback to latest. Counts/character lengths are from persisted active and inactive messages, not actual loaded messages, and are not tokenizer counts. No raw contents, IDs, names, config, file paths, or errors are emitted. Request occupancy, model, schemas, loaded skills and file provenance remain unknown. Use the actual session's `/context` and `/status` when available: `/context` may be provider-derived or estimated, so preserve its source and freshness; cumulative throughput is not occupancy. `hermes prompt-size` is a fresh-session offline baseline, not a live session measurement. `--baseline` invokes it and emits only allowlisted numeric aggregates, suppressing stderr and untrusted text; platform defaults to cli. The subprocess and Hermes itself may have side effects; this wrapper doesn't alter prompt, model, toolsets, or cache, and writes no report. Run in the intended project cwd and profile; baseline excludes conversation, may differ by runtime/platform/config, and may fail. No secret-redaction scheme can guarantee other processes' behavior; do not redirect raw Hermes output or pass private content as arguments. Source: https://hermes-agent.nousresearch.com/docs/user-guide/features/context-files and https://hermes-agent.nousresearch.com/docs/reference/slash-commands.
