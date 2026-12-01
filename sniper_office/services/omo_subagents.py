"""Durable, primary-OMO-owned temporary research instances.

This is an orchestration ledger, not a second seat roster.  A child may read
scoped context and produce findings; it never receives execution authority.
The model/host runner can claim queued records and report results later.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from ..store import write_transaction

MAX_TEXT = 4000
MAX_CONTEXT = 64
LEASE_S = 1800.0
FINDING_KEYS = ('observations','verified_facts','source_claims','inferences','speculation','contradictions','unknowns','evidence_refs')
STATES = "('queued','running','paused','completed','failed','terminated','unknown')"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS omo_subagents (
 id TEXT PRIMARY KEY, parent TEXT NOT NULL, objective TEXT NOT NULL,
 context_json TEXT NOT NULL, independent INTEGER NOT NULL, permissions_json TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN {STATES}), created_at REAL NOT NULL,
 updated_at REAL NOT NULL, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0,
 result_json TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS omo_subagents_parent_state ON omo_subagents(parent,state,updated_at);
CREATE TABLE IF NOT EXISTS omo_subagent_events (
 id INTEGER PRIMARY KEY, child_id TEXT NOT NULL, at REAL NOT NULL,
 event TEXT NOT NULL, detail_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS omo_subagent_reviews (
 child_id TEXT PRIMARY KEY, parent TEXT NOT NULL, decision TEXT NOT NULL,
 reviewed_at REAL NOT NULL, receipt_json TEXT NOT NULL
);
"""


def ensure_schema(conn):
    for statement in SCHEMA.split(';'):
        if statement.strip():
            conn.execute(statement)


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_TEXT:
        raise ValueError('subagent_' + field + '_invalid')
    return value.strip()


def _event(conn, child_id, at, event, detail):
    conn.execute('INSERT INTO omo_subagent_events(child_id,at,event,detail_json) VALUES(?,?,?,?)',
                 (child_id, at, event, json.dumps(detail, sort_keys=True)))


def create(conn, *, parent, objective, context=(), independent=False, permissions=(), now):
    parent = _text(parent, 'parent'); objective = _text(objective, 'objective')
    if not isinstance(context, (list, tuple)) or len(context) > MAX_CONTEXT:
        raise ValueError('subagent_context_invalid')
    if not all(isinstance(x, dict) and set(x) <= {'kind','ref','summary'} for x in context):
        raise ValueError('subagent_context_invalid')
    if not isinstance(permissions, (list, tuple)) or not all(isinstance(x, str) for x in permissions):
        raise ValueError('subagent_permissions_invalid')
    # Execution, policy, credentials and infrastructure are never child permissions.
    forbidden = {'execute_orders','sign','write_config','read_credentials','admin'}
    if forbidden.intersection(permissions):
        raise ValueError('subagent_permission_forbidden')
    ensure_schema(conn)
    child_id = uuid.uuid4().hex
    with write_transaction(conn):
        conn.execute('''INSERT INTO omo_subagents
            (id,parent,objective,context_json,independent,permissions_json,state,created_at,updated_at)
            VALUES(?,?,?,?,?,?,'queued',?,?)''',
                     (child_id, parent, objective, json.dumps(list(context), sort_keys=True),
                      int(independent is True), json.dumps(sorted(set(permissions))), now, now))
        _event(conn, child_id, now, 'created', {'parent': parent, 'independent': independent is True})
    return read(conn, child_id)


def read(conn, child_id):
    ensure_schema(conn)
    row = conn.execute('''SELECT id,parent,objective,context_json,independent,permissions_json,state,
                          created_at,updated_at,lease_until,attempts,result_json,error
                          FROM omo_subagents WHERE id=?''', (child_id,)).fetchone()
    if row is None:
        return None
    keys = ('id','parent','objective','context','independent','permissions','state','created_at',
            'updated_at','lease_until','attempts','result','error')
    doc = dict(zip(keys, row))
    doc['independent'] = bool(doc['independent'])
    for key in ('context','permissions','result'):
        doc[key] = json.loads(doc[key]) if doc[key] else ([] if key != 'result' else None)
    return doc


def claim(conn, *, worker, now, limit=1, lease_s=LEASE_S):
    if not isinstance(worker, str) or not worker or type(limit) is not int or not 0 < limit <= 8:
        raise ValueError('subagent_claim_invalid')
    ensure_schema(conn); claimed = []
    with write_transaction(conn):
        rows = conn.execute('''SELECT id FROM omo_subagents WHERE state='queued' OR
            (state='running' AND lease_until<=?) ORDER BY created_at,id LIMIT ?''', (now, limit)).fetchall()
        for (child_id,) in rows:
            conn.execute('''UPDATE omo_subagents SET state='running',lease_until=?,updated_at=?,attempts=attempts+1
                            WHERE id=? AND (state='queued' OR (state='running' AND lease_until<=?))''',
                         (now + lease_s, now, child_id, now))
            if conn.execute('SELECT changes()').fetchone()[0]:
                _event(conn, child_id, now, 'claimed', {'worker': worker})
                claimed.append(read(conn, child_id))
    return claimed


def finish(conn, *, child_id, worker, result=None, error=None, now):
    if result is not None and not isinstance(result, dict):
        raise ValueError('subagent_result_invalid')
    if result is not None and set(result) != set(FINDING_KEYS):
        raise ValueError('subagent_finding_shape_invalid')
    state = 'failed' if error else 'completed'
    with write_transaction(conn):
        changed = conn.execute('''UPDATE omo_subagents SET state=?,result_json=?,error=?,lease_until=NULL,updated_at=?
                                  WHERE id=? AND state='running' ''',
                               (state, json.dumps(result, sort_keys=True) if result is not None else None,
                                _text(error, 'error') if error else None, now, child_id)).rowcount
        if not changed:
            return {'state': 'lease_lost'}
        _event(conn, child_id, now, state, {'worker': worker})
    return {'state': state, 'id': child_id}


def accept(conn, *, child_id, parent, decision, now, receipt=None):
    if decision not in ('accepted', 'rejected', 'superseded'):
        raise ValueError('subagent_review_invalid')
    item = read(conn, child_id)
    if item is None or item['parent'] != parent:
        return {'state': 'not_found'}
    if item['state'] != 'completed' or item['result'] is None:
        return {'state': 'result_not_ready'}
    ensure_schema(conn)
    with write_transaction(conn):
        if conn.execute('SELECT 1 FROM omo_subagent_reviews WHERE child_id=?', (child_id,)).fetchone():
            return {'state': 'already_reviewed'}
        proof = dict(child_id=child_id, parent=parent, evidence_refs=item['result']['evidence_refs'], at=now)
        if receipt is not None:
            proof['receipt'] = receipt
        conn.execute('INSERT INTO omo_subagent_reviews VALUES(?,?,?,?,?)',
                     (child_id, parent, decision, now, json.dumps(proof, sort_keys=True)))
        _event(conn, child_id, now, 'reviewed', {'decision': decision, 'evidence_refs': item['result']['evidence_refs']})
    return {'state': decision, 'id': child_id, 'receipt': proof}


def reconcile(conn, *, now, live_ids=(), completed_ids=()):
    """Recover host state conservatively; a launched-but-unproven child becomes unknown, never queued again."""
    ensure_schema(conn); live_ids, completed_ids = set(live_ids), set(completed_ids); out = []
    with write_transaction(conn):
        rows = conn.execute("SELECT id,state FROM omo_subagents WHERE state IN ('queued','running')").fetchall()
        for child_id, state in rows:
            if child_id in live_ids:
                out.append({'id': child_id, 'state': 'running'}); continue
            if child_id in completed_ids:
                out.append({'id': child_id, 'state': 'completed'}); continue
            if state == 'queued':
                out.append({'id': child_id, 'state': 'queued'}); continue
            conn.execute("UPDATE omo_subagents SET state='unknown',lease_until=NULL,updated_at=? WHERE id=? AND state='running'", (now, child_id))
            _event(conn, child_id, now, 'reconciled_unknown', {'reason': 'execution_not_proven'})
            out.append({'id': child_id, 'state': 'unknown'})
    return out


def child_request(item):
    """Serialize only the child contract; no parent transcript or secret-bearing config."""
    return {
        'child_id': item['id'], 'parent': item['parent'], 'objective': item['objective'],
        'context': item['context'], 'permissions': item['permissions'],
        'independent': item['independent'], 'tool_groups': ['research', 'browser'],
    }


def launch_claimed(conn, *, worker, now, state_dir, argv, run, browser=None, request_fields=None):
    """Launch one claimed child using an injected host runner.

    Production passes the existing `run_child` plus an argv assembled with
    `seat_sandbox.unit_args`/`harness_args`; tests pass a fixture runner. The
    function persists the request before launch and never converts transport
    failure into a completed finding.
    """
    claimed = claim(conn, worker=worker, now=now, limit=1)
    if not claimed:
        return {'state': 'empty'}
    item = claimed[0]
    root = Path(state_dir); root.mkdir(parents=True, exist_ok=True)
    request = child_request(item)
    if request_fields:
        request.update({key: value for key, value in request_fields.items()
                        if key not in {'child_id', 'parent', 'permissions', 'tool_groups'}})
    request_path = root / (item['id'] + '.request.json')
    request_path.write_text(json.dumps(request, sort_keys=True))
    def release_tab():
        if browser is not None:
            releaser = getattr(browser, 'release_child_tab', None)
            if releaser is not None:
                releaser(item['id'])
    try:
        if browser is not None:
            opener = getattr(browser, 'open_child_tab', None)
            if opener is not None:
                opener(item['id'], item['parent'], item['objective'])
            else:
                browser.open_or_reuse('omo-child-' + item['id'], item['objective'], item['id'])
        done = run(argv, input_bytes=(json.dumps(request) + '\n').encode())
        if not isinstance(done, dict) or done.get('outcome') != 'success':
            with write_transaction(conn):
                conn.execute("UPDATE omo_subagents SET state='failed',error=?,lease_until=NULL,updated_at=? WHERE id=? AND state='running'", (str((done or {}).get('outcome', 'launch_failed')), now, item['id']))
            release_tab()
            return {'state': 'failed', 'id': item['id']}
        raw = done.get('stdout', '').splitlines()[-1]
        reply = json.loads(raw)
        if not isinstance(reply, dict) or reply.get('reason'):
            with write_transaction(conn):
                conn.execute("UPDATE omo_subagents SET state='failed',error=?,lease_until=NULL,updated_at=? WHERE id=? AND state='running'", (str(reply.get('reason', 'child_result_invalid')), now, item['id']))
            release_tab()
            return {'state': 'failed', 'id': item['id']}
        result = finish(conn, child_id=item['id'], worker=worker, result=reply.get('findings'), now=now)
        if result.get('state') in ('completed', 'failed'):
            release_tab()
        return result
    except (OSError, ValueError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        with write_transaction(conn):
            conn.execute("UPDATE omo_subagents SET state='unknown',error=?,lease_until=NULL,updated_at=? WHERE id=? AND state='running'", (type(exc).__name__, now, item['id']))
            _event(conn, item['id'], now, 'launch_unknown', {'error': type(exc).__name__})
        release_tab()
        return {'state': 'unknown', 'id': item['id']}


def transition(conn, *, child_id, state, now):
    if state not in ('paused','terminated'):
        raise ValueError('subagent_transition_invalid')
    with write_transaction(conn):
        changed = conn.execute("UPDATE omo_subagents SET state=?,lease_until=NULL,updated_at=? WHERE id=? AND state IN ('queued','running','paused')", (state, now, child_id)).rowcount
        if not changed: return {'state': 'not_active'}
        _event(conn, child_id, now, state, {})
    return {'state': state, 'id': child_id}


def register(host):
    if host.cfg.get('role') != 'omo_investor':
        return
    def path(tools):
        from ..desk import paper as P
        return P.path_of(tools, 'omo_pipeline_db')
    def invoke(tools, fn):
        import sqlite3
        from contextlib import closing
        db = path(tools)
        if db is None: return {'state':'unknown','reason':'invest_journal_unavailable'}
        with closing(sqlite3.connect(db)) as conn:
            value = fn(conn); conn.commit(); return value
    def spawn(tools, objective, context=(), independent=False, permissions=()):
        return invoke(tools, lambda c: create(c, parent=f'{tools.actor}:{tools.incarnation}', objective=objective, context=context, independent=independent, permissions=permissions, now=tools.clock()))
    def status(tools, child_id): return invoke(tools, lambda c: read(c, child_id) or {'state':'unknown','reason':'subagent_not_found'})
    def stop(tools, child_id, action='pause'):
        return invoke(tools, lambda c: transition(c, child_id=child_id, state='paused' if action == 'pause' else 'terminated', now=tools.clock()))
    host.add_tool('omo_subagent_spawn','Create a temporary research instance owned by primary OMO; research only.', {'objective':{'type':'string','maxLength':MAX_TEXT},'context':{'type':'array','maxItems':MAX_CONTEXT},'independent':{'type':'boolean'},'permissions':{'type':'array','items':{'type':'string'}}}, ['objective'], spawn, group='invest')
    host.add_tool('omo_subagent_status','Read one child lifecycle record and findings.', {'child_id':{'type':'string'}}, ['child_id'], status, group='invest')
    host.add_tool('omo_subagent_stop','Pause or terminate a temporary child.', {'child_id':{'type':'string'},'action':{'type':'string','enum':['pause','terminate']}}, ['child_id'], stop, group='invest')
