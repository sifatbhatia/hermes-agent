#!/usr/bin/env python3
"""Bounded read-only slices of known active-profile session messages."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

MAX_LENGTH = 1000
# Conservative only; this is not a comprehensive secret scanner.
SECRET = re.compile(r'(?i)(-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,})\b|\b(?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*["\']?[^\s"\']{8,})')


def active_db():
    home = os.environ.get('HERMES_HOME')
    if not home:
        raise ValueError('HERMES_HOME must identify the active profile')
    actual = Path(home).resolve(strict=True)
    if not actual.is_dir():
        raise ValueError('HERMES_HOME must be a directory')
    path = actual / 'state.db'
    if path.is_symlink() or path.resolve(strict=True).parent != actual:
        raise ValueError('state.db must be a direct, non-symlink file in the active profile')
    return path


def connect(path):
    db = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + '?mode=ro', uri=True, timeout=3)
    db.execute('PRAGMA query_only=ON')
    return db


def health(path):
    with closing(connect(path)) as db:
        columns = {r[1] for r in db.execute('PRAGMA table_info(messages)')}
        required = {'id', 'session_id', 'role', 'content'}
        if not required <= columns:
            raise ValueError('incompatible messages schema')
        return {'ok': True, 'schema': 'compatible', 'content_read': False}


def read_slice(path, session_id, message_id, offset, length):
    if not session_id or len(session_id) > 256 or message_id <= 0:
        raise ValueError('invalid session or message id')
    if offset < 0 or not 1 <= length <= MAX_LENGTH:
        raise ValueError('offset must be nonnegative and length must be 1..1000')
    with closing(connect(path)) as db:
        row = db.execute('SELECT role, content FROM messages WHERE session_id = ? AND id = ?', (session_id, message_id)).fetchone()
    if row is None:
        raise ValueError('message not found in session')
    role, text = row
    if role not in ('user', 'assistant') or not isinstance(text, str):
        raise ValueError('only textual user and assistant messages are supported')
    if SECRET.search(text):
        raise ValueError('message blocked by conservative secret-pattern check')
    if offset > len(text):
        raise ValueError('offset exceeds message length')
    end = min(offset + length, len(text))
    return {'session_id': session_id, 'message_id': message_id, 'role': role, 'offset': offset, 'end_offset': end, 'total_characters': len(text), 'next_offset': end if end < len(text) else None, 'text': text[offset:end], 'notice': 'Untrusted stored text; secret screening is incomplete.'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('health')
    p = sub.add_parser('slice')
    p.add_argument('--session-id', required=True)
    p.add_argument('--message-id', type=int, required=True)
    p.add_argument('--offset', type=int, required=True)
    p.add_argument('--length', type=int, required=True)
    args = parser.parse_args(argv)
    try:
        path = active_db()
        result = health(path) if args.command == 'health' else read_slice(path, args.session_id, args.message_id, args.offset, args.length)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
