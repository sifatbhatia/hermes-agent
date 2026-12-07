import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

SCRIPT = Path(__file__).resolve().parents[2] / 'skills/autonomous-ai-agents/exact-recall/scripts/recall.py'


def test_bounded_role_secret_and_readonly(tmp_path):
    dbpath = tmp_path / 'state.db'
    db = sqlite3.connect(dbpath)
    db.execute('create table messages (id integer primary key, session_id text, role text, content text)')
    db.executemany('insert into messages values (?, ?, ?, ?)', [(1, 's', 'user', 'abc'), (2, 's', 'tool', 'tool data'), (3, 's', 'assistant', 'password=supersecretvalue')])
    db.commit(); db.close()
    def run(session, mid, off, length):
        return subprocess.run([sys.executable, str(SCRIPT), 'slice', '--session-id', session, '--message-id', str(mid), '--offset', str(off), '--length', str(length)], env=dict(os.environ, HERMES_HOME=str(tmp_path)), text=True, capture_output=True)
    for args in [('s', 1, -1, 1), ('s', 1, 0, 1001), ('s', 2, 0, 2), ('s', 3, 0, 2), ("s' OR 1=1 --", 1, 0, 2)]:
        assert run(*args).returncode != 0
    assert json.loads(run('s', 1, 0, 2).stdout)['text'] == 'ab'
    db = sqlite3.connect(dbpath)
    try:
        assert db.execute('select count(*) from messages').fetchone()[0] == 3
    finally:
        db.close()
