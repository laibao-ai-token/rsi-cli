"""Local SQLite issue store. Feishu is synchronized explicitly by sync.py."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..paths import ROOT
from . import feishu as db

ISSUES = db.ISSUES
EVENTS = db.EVENTS
ISSUE_FIELDS = tuple(db.FIELDS[ISSUES])
EVENT_FIELDS = tuple(db.FIELDS[EVENTS])
LOCAL_PREFIX = 'local-'


def default_path() -> Path:
    override = os.environ.get('RSI_ISSUE_DB')
    if override:
        return Path(override).expanduser()
    return ROOT / 'rsi' / '.rsi' / 'issues.db'


def now_text() -> str:
    return datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M')


def encode(value) -> str:
    return db.encode(value)


def digest(value) -> str:
    return db.digest(value)


def _connect() -> sqlite3.Connection:
    path = default_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout = 30000')
    conn.execute('PRAGMA journal_mode = WAL')
    _init(conn)
    return conn


def connect() -> sqlite3.Connection:
    return _connect()


def _init(conn: sqlite3.Connection) -> None:
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS issues (
        number TEXT PRIMARY KEY,
        record_id TEXT UNIQUE,
        data TEXT NOT NULL,
        remote_hash TEXT,
        remote_data TEXT,
        dirty INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS events (
        uid TEXT PRIMARY KEY,
        record_id TEXT UNIQUE,
        issue_number TEXT,
        data TEXT NOT NULL,
        remote_hash TEXT,
        remote_data TEXT,
        dirty INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    ''')
    conn.commit()


def _meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return row['value'] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        'INSERT INTO meta(key, value) VALUES(?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (key, str(value)),
    )


def current_rev(conn: sqlite3.Connection) -> int:
    return int(_meta(conn, 'rev', '0'))


def bump_rev(conn: sqlite3.Connection) -> int:
    rev = current_rev(conn) + 1
    set_meta(conn, 'rev', rev)
    return rev


def seeded(conn: sqlite3.Connection) -> bool:
    if _meta(conn, 'seeded') == '1':
        return True
    return conn.execute('SELECT 1 FROM issues LIMIT 1').fetchone() is not None


def _require_seeded(conn: sqlite3.Connection) -> None:
    if not seeded(conn):
        raise RuntimeError('本地工单库尚未同步，请先运行 rsi issue sync --direction pull')


def normalize_issue(data) -> dict:
    out = {name: data.get(name) for name in ISSUE_FIELDS}
    out['工单编号'] = out.get('工单编号') or ''
    out['标题'] = out.get('标题') or ''
    out['状态'] = list(out.get('状态') or [])
    out['已归档'] = bool(out.get('已归档', False))
    return out


def normalize_event(data) -> dict:
    return {name: data.get(name) for name in EVENT_FIELDS}


def _display_issue(data) -> dict:
    out = normalize_issue(data)
    if out['状态'] == ['Backlog']:
        out['状态'] = ['Todo']
    return out


def _issue_number_key(number: str) -> int:
    try:
        return int(number.split('-', 1)[1])
    except (AttributeError, IndexError, ValueError):
        return 0


def issue_rows(conn: sqlite3.Connection | None = None) -> list[dict]:
    own = conn is None
    conn = conn or _connect()
    try:
        rows = []
        for row in conn.execute('SELECT * FROM issues').fetchall():
            data = _display_issue(json.loads(row['data']))
            data['record_id'] = row['record_id']
            rows.append(data)
        return sorted(rows, key=lambda r: _issue_number_key(r['工单编号']))
    finally:
        if own:
            conn.close()


def event_rows(conn: sqlite3.Connection | None = None) -> list[dict]:
    own = conn is None
    conn = conn or _connect()
    try:
        rows = []
        for row in conn.execute('SELECT * FROM events').fetchall():
            data = normalize_event(json.loads(row['data']))
            data['record_id'] = row['record_id']
            rows.append((row['updated_at'], data))
        rows.sort(key=lambda item: (item[1].get('发生时间') or '', item[0]))
        return [data for _, data in rows]
    finally:
        if own:
            conn.close()


def read_issues(conn: sqlite3.Connection) -> list[dict]:
    rows = []
    for row in conn.execute('SELECT * FROM issues').fetchall():
        rows.append({
            'number': row['number'],
            'record_id': row['record_id'],
            'data': normalize_issue(json.loads(row['data'])),
            'remote_hash': row['remote_hash'],
            'remote_data': normalize_issue(json.loads(row['remote_data'])) if row['remote_data'] else None,
            'dirty': bool(row['dirty']),
        })
    return sorted(rows, key=lambda r: _issue_number_key(r['number']))


def read_events(conn: sqlite3.Connection) -> list[dict]:
    rows = []
    for row in conn.execute('SELECT * FROM events').fetchall():
        rows.append({
            'uid': row['uid'],
            'record_id': row['record_id'],
            'issue_number': row['issue_number'],
            'data': normalize_event(json.loads(row['data'])),
            'remote_hash': row['remote_hash'],
            'remote_data': normalize_event(json.loads(row['remote_data'])) if row['remote_data'] else None,
            'dirty': bool(row['dirty']),
            'updated_at': row['updated_at'],
        })
    return sorted(rows, key=lambda r: (r['updated_at'], r['uid']))


def snapshot(conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or _connect()
    try:
        _require_seeded(conn)
        rev = current_rev(conn)
        return {
            'issues': (issue_rows(conn), rev),
            'events': (event_rows(conn), rev),
        }
    finally:
        if own:
            conn.close()


def write_issue(fields, versions, apply, number=None, create=False):
    conn = _connect()
    try:
        _require_seeded(conn)
        target = number or fields.get('工单编号')
        if not target:
            raise ValueError('缺少工单编号')
        row = conn.execute('SELECT * FROM issues WHERE number=?', (target,)).fetchone()
        if create and row is not None:
            raise ValueError('工单编号已存在')
        if not create and row is None:
            raise ValueError('工单不存在：' + target)
        if fields.get('状态') is not None:
            allowed = set(db.STATES) | {'Backlog'}
            if set(fields['状态']) - allowed:
                raise ValueError('无效工单状态')
        record = row['record_id'] if row else None
        plan = dict(table=ISSUES, record=record, fields=fields, versions=versions)
        key = digest(plan)
        if not apply:
            return dict(dry_run=True, plan=plan, preview_key=key)
        if key != apply:
            raise ValueError('预览不匹配或数据已变更，请重新预览')
        now = time.time()
        if row is None:
            record = LOCAL_PREFIX + uuid.uuid4().hex[:12]
            data = normalize_issue(fields)
            conn.execute(
                'INSERT INTO issues(number, record_id, data, remote_hash, remote_data, dirty, updated_at) '
                'VALUES (?, ?, ?, NULL, NULL, 1, ?)',
                (target, record, encode(data), now),
            )
        else:
            data = normalize_issue(json.loads(row['data']))
            for k, v in fields.items():
                if k == '工单编号':
                    continue
                data[k] = v
            data = normalize_issue(data)
            conn.execute(
                'UPDATE issues SET data=?, dirty=1, updated_at=? WHERE number=?',
                (encode(data), now, target),
            )
        bump_rev(conn)
        conn.commit()
        return dict(written=True, result={'local': True, 'number': target}, issue=target, event=None)
    finally:
        conn.close()


def write_event(fields, versions, apply, issue_number):
    conn = _connect()
    try:
        _require_seeded(conn)
        plan = dict(table=EVENTS, record=None, fields=fields, versions=versions)
        key = digest(plan)
        if not apply:
            return dict(dry_run=True, plan=plan, preview_key=key)
        if key != apply:
            raise ValueError('预览不匹配或数据已变更，请重新预览')
        uid = fields.get('来源事件 ID')
        if not uid:
            raise ValueError('事件缺少来源事件 ID')
        if conn.execute('SELECT 1 FROM events WHERE uid=?', (uid,)).fetchone():
            return dict(duplicate=True, event=uid)
        data = normalize_event(fields)
        if not data.get('发生时间'):
            data['发生时间'] = now_text()
        record = LOCAL_PREFIX + uuid.uuid4().hex[:12]
        conn.execute(
            'INSERT INTO events(uid, record_id, issue_number, data, remote_hash, remote_data, dirty, updated_at) '
            'VALUES (?, ?, ?, ?, NULL, NULL, 1, ?)',
            (uid, record, issue_number, encode(data), time.time()),
        )
        bump_rev(conn)
        conn.commit()
        return dict(written=True, result={'local': True}, issue=issue_number, event=uid)
    finally:
        conn.close()


def stats() -> dict:
    conn = _connect()
    try:
        issues = conn.execute('SELECT COUNT(*) AS c FROM issues').fetchone()['c']
        events = conn.execute('SELECT COUNT(*) AS c FROM events').fetchone()['c']
        dirty_issues = conn.execute('SELECT COUNT(*) AS c FROM issues WHERE dirty=1').fetchone()['c']
        dirty_events = conn.execute('SELECT COUNT(*) AS c FROM events WHERE dirty=1').fetchone()['c']
        return {
            'path': str(default_path()),
            'seeded': seeded(conn),
            'issues': issues,
            'events': events,
            'dirty_issues': dirty_issues,
            'dirty_events': dirty_events,
            'rev': current_rev(conn),
            'last_sync_at': _meta(conn, 'last_sync_at'),
        }
    finally:
        conn.close()
