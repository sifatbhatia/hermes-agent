"""Exercise native authenticated terminal routes with an isolated fixture process.

Failure cases: unauthenticated control; arbitrary agent, executable or cwd injection;
unknown thread; output loss on reconnect; input/resize failure; orphan on shutdown.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

if len(sys.argv) > 1 and sys.argv[1] == '--fixture':
    print('ARGS:' + json.dumps(sys.argv[2:]), flush=True)
    print('READY', flush=True)
    print('ECHO:' + input(), flush=True)
    time.sleep(30)
    raise SystemExit

root = Path(tempfile.mkdtemp(prefix='frange-terminal-e2e-'))
os.environ['HERMES_COMPANION_DIR'] = str(root)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
(root / 'agents.json').write_text(json.dumps({'agents': [{'id': 'freebuff', 'command': sys.executable, 'args': [str(Path(__file__).resolve()), '--fixture']}]}))
from starlette.testclient import TestClient
from tui_gateway.frange.app import create_frange_app
from tui_gateway.frange.state import get_registry
from tui_gateway.frange import routes_core

async def no_gateway_mutation(*args, **kwargs):
    raise AssertionError('fixture must never call the live Hermes gateway')
routes_core.mutate_session = no_gateway_mutation

get_registry().put({'threadId':'fixture', 'sessionId':'acp:fixture', 'agent':'freebuff', 'cwd':str(root / 'workspace')})
app, _ = create_frange_app(token='isolated-token')
headers = {'Authorization':'Bearer isolated-token'}
with TestClient(app) as client:
    assert client.get('/terminal').status_code == 200
    assert client.get('/terminal/app.js').status_code == 200
    assert client.get('/terminal/xterm.js').status_code == 200
    assert client.get('/api/agents').status_code == 401
    catalog = client.get('/api/agents', headers=headers).json()
    freebuff = next(a for a in catalog['agents'] if a['id'] == 'freebuff')
    assert freebuff['available']
    assert {'codex', 'devin', 'cursor'} <= {a['id'] for a in catalog['agents']}
    created = client.post('/api/agents/threads', headers=headers, json={'agentId':'freebuff','project':'Scratch'}).json()
    opened = client.post('/api/threads/open', headers=headers, json={'threadId':created['threadId']}).json()
    assert opened['agent']['transport'] == 'terminal'
    assert client.post('/api/terminal/start', json={'threadId':'fixture'}).status_code == 401
    assert client.post('/api/terminal/start', headers=headers, json={'threadId':'missing'}).status_code == 400
    assert client.post('/api/terminal/start', headers=headers, json={'threadId':'fixture', 'cwd':'C:/', 'command':'cmd.exe'}).status_code == 400
    assert client.post('/api/terminal/start', headers=headers, json={'threadId':'fixture'}).status_code == 200
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = client.get('/api/terminal/output?threadId=fixture&after=0', headers=headers).json()
        if 'READY' in ''.join(c['data'] for c in data['chunks']): break
        time.sleep(.1)
    assert 'READY' in ''.join(c['data'] for c in data['chunks']), data
    cursor = data['chunks'][-1]['seq']
    assert client.post('/api/terminal/resize', headers=headers, json={'threadId':'fixture','cols':100,'rows':30}).status_code == 200
    assert client.post('/api/terminal/input', headers=headers, json={'threadId':'fixture','data':'hello\r'}).status_code == 200
    while time.monotonic() < deadline:
        data = client.get(f'/api/terminal/output?threadId=fixture&after={cursor}', headers=headers).json()
        if 'ECHO:hello' in ''.join(c['data'] for c in data['chunks']): break
        time.sleep(.1)
    assert 'ECHO:hello' in ''.join(c['data'] for c in data['chunks']), data
    assert client.post('/api/terminal/stop', headers=headers, json={'threadId':'fixture'}).status_code == 200
    assert not client.get('/api/terminal/output?threadId=fixture&after=0', headers=headers).json()['running']
    stream = client.get(f'/api/terminal/stream?threadId=fixture&after={cursor}', headers=headers)
    assert stream.status_code == 200 and 'event: chunk' in stream.text and 'ECHO:hello' in stream.text and 'event: exit' in stream.text
    assert client.get('/api/terminal/stream?threadId=fixture&after=0').status_code == 401
    def restart_args(resume):
        assert client.post('/api/terminal/restart', headers=headers, json={'threadId':'fixture', 'resume':resume}).status_code == 200
        end = time.monotonic() + 10
        while time.monotonic() < end:
            text = ''.join(c['data'] for c in client.get('/api/terminal/output?threadId=fixture&after=0', headers=headers).json()['chunks'])
            if 'ARGS:' in text:
                return text
            time.sleep(.1)
        raise AssertionError('restart produced no argument record')
    assert '--continue' in restart_args(True)
    assert '--continue' not in restart_args(False)
    # Deleting a running thread must terminate its process and remove its registry entry.
    assert client.post('/api/terminal/start', headers=headers, json={'threadId':'fixture'}).status_code == 200
    assert client.request('DELETE', '/api/threads', headers=headers, json={'threadId':'fixture'}).status_code == 200
    assert not client.get('/api/terminal/output?threadId=fixture&after=0', headers=headers).json()['running']
    assert all(t['threadId'] != 'fixture' for t in client.get('/api/agents/threads', headers=headers).json()['threads'])
    tid = created['threadId']
    assert client.post('/api/terminal/start', headers=headers, json={'threadId':tid}).status_code == 200
    assert client.post('/api/sessions/delete', headers=headers, json={'sessionId':tid}).status_code == 200
    assert not client.get(f'/api/terminal/output?threadId={tid}&after=0', headers=headers).json()['running']
    persisted = client.post('/api/agents/threads', headers=headers, json={'agentId':'freebuff'}).json()['threadId']
    assert client.post('/api/terminal/start', headers=headers, json={'threadId':persisted}).status_code == 200
    assert client.post('/api/terminal/stop', headers=headers, json={'threadId':persisted}).status_code == 200
app2, _ = create_frange_app(token='isolated-token')
with TestClient(app2) as client:
    assert client.post('/api/terminal/start', headers=headers, json={'threadId':persisted}).status_code == 200
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        text = ''.join(c['data'] for c in client.get(f'/api/terminal/output?threadId={persisted}&after=0', headers=headers).json()['chunks'])
        if 'ARGS:' in text:
            break
        time.sleep(.1)
    assert '--continue' in text, 'gateway restart lost the terminal resume state'
evidence = {'result':'passed', 'artifact':str(root), 'checks':['auth','admission','input','output','cursor','resize','stop','delete both routes','resume and fresh restart','resume after gateway restart']}
(root / 'result.json').write_text(json.dumps(evidence, indent=2), encoding='utf-8')
print(json.dumps(evidence))
