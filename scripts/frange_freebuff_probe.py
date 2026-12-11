"""Start installed Freebuff in a disposable profile and report terminal startup."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes_platform.resolver import locate_command
from tui_gateway.frange.external_agents.terminal import TerminalHost

command = locate_command('freebuff').command
if not command:
    raise SystemExit('Freebuff unavailable')
root = Path(tempfile.mkdtemp(prefix='frange-freebuff-probe-'))
for key in ('USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME'):
    target = root / key
    target.mkdir()
    os.environ[key] = str(target)
argv = list(command)
if argv[0].lower().endswith(('.cmd', '.bat')):
    argv = [os.environ.get('COMSPEC', 'cmd.exe'), '/d', '/s', '/c', subprocess.list2cmdline(argv)]
host = TerminalHost()
try:
    pid = host.start('probe', argv, str(root))
    deadline = time.monotonic() + 90
    state = {'chunks': [], 'running': True}
    while time.monotonic() < deadline:
        state = host.output('probe', 0)
        output = ''.join(c['data'] for c in state['chunks']).lower()
        if any(word in output for word in ('sign in', 'log in', 'welcome to freebuff', 'press enter', 'authentication')) or not state['running']:
            break
        time.sleep(.2)
    output = ''.join(c['data'] for c in state['chunks'])
    (root / 'terminal-output.txt').write_text(output, encoding='utf-8')
    cursor = state['chunks'][-1]['seq'] if state['chunks'] else 0
    if state['running']:
        host.resize('probe', 90, 25)
        host.input('probe', '\r')
        time.sleep(1)
    after = host.output('probe', cursor)
    host.stop('probe')
    stopped = not host.output('probe', 0)['running']
    print(json.dumps({'pid':pid, 'was_running':state['running'], 'output_bytes':len(output.encode('utf-8')), 'post_input_chunks':len(after['chunks']), 'stopped':stopped, 'artifact':str(root)}))
finally:
    host.close()
