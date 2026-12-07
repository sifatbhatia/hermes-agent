#!/usr/bin/env python3
"""Profile-local inventory and changes, not a live runtime probe."""
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

SAFE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$')


def home():
    value = os.environ.get('HERMES_HOME')
    if not value:
        raise ValueError('HERMES_HOME must identify the active profile')
    root = Path(value).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('HERMES_HOME must be a directory')
    return root


def inventory_skills(root):
    base = root / 'skills'
    if base.is_symlink():
        raise ValueError('profile skills directory is a symlink')
    if not base.exists():
        return []
    if not base.is_dir():
        raise ValueError('profile skills path is not a directory')
    names = []
    def onerror(_error):
        raise ValueError('profile skill scan failed')
    for directory, dirs, files in os.walk(base, followlinks=False, onerror=onerror):
        dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()]
        if 'SKILL.md' in files and not (Path(directory) / 'SKILL.md').is_symlink():
            parts = Path(directory).relative_to(base).parts
            identifier = '/'.join(parts)
            if not parts or not all(SAFE.fullmatch(p) for p in parts):
                identifier = 'sha256:' + hashlib.sha256(identifier.encode('utf-8', errors='surrogatepass')).hexdigest()
            names.append(identifier)
    return sorted(names)


def inventory_plugins(root):
    exe = shutil.which('hermes')
    if not exe:
        raise ValueError('hermes unavailable')
    p = subprocess.run([exe, 'plugins', 'list', '--json'], env=dict(os.environ, HERMES_HOME=str(root)),
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90, check=False)
    if p.returncode:
        raise ValueError('plugin listing failed')
    data = json.loads(p.stdout.decode('utf-8-sig'))
    if not isinstance(data, list):
        raise ValueError('invalid plugin listing')
    result = {}
    for item in data:
        if not isinstance(item, dict):
            raise ValueError('invalid plugin entry')
        name, status = item.get('name'), item.get('status')
        if not isinstance(name, str) or not SAFE.fullmatch(name) or status not in ('enabled', 'not enabled', 'disabled'):
            raise ValueError('invalid plugin entry')
        if name in result and result[name] != status:
            raise ValueError('conflicting duplicate plugin entry')
        result[name] = status
    return dict(sorted(result.items()))


def changes(old, new):
    if old is None or new is None:
        return {'status': 'unknown', 'reason': 'no comparable successful previous observation'}
    before, after = set(old), set(new)
    result = {'status': 'compared', 'added': sorted(after - before), 'removed': sorted(before - after)}
    if isinstance(new, dict):
        result['status_changed'] = [{'name': n, 'from': old[n], 'to': new[n]} for n in sorted(before & after) if old[n] != new[n]]
    return result


def storage(root):
    path = root / 'capability-ledger-v2'
    if path.is_symlink():
        raise ValueError('ledger directory is a symlink')
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise ValueError('ledger path is not a directory')
    if os.name != 'nt':
        os.chmod(path, 0o700)
    return path


def load(directory, name, default):
    path = directory / name
    if path.is_symlink():
        raise ValueError('ledger file is a symlink')
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def save(directory, name, value):
    target = directory / name
    if target.is_symlink():
        raise ValueError('ledger file is a symlink')
    fd, tmp = tempfile.mkstemp(prefix='.ledger-', dir=directory)
    try:
        if os.name != 'nt':
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=True)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main():
    args = sys.argv[1:] or ['show']
    if len(args) != 1 or args[0] not in ('snapshot', 'show', 'history'):
        raise ValueError('Usage: ledger.py [snapshot|show|history]')
    root = home()
    directory = storage(root)
    failed = False
    if args[0] == 'snapshot':
        history = load(directory, 'history.json', [])
        if not isinstance(history, list):
            raise ValueError('invalid history')
        previous = history[-1] if history and isinstance(history[-1], dict) else {}
        value = {'schema': 2, 'observed_at_utc': datetime.now(timezone.utc).isoformat(),
                 'scope': {'skills': 'profile skills on disk only; not enabled or loaded',
                           'plugins': 'fresh CLI configured status; not loaded or healthy',
                           'runtime': 'unknown: independent process cannot inspect resident session'},
                 'checks': {}, 'changes': {}}
        for key, fn in (('skills_on_disk', lambda: inventory_skills(root)),
                        ('plugins_configured', lambda: inventory_plugins(root))):
            try:
                items = fn()
                value['checks'][key] = {'status': 'ok', 'count': len(items), 'items': items}
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                items = None
                failed = True
                value['checks'][key] = {'status': 'failed', 'items': None}
            oldcheck = previous.get('checks', {}).get(key, {})
            old = oldcheck.get('items') if oldcheck.get('status') == 'ok' else None
            value['changes'][key] = changes(old, items)
        save(directory, 'history.json', (history + [value])[-20:])
    else:
        history = load(directory, 'history.json', [])
        if not isinstance(history, list):
            raise ValueError('invalid history')
        value = history if args[0] == 'history' else (history[-1] if history else None)
    print(json.dumps(value, indent=2))
    return 1 if failed else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print('Ledger error: ' + str(exc), file=sys.stderr)
        sys.exit(2)
