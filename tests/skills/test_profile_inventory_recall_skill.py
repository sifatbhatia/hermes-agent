import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import pytest

ROOT = Path(__file__).resolve().parents[2]
RECALL = ROOT / 'skills/autonomous-ai-agents/exact-recall/scripts/recall.py'
LEDGER = ROOT / 'skills/autonomous-ai-agents/capability-ledger/scripts/ledger.py'


def run(script, home, *args):
    env = dict(os.environ, HERMES_HOME=str(home))
    return subprocess.run([sys.executable, str(script), *args], env=env, text=True, capture_output=True)


def setup_db(home, text):
    home.mkdir()
    db = sqlite3.connect(home / 'state.db')
    try:
        db.execute('create table messages (id integer primary key, session_id text, role text, content text)')
        db.execute('insert into messages values (1, ?, ?, ?)', ('s', 'user', text))
        db.commit()
    finally:
        db.close()


def test_profile_isolation_and_exact_unicode(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    setup_db(a, 'A😀bc')
    setup_db(b, 'other')
    args = ('slice', '--session-id', 's', '--message-id', '1', '--offset', '1', '--length', '2')
    x, y = run(RECALL, a, *args), run(RECALL, b, *args)
    assert x.returncode == y.returncode == 0
    assert json.loads(x.stdout)['text'] == '😀b'
    assert json.loads(y.stdout)['text'] == 'th'


def test_recall_rejects_symlink_database(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    setup_db(a, 'one')
    setup_db(b, 'two')
    (a / 'state.db').unlink()
    try:
        (a / 'state.db').symlink_to(b / 'state.db')
    except OSError:
        pytest.skip('symlink creation unavailable on this host')
    assert run(RECALL, a, 'health').returncode != 0


def test_ledger_profile_isolation(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    (a / 'skills' / 'one').mkdir(parents=True)
    (a / 'skills' / 'one' / 'SKILL.md').write_text('---\nname: one\n---\n')
    x = run(LEDGER, a, 'snapshot')
    assert x.returncode in (0, 1), x.stderr
    assert json.loads(x.stdout)['checks']['skills_on_disk']['count'] == 1
    assert not (b / 'capability-ledger-v2').exists()
    assert json.loads(run(LEDGER, b, 'show').stdout) is None
    assert json.loads(run(LEDGER, a, 'show').stdout)['checks']['skills_on_disk']['count'] == 1
