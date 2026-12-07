import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'inspect_context.py'
spec = importlib.util.spec_from_file_location('inspect_context', SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

class InspectorTests(unittest.TestCase):
    def test_stored_aggregates_and_no_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(str(Path(d) / 'state.db'))
            db.executescript('CREATE TABLE sessions(id TEXT,input_tokens INTEGER,output_tokens INTEGER,cache_read_tokens INTEGER,cache_write_tokens INTEGER,api_call_count INTEGER); CREATE TABLE messages(session_id TEXT, role TEXT, active INTEGER, content TEXT);')
            db.execute('INSERT INTO sessions VALUES (?,?,?,?,?,?)', ('id-secret', 1, 2, 3, 4, 5))
            db.executemany('INSERT INTO messages VALUES (?,?,?,?)', [('id-secret','user',1,'top-secret'), ('id-secret','tool',0,'private-text'), ('id-secret','hidden-secret',1,'private')])
            db.commit(); db.close()
            result = mod.stored(Path(d), 'id-secret')
            text = json.dumps(result)
            self.assertNotIn('secret', text)
            self.assertNotIn('private', text)
            self.assertEqual(result['status'], 'found')
            self.assertEqual(sum(x['count'] for x in result['message_groups']), 3)
            self.assertEqual(mod.stored(Path(d), 'missing')['status'], 'session_not_found')
            self.assertEqual(mod.stored(Path(d), None)['status'], 'no_session_reference')

    def test_profile_database_isolation_and_untrusted_usage(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            for d in (one, two):
                db = sqlite3.connect(str(Path(d) / 'state.db'))
                db.executescript('CREATE TABLE sessions(id TEXT,input_tokens INTEGER,output_tokens INTEGER,cache_read_tokens INTEGER,cache_write_tokens INTEGER,api_call_count INTEGER); CREATE TABLE messages(session_id TEXT, role TEXT, active INTEGER, content TEXT);')
                if d == one:
                    db.execute('INSERT INTO sessions VALUES (?,?,?,?,?,?)', ('same-id', 'secret-value', 2, 3, 4, 5))
                db.commit(); db.close()
            result = mod.stored(Path(one), 'same-id')
            self.assertIsNone(result['cumulative_usage_not_context_occupancy']['input_tokens'])
            self.assertNotIn('secret-value', json.dumps(result))
            self.assertEqual(mod.stored(Path(two), 'same-id')['status'], 'session_not_found')

    def test_baseline_allowlist_and_failure(self):
        payload = {k:{'bytes':20,'chars':10,'secret':'secret-value'} for k in ('system_prompt','skills_index','memory','user_profile')}
        payload.update(tools={'count':2,'json_bytes':30}, model='secret-value')
        proc = subprocess.CompletedProcess([], 0, json.dumps(payload).encode())
        with patch.object(mod.shutil, 'which', return_value='hermes'), patch.object(mod.subprocess, 'run', return_value=proc):
            result = mod.baseline()
            self.assertEqual(result['status'], 'ok')
            self.assertNotIn('secret', json.dumps(result))
        with patch.object(mod.shutil, 'which', return_value='hermes'), patch.object(mod.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'secret error')):
            self.assertEqual(mod.baseline(), {'status':'failed'})

    def test_profile_required(self):
        env = dict(os.environ); env.pop('HERMES_HOME', None)
        p = subprocess.run([os.sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('refusing default profile', p.stdout)

if __name__ == '__main__': unittest.main()
