"""Durable, model-directed research agenda for Investor OMO.

This store is deliberately separate from the coin review queue.  Agenda work
may concern a project, trader, method, technology, portfolio, or a missing
historical comparison and therefore has no required network/mint identity.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid

from ..store import write_transaction

MAX_TEXT = 1200
MAX_ITEMS = 32
LEASE_S = 1800.0
_WORD = re.compile(r"\s+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS omo_agenda (
 id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE, question TEXT NOT NULL,
 why_now TEXT NOT NULL, expected_value TEXT NOT NULL, evidence_plan TEXT NOT NULL,
 source TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','claimed','done','failed')),
 created_at REAL NOT NULL, due_at REAL NOT NULL, claimed_at REAL, lease_until REAL,
 owner TEXT, attempts INTEGER NOT NULL DEFAULT 0, outcome TEXT, follow_ups TEXT,
 completed_at REAL
);
CREATE INDEX IF NOT EXISTS omo_agenda_dispatch ON omo_agenda(status,due_at,created_at);
CREATE TABLE IF NOT EXISTS omo_agenda_events (
 id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, at REAL NOT NULL, event TEXT NOT NULL,
 detail TEXT NOT NULL
);
"""


def ensure_schema(conn):
    for statement in SCHEMA.split(';'):
        if statement.strip():
            conn.execute(statement)


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_TEXT:
        raise ValueError('agenda_' + name + '_invalid')
    return value.strip()


def _key(question):
    normalized = _WORD.sub(' ', question.casefold()).strip()
    return hashlib.sha256(normalized.encode()).hexdigest()


def propose(conn, *, question, why_now, expected_value, evidence_plan, source='omo', now, due_at=None):
    """Add one objective idempotently.  The model owns the rationale fields."""
    question, why_now = _text(question, 'question'), _text(why_now, 'why_now')
    expected_value, evidence_plan = _text(expected_value, 'expected_value'), _text(evidence_plan, 'evidence_plan')
    if not isinstance(source, str) or not source.strip() or not isinstance(now, (int, float)):
        raise ValueError('agenda_metadata_invalid')
    ensure_schema(conn)
    key = _key(question)
    row = conn.execute('SELECT id,status FROM omo_agenda WHERE dedupe_key=?', (key,)).fetchone()
    if row:
        return {'id': row[0], 'state': 'existing', 'status': row[1]}
    task_id = uuid.uuid4().hex
    conn.execute('''INSERT INTO omo_agenda
        (id,dedupe_key,question,why_now,expected_value,evidence_plan,source,status,created_at,due_at)
        VALUES(?,?,?,?,?,?,?,'pending',?,?)''',
                 (task_id, key, question, why_now, expected_value, evidence_plan, source, now,
                  now if due_at is None else due_at))
    conn.execute('INSERT INTO omo_agenda_events(task_id,at,event,detail) VALUES(?,?,?,?)',
                 (task_id, now, 'proposed', json.dumps({'source': source}, sort_keys=True)))
    return {'id': task_id, 'state': 'created', 'status': 'pending'}


def claim(conn, *, owner, now, limit=1, lease_s=LEASE_S):
    if not isinstance(owner, str) or not owner or type(limit) is not int or not 0 < limit <= MAX_ITEMS:
        raise ValueError('agenda_claim_invalid')
    ensure_schema(conn)
    with write_transaction(conn):
        rows = conn.execute('''SELECT id FROM omo_agenda WHERE due_at<=? AND
            (status='pending' OR (status='claimed' AND lease_until<=?))
            ORDER BY created_at,id LIMIT ?''', (now, now, limit)).fetchall()
        claimed = []
        for (task_id,) in rows:
            conn.execute('''UPDATE omo_agenda SET status='claimed',claimed_at=?,lease_until=?,owner=?,attempts=attempts+1
                            WHERE id=? AND (status='pending' OR (status='claimed' AND lease_until<=?))''',
                         (now, now + lease_s, owner, task_id, now))
            if conn.execute('SELECT changes()').fetchone()[0]:
                claimed.append(read(conn, task_id))
                conn.execute('INSERT INTO omo_agenda_events(task_id,at,event,detail) VALUES(?,?,?,?)',
                             (task_id, now, 'claimed', json.dumps({'owner': owner})))
        return claimed


def read(conn, task_id):
    ensure_schema(conn)
    row = conn.execute('SELECT id,question,why_now,expected_value,evidence_plan,source,status,attempts,outcome,follow_ups FROM omo_agenda WHERE id=?', (task_id,)).fetchone()
    if row is None:
        return None
    keys = ('id','question','why_now','expected_value','evidence_plan','source','status','attempts','outcome','follow_ups')
    item = dict(zip(keys, row))
    item['follow_ups'] = json.loads(item['follow_ups']) if item['follow_ups'] else []
    return item


def complete(conn, *, task_id, owner, outcome, follow_ups=(), now):
    outcome = _text(outcome, 'outcome')
    if not isinstance(follow_ups, (list, tuple)) or len(follow_ups) > 8 or any(not isinstance(x, str) or not x.strip() for x in follow_ups):
        raise ValueError('agenda_follow_ups_invalid')
    with write_transaction(conn):
        changed = conn.execute('''UPDATE omo_agenda SET status='done',outcome=?,follow_ups=?,completed_at=?,lease_until=NULL
                                  WHERE id=? AND status='claimed' AND owner=?''',
                               (outcome, json.dumps(list(follow_ups)[:8]), now, task_id, owner)).rowcount
        if not changed:
            return {'state': 'lease_lost'}
        conn.execute('INSERT INTO omo_agenda_events(task_id,at,event,detail) VALUES(?,?,?,?)',
                     (task_id, now, 'completed', json.dumps({'follow_ups': list(follow_ups)[:8]})))
    return {'state': 'completed', 'id': task_id}


def reap(conn, *, now):
    ensure_schema(conn)
    with write_transaction(conn):
        changed = conn.execute("UPDATE omo_agenda SET status='pending',owner=NULL,lease_until=NULL WHERE status='claimed' AND lease_until<=?", (now,)).rowcount
    return changed


def register(host):
    """Expose agenda authoring to OMO; it cannot alter execution policy."""
    if host.cfg.get('role') != 'omo_investor':
        return

    def _path(tools):
        from ..desk import paper as P
        path = P.path_of(tools, 'omo_pipeline_db')
        if path is None:
            return None
        return path

    def agenda_propose(tools, question, why_now, expected_value, evidence_plan):
        import sqlite3
        from contextlib import closing
        path = _path(tools)
        if path is None:
            return {'state': 'unknown', 'reason': 'invest_journal_unavailable'}
        with closing(sqlite3.connect(path)) as conn:
            result = propose(conn, question=question, why_now=why_now, expected_value=expected_value,
                             evidence_plan=evidence_plan, source='omo', now=tools.clock())
            conn.commit()
            return result

    def agenda_done(tools, task_id, outcome, follow_ups=()):
        import sqlite3
        from contextlib import closing
        path = _path(tools)
        if path is None:
            return {'state': 'unknown', 'reason': 'invest_journal_unavailable'}
        owner = f'{tools.actor}:{tools.incarnation}'
        with closing(sqlite3.connect(path)) as conn:
            result = complete(conn, task_id=task_id, owner=owner, outcome=outcome,
                              follow_ups=follow_ups, now=tools.clock())
            conn.commit()
            return result

    host.add_tool('omo_agenda_propose', 'Propose one durable research question with a plain-language decision-value rationale.',
                  {key: {'type': 'string', 'minLength': 1, 'maxLength': MAX_TEXT} for key in
                   ('question', 'why_now', 'expected_value', 'evidence_plan')},
                  ['question', 'why_now', 'expected_value', 'evidence_plan'], agenda_propose, group='invest')
    host.add_tool('omo_agenda_done', 'Complete a claimed agenda question only after recording evidence and optional follow-up questions.',
                  {'task_id': {'type': 'string'}, 'outcome': {'type': 'string', 'minLength': 1, 'maxLength': MAX_TEXT},
                   'follow_ups': {'type': 'array', 'maxItems': 8, 'items': {'type': 'string'}}},
                  ['task_id', 'outcome'], agenda_done, group='invest')
