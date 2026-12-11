"""Windows ConPTY lifecycle probe. Run with the Hermes environment's Python.

Failure cases: child cannot start, output is lost across polls, input is not delivered,
resize is refused, secrets leak to the child, stop leaves a live child, or starting a
second session replaces the first. This runs only isolated fixture processes.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

if len(sys.argv) > 1 and sys.argv[1] == '--fixture':
    print('READY secret=' + str('FRANGE_TEST_TOKEN' in os.environ), flush=True)
    print('ECHO:' + input(), flush=True)
    time.sleep(30)
    raise SystemExit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tui_gateway.frange.external_agents.terminal import TerminalHost

os.environ['FRANGE_TEST_TOKEN'] = 'must-not-leak'
host = TerminalHost()
try:
    pid = host.start('fixture', [sys.executable, str(Path(__file__).resolve()), '--fixture'], tempfile.gettempdir())
    deadline = time.monotonic() + 10
    chunks = []
    while time.monotonic() < deadline:
        chunks = host.output('fixture', 0)['chunks']
        if 'READY' in ''.join(c['data'] for c in chunks):
            break
        time.sleep(.1)
    assert 'READY secret=False' in ''.join(c['data'] for c in chunks), chunks
    cursor = chunks[-1]['seq']
    host.resize('fixture', 100, 30)
    host.input('fixture', 'hello\r')
    while time.monotonic() < deadline:
        later = host.output('fixture', cursor)['chunks']
        if 'ECHO:hello' in ''.join(c['data'] for c in later):
            break
        time.sleep(.1)
    assert 'ECHO:hello' in ''.join(c['data'] for c in later), later
    assert all(c['seq'] > cursor for c in later)
    assert host.start('fixture', [sys.executable], tempfile.gettempdir()) == pid
    host.stop('fixture')
    assert not host.output('fixture', 0)['running']
    print(json.dumps({'result': 'passed', 'pid': pid, 'checks': ['spawn', 'scrub', 'reconnect cursor', 'input', 'resize', 'idempotent start', 'stop']}))
finally:
    host.close()
