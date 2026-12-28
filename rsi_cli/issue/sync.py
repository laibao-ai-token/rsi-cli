"""Synchronize the local SQLite issue store with Feishu."""
from __future__ import annotations

import fcntl
import json
import time
from contextlib import contextmanager

from . import feishu as db, recall, store

BATCH = 200


@contextmanager
def _lock():
    path = store.default_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / (path.name + '.sync.lock')).open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _batches(items, size=BATCH):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _create_payload(data):
    return {
        key: value
        for key, value in data.items()
        if value is not None and value != '' and value != []
    }


def _created_ids(result, expected):
    ids = result.get('record_id_list')
    if not ids:
        ids = [row.get('record_id') for row in result.get('records') or []]
    if len(ids) != expected or not all(ids):
        raise ValueError('飞书批量创建未返回完整的 record_id_list')
    return ids


def _event_issue_number(fields, remote_numbers, issues):
    for link in fields.get('关联工单') or []:
        linked = link.get('id') if isinstance(link, dict) else link
        if linked in remote_numbers:
            return remote_numbers[linked]
        for issue in issues:
            if issue['record_id'] == linked:
                return issue['number']
    return None


def _pull(conn, remote_issues, remote_events, issues_rev, events_rev):
    """Merge Feishu rows into SQLite. Local dirty rows are never overwritten."""
    conflicts = []
    counts = dict(issues_inserted=0, issues_updated=0, events_inserted=0, events_updated=0)
    issues = store.read_issues(conn)
    by_record = {row['record_id']: row for row in issues}
    by_number = {row['number']: row for row in issues}
    remote_numbers = {}

    for row in remote_issues:
        record_id = row['record_id']
        fields = store.normalize_issue(row)
        remote_hash = db.digest(fields)
        number = fields['工单编号']
        remote_numbers[record_id] = number
        local = by_record.get(record_id) or by_number.get(number)
        if local is None:
            conn.execute(
                'INSERT INTO issues(number, record_id, data, remote_hash, remote_data, dirty, updated_at) '
                'VALUES (?, ?, ?, ?, ?, 0, ?)',
                (number, record_id, store.encode(fields), remote_hash, store.encode(fields), time.time()),
            )
            counts['issues_inserted'] += 1
            continue
        if local['dirty']:
            if remote_hash == local['remote_hash']:
                continue
            if db.digest(local['data']) == remote_hash:
                conn.execute(
                    'UPDATE issues SET record_id=?, data=?, remote_hash=?, remote_data=?, dirty=0, updated_at=? '
                    'WHERE number=?',
                    (record_id, store.encode(fields), remote_hash, store.encode(fields), time.time(), local['number']),
                )
                counts['issues_updated'] += 1
                continue
            conflicts.append({'kind': 'issue', 'number': number, 'reason': 'remote_changed'})
            continue
        if local['remote_hash'] != remote_hash or local['record_id'] != record_id:
            conn.execute(
                'UPDATE issues SET record_id=?, data=?, remote_hash=?, remote_data=?, dirty=0, updated_at=? '
                'WHERE number=?',
                (record_id, store.encode(fields), remote_hash, store.encode(fields), time.time(), local['number']),
            )
            counts['issues_updated'] += 1

    events = store.read_events(conn)
    ev_by_record = {row['record_id']: row for row in events}
    ev_by_source = {
        row['data'].get('来源事件 ID'): row
        for row in events
        if row['data'].get('来源事件 ID')
    }
    for row in remote_events:
        record_id = row['record_id']
        fields = store.normalize_event(row)
        remote_hash = db.digest(fields)
        source = fields.get('来源事件 ID')
        local = ev_by_record.get(record_id) or (ev_by_source.get(source) if source else None)
        if local is None:
            number = _event_issue_number(fields, remote_numbers, issues)
            conn.execute(
                'INSERT INTO events(uid, record_id, issue_number, data, remote_hash, remote_data, dirty, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, 0, ?)',
                (source or record_id, record_id, number, store.encode(fields),
                 remote_hash, store.encode(fields), time.time()),
            )
            counts['events_inserted'] += 1
            continue
        if local['dirty']:
            if remote_hash == local['remote_hash']:
                continue
            if db.digest(local['data']) == remote_hash:
                conn.execute(
                    'UPDATE events SET record_id=?, data=?, remote_hash=?, remote_data=?, dirty=0, updated_at=? '
                    'WHERE uid=?',
                    (record_id, store.encode(fields), remote_hash, store.encode(fields),
                     time.time(), local['uid']),
                )
                counts['events_updated'] += 1
                continue
            conflicts.append({
                'kind': 'event',
                'uid': local['uid'],
                'record_id': record_id,
                'reason': 'remote_changed',
            })
            continue
        if local['remote_hash'] != remote_hash:
            conn.execute(
                'UPDATE events SET record_id=?, data=?, remote_hash=?, remote_data=?, dirty=0, updated_at=? '
                'WHERE uid=?',
                (record_id, store.encode(fields), remote_hash, store.encode(fields),
                 time.time(), local['uid']),
            )
            counts['events_updated'] += 1

    if any(counts.values()):
        store.bump_rev(conn)
    store.set_meta(conn, 'seeded', 1)
    store.set_meta(conn, 'issues_remote_rev', issues_rev)
    store.set_meta(conn, 'events_remote_rev', events_rev)
    store.set_meta(conn, 'last_sync_at', store.now_text())
    counts['conflicts'] = conflicts
    counts['conflict_numbers'] = sorted({c['number'] for c in conflicts if c['kind'] == 'issue'})
    counts['conflict_uids'] = sorted({c['uid'] for c in conflicts if c['kind'] == 'event' and 'uid' in c})
    counts['issues_rev'] = issues_rev
    counts['events_rev'] = events_rev
    return counts


def _rebind_issue_links(conn, old, new):
    for row in conn.execute('SELECT uid, data FROM events WHERE dirty=1').fetchall():
        data = json.loads(row['data'])
        links = data.get('关联工单') or []
        if not any(isinstance(link, dict) and link.get('id') == old for link in links):
            continue
        data['关联工单'] = [
            {'id': new if link.get('id') == old else link.get('id')}
            for link in links
        ]
        conn.execute(
            'UPDATE events SET data=? WHERE uid=?',
            (store.encode(store.normalize_event(data)), row['uid']),
        )


def _rebind_parent(conn, old, new):
    for row in conn.execute('SELECT uid, data FROM events WHERE dirty=1').fetchall():
        data = json.loads(row['data'])
        if data.get('上级评论 ID') == old:
            data['上级评论 ID'] = new
            conn.execute(
                'UPDATE events SET data=? WHERE uid=?',
                (store.encode(store.normalize_event(data)), row['uid']),
            )


def _push(conn, definitions, conflicted_numbers, conflicted_uids):
    result = dict(issues_updated=0, issues_created=0, events_created=0)
    issues = store.read_issues(conn)

    updates = []
    for issue in issues:
        if not issue['dirty'] or issue['number'] in conflicted_numbers:
            continue
        if issue['record_id'].startswith(store.LOCAL_PREFIX):
            continue
        remote = issue['remote_data'] or {}
        diff = {k: v for k, v in issue['data'].items() if v != remote.get(k)}
        if not diff:
            conn.execute('UPDATE issues SET dirty=0, updated_at=? WHERE number=?', (time.time(), issue['number']))
            continue
        updates.append((issue, diff))

    for chunk in _batches(updates):
        body = {}
        for issue, diff in chunk:
            db.validate_fields(db.ISSUES, diff, definitions[db.ISSUES])
            body[issue['record_id']] = diff
        data = db.call(db.ISSUES, '+record-batch-update',
                       '--json', json.dumps({'update_records': body}, ensure_ascii=False))
        if data.get('ignored_fields'):
            raise ValueError('飞书忽略了部分字段，请核对表结构')
        for issue, diff in chunk:
            merged = store.normalize_issue(dict(issue['remote_data'] or {}, **diff))
            conn.execute(
                'UPDATE issues SET remote_data=?, remote_hash=?, dirty=0, updated_at=? WHERE number=?',
                (store.encode(merged), db.digest(merged), time.time(), issue['number']),
            )
        conn.commit()
        result['issues_updated'] += len(chunk)

    fresh = [
        issue for issue in store.read_issues(conn)
        if issue['dirty']
        and issue['record_id'].startswith(store.LOCAL_PREFIX)
        and issue['number'] not in conflicted_numbers
    ]
    for chunk in _batches(fresh):
        payloads = []
        for issue in chunk:
            payload = _create_payload(issue['data'])
            db.validate_fields(db.ISSUES, payload, definitions[db.ISSUES])
            payloads.append(payload)
        data = db.call(db.ISSUES, '+record-batch-create',
                       '--json', json.dumps({'create_records': payloads}, ensure_ascii=False))
        record_ids = _created_ids(data, len(chunk))
        for issue, record_id in zip(chunk, record_ids):
            snapshot = store.normalize_issue(issue['data'])
            conn.execute(
                'UPDATE issues SET record_id=?, remote_data=?, remote_hash=?, dirty=0, updated_at=? WHERE number=?',
                (record_id, store.encode(snapshot), db.digest(snapshot), time.time(), issue['number']),
            )
            _rebind_issue_links(conn, issue['record_id'], record_id)
        conn.commit()
        result['issues_created'] += len(chunk)

    while True:
        issues = {issue['number']: issue for issue in store.read_issues(conn)}
        ready = []
        for event in store.read_events(conn):
            if not event['dirty'] or event['uid'] in conflicted_uids:
                continue
            issue = issues.get(event['issue_number'])
            if not issue or not issue['record_id'] or issue['record_id'].startswith(store.LOCAL_PREFIX):
                continue
            parent = event['data'].get('上级评论 ID')
            if parent and parent.startswith(store.LOCAL_PREFIX):
                continue
            data = dict(event['data'])
            data['关联工单'] = [{'id': issue['record_id']}]
            ready.append((event, store.normalize_event(data)))
        if not ready:
            break
        for chunk in _batches(ready):
            payloads = []
            for event, data in chunk:
                payload = _create_payload(data)
                db.validate_fields(db.EVENTS, payload, definitions[db.EVENTS])
                payloads.append(payload)
            response = db.call(db.EVENTS, '+record-batch-create',
                               '--json', json.dumps({'create_records': payloads}, ensure_ascii=False))
            record_ids = _created_ids(response, len(chunk))
            for (event, data), record_id in zip(chunk, record_ids):
                conn.execute(
                    'UPDATE events SET record_id=?, data=?, remote_data=?, remote_hash=?, dirty=0, updated_at=? '
                    'WHERE uid=?',
                    (record_id, store.encode(data), store.encode(data), db.digest(data),
                     time.time(), event['uid']),
                )
                _rebind_parent(conn, event['record_id'], record_id)
            conn.commit()
            result['events_created'] += len(chunk)

    remaining = [
        event for event in store.read_events(conn)
        if event['dirty'] and event['uid'] not in conflicted_uids
    ]
    result['events_pending'] = len(remaining)
    return result


def _pending(conn):
    issues = conn.execute('SELECT COUNT(*) AS c FROM issues WHERE dirty=1').fetchone()['c']
    events = conn.execute('SELECT COUNT(*) AS c FROM events WHERE dirty=1').fetchone()['c']
    return {'dirty_issues': issues, 'dirty_events': events}


def _save_report(report):
    path = store.default_path().with_suffix('.sync.json')
    try:
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        pass


def once(direction='both'):
    if direction not in ('both', 'pull', 'push'):
        raise ValueError('direction 只能是 both、pull 或 push')
    with _lock():
        conn = store.connect()
        try:
            definitions = {
                db.ISSUES: db.schema(db.ISSUES),
                db.EVENTS: db.schema(db.EVENTS),
            }
            remote_issues, issues_rev = recall.feishu(db.ISSUES, db.FIELDS[db.ISSUES], raw=True)
            remote_events, events_rev = recall.feishu(db.EVENTS, db.FIELDS[db.EVENTS], raw=True)
            pull = _pull(conn, remote_issues, remote_events, issues_rev, events_rev)
            conn.commit()
            report = {'ok': True, 'direction': direction, 'pull': pull}
            if direction == 'pull':
                report['conflicts'] = pull['conflicts']
            else:
                try:
                    push = _push(conn, definitions, set(pull['conflict_numbers']), set(pull['conflict_uids']))
                    report['push'] = push
                except Exception as exc:
                    conn.rollback()
                    report.update({'ok': False, 'error': str(exc)})
                    try:
                        remote_issues, issues_rev = recall.feishu(db.ISSUES, db.FIELDS[db.ISSUES], raw=True)
                        remote_events, events_rev = recall.feishu(db.EVENTS, db.FIELDS[db.EVENTS], raw=True)
                        report['recovery'] = _pull(conn, remote_issues, remote_events, issues_rev, events_rev)
                        conn.commit()
                    except Exception as inner:
                        report['recovery_error'] = str(inner)
                    report['local'] = store.stats()
                    _save_report(report)
                    return report
                try:
                    remote_issues, issues_rev = recall.feishu(db.ISSUES, db.FIELDS[db.ISSUES], raw=True)
                    remote_events, events_rev = recall.feishu(db.EVENTS, db.FIELDS[db.EVENTS], raw=True)
                    verify = _pull(conn, remote_issues, remote_events, issues_rev, events_rev)
                    conn.commit()
                    report['verify'] = verify
                    report['conflicts'] = verify['conflicts']
                except Exception as exc:
                    report['verify_error'] = str(exc)
                    report['conflicts'] = pull['conflicts']
            report['pending'] = _pending(conn)
            report['local'] = store.stats()
            _save_report(report)
            return report
        finally:
            conn.close()
