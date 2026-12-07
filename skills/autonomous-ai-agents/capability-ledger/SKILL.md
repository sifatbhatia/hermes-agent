---
name: capability-ledger
description: Audit profile capabilities and observed changes over time.
version: 0.1.0
author: Sifat, Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [capabilities, inventory, profiles]
    related_skills: []
---
# Capability ledger

## When to Use
Use for profile skill and configured-plugin inventory and change tracking. This is not a complete runtime audit, backup, or rollback system.

## Procedure
1. Verify that `terminal` receives `HERMES_HOME` for the actual active profile, not a different inherited home. If uncertain, stop. The variable selects the profile; it is not an authorization boundary.
2. `skill_view` reports this skill's actual `skill_dir`; run `python "<skill_dir>/scripts/ledger.py" snapshot` via `terminal`, replacing the placeholder with that path. Run `show` or `history` to inspect saved results. Never assume the script's location equals the profile skills directory.
3. Report timestamp, failed checks and changes. Skills are profile `SKILL.md` files only; plugin statuses come from a fresh `hermes plugins list --json`, not the resident process. Neither means loaded, healthy, or enabled for this session. Runtime tools can be observed through the actual session inventory when available: distinguish `resident_agent`, `one_turn_agent`, `policy_projection`, and `unknown` provenance. Use `/context` and `/status` in that session; `context-composition` only inspects stored aggregates or a fresh baseline. For exact known session-message slices use `session_search` then the shared `exact-recall` skill.

## Pitfalls
Snapshot atomically replaces one history file with up to 20 observations under the active profile's `capability-ledger-v2` directory. It records skill paths, plugin names and configured statuses, not descriptions, config values or raw command output. Unsafe skill path identifiers are SHA-256 hashes, not encryption. Plugin counts are unique names: identical-status duplicate names are collapsed, and conflicting statuses fail the check. Identifiers themselves may be sensitive: keep the profile private. It runs the Hermes CLI in a fresh subprocess and cannot guarantee that command has no side effects. Failed checks and comparisons after failures are unknown, not removals. Older formats are not reconstructed. Concurrent snapshots can lose history; serialize them. POSIX permissions are owner-only; Windows permissions inherit from the profile. This is not race-proof against hostile filesystem modifications. Bundled skill sync can be disabled or shadowed; existing sessions do not hot-reload automatically. Resolve `skill_view`'s actual path, not a presumed profile path.

## Verification
Verify the active profile, check status and timestamp, and treat failed scans as unknown rather than zero.
