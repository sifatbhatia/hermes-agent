#!/usr/bin/env python3
"""Private aggregate-only context inspection; never prints session content."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess


def stored(home, session):
    if not session:
        return {"status": "no_session_reference"}
    db = home / 'state.db'
    if not db.is_file():
        return {"status": "database_unavailable"}
    try:
        con = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
        try:
            con.execute('PRAGMA query_only=ON')
            row = con.execute('SELECT input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, api_call_count FROM sessions WHERE id = ?', (session,)).fetchone()
            if row is None:
                return {"status": "session_not_found"}
            counts = con.execute("SELECT CASE WHEN role IN ('user','assistant','tool','system') THEN role ELSE 'other' END, CASE WHEN active = 1 THEN 'active' ELSE 'inactive' END, count(*), coalesce(sum(length(content)), 0) FROM messages WHERE session_id = ? GROUP BY 1, 2", (session,)).fetchall()
            return {"status": "found", "source": "profile SQLite persisted records; may lag and differ from loaded context", "message_groups": [{"role": r, "record_state": a, "count": n, "content_characters": c} for r, a, n, c in counts], "cumulative_usage_not_context_occupancy": {k: v if type(v) is int and v >= 0 else None for k, v in zip(('input_tokens','output_tokens','cache_read_tokens','cache_write_tokens','api_call_count'), row)}}
        finally:
            con.close()
    except (sqlite3.Error, OSError, ValueError):
        return {"status": "database_read_failed"}


def baseline():
    exe = shutil.which('hermes')
    if not exe:
        return {"status": "hermes_not_found"}
    try:
        result = subprocess.run([exe, 'prompt-size', '--json'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90, check=False)
        if result.returncode:
            return {"status": "failed"}
        data = json.loads(result.stdout.decode('utf-8-sig'))
        out = {}
        for key in ('system_prompt', 'skills_index', 'memory', 'user_profile'):
            item = data.get(key)
            if not isinstance(item, dict):
                raise ValueError()
            out[key] = {k: item[k] for k in ('chars', 'bytes') if type(item.get(k)) is int and item[k] >= 0}
            if len(out[key]) != 2:
                raise ValueError()
        tools = data.get('tools')
        if not isinstance(tools, dict) or any(type(tools.get(k)) is not int or tools[k] < 0 for k in ('count','json_bytes')):
            raise ValueError()
        out['tools'] = {k: tools[k] for k in ('count', 'json_bytes')}
        return {"status": "ok", "source": "hermes prompt-size fresh cli simulation; not live", "measurements": out}
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, UnicodeError):
        return {"status": "failed"}


def main():
    parser = argparse.ArgumentParser(description='Aggregate-only profile context inspection')
    parser.add_argument('--session', help='Exact stored session ID; otherwise environment reference')
    parser.add_argument('--baseline', action='store_true', help='Also run offline fresh CLI prompt-size simulation')
    args = parser.parse_args()
    home = os.environ.get('HERMES_HOME')
    if not home:
        print(json.dumps({"status": "HERMES_HOME_unset; refusing default profile"}))
        return 2
    reference = args.session if args.session is not None else os.environ.get('HERMES_SESSION_ID')
    data = {"reference": "explicit; identity and liveness unverified" if args.session is not None else "environment; identity and liveness unverified", "stored_session": stored(Path(home), reference), "live_request": {"status": "unknown", "reason": "no access to resident agent; use /context or /status in target session"}, "loaded_sources": "unknown; persisted messages and fresh baseline do not prove loaded sources", "baseline": baseline() if args.baseline else {"status": "not_requested"}}
    print(json.dumps(data, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
