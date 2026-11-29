"""Durable, exact-scope authorization for the Investor Omo paper book."""

from contextlib import contextmanager
import hashlib
import json
import math
import sqlite3
import uuid

from ..desk import chains
from ..store import canonical_json, write_transaction


INVEST_BOOK = 'omo-invest'
EXPIRY_GRACE_S = 30
TRANSITIONS = {
    'buy': {'reserved': {'queued', 'expired', 'refused'}, 'queued': {'filled', 'censored', 'refused'}},
    'sell': {'reserved': {'queued', 'expired', 'refused'}, 'queued': {'accepted', 'refused'}, 'accepted': {'closed'}},
}
_ORDER_KINDS = {'buy': 'order', 'sell': 'exit'}
_ACTIVE = ('reserved', 'queued', 'accepted')
_STRATEGIES = ('trade', 'investment')
_SCOPE = ('actor_id', 'epoch_id', 'incarnation', 'book_id', 'network', 'mint', 'pool', 'order_id', 'position')
_POSITION_FIELDS = ('network', 'mint', 'pool', 'filled_at')
_DECISION_FIELDS = ('decision_id', 'idempotency_key', 'digest', 'op', *_SCOPE, 'thesis_seq', 'strategy',
                    'basis', 'ticket_id', 'created_at', 'expires_at')
_LATEST = '''SELECT d.*,s.seq,s.state,s.request_id,s.at,s.note
             FROM invest_decisions d
             JOIN invest_decision_states s ON s.decision_id=d.decision_id AND s.seq=(
                 SELECT max(seq) FROM invest_decision_states WHERE decision_id=d.decision_id)'''
_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS invest_decisions(
        decision_id TEXT PRIMARY KEY NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, digest TEXT NOT NULL,
        op TEXT NOT NULL CHECK(op IN ('buy','sell')), actor_id TEXT NOT NULL, epoch_id TEXT NOT NULL,
        incarnation INTEGER NOT NULL, book_id TEXT NOT NULL, network TEXT NOT NULL, mint TEXT NOT NULL,
        pool TEXT NOT NULL, order_id TEXT, position TEXT, thesis_seq INTEGER NOT NULL, strategy TEXT NOT NULL,
        basis TEXT, ticket_id TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL,
        UNIQUE(network,mint,thesis_seq,op))''',
    '''CREATE TABLE IF NOT EXISTS invest_decision_states(
        decision_id TEXT NOT NULL REFERENCES invest_decisions(decision_id), seq INTEGER NOT NULL,
        state TEXT NOT NULL, request_id TEXT, at REAL NOT NULL,note TEXT, PRIMARY KEY(decision_id,seq))''',
    '''CREATE TABLE IF NOT EXISTS invest_position_basis(
        order_id TEXT NOT NULL, seq INTEGER NOT NULL, at REAL NOT NULL, strategy TEXT NOT NULL,
        material_supporting_claims TEXT NOT NULL, bull_at TEXT NOT NULL, thesis_seq INTEGER NOT NULL,
        reason TEXT NOT NULL, PRIMARY KEY(order_id,seq))''',
    "CREATE INDEX IF NOT EXISTS invest_sells_by_order ON invest_decisions(order_id) WHERE op='sell'",
    "CREATE UNIQUE INDEX IF NOT EXISTS invest_queued_request ON invest_decision_states(request_id) WHERE state='queued'",
)
_IMMUTABLE = {
    'invest_decisions': '''decision_id=NEW.decision_id OR idempotency_key=NEW.idempotency_key OR
        (network=NEW.network AND mint=NEW.mint AND thesis_seq=NEW.thesis_seq AND op=NEW.op)''',
    'invest_decision_states': '''(decision_id=NEW.decision_id AND seq=NEW.seq) OR
        (NEW.state='queued' AND state='queued' AND request_id=NEW.request_id)''',
    'invest_position_basis': 'order_id=NEW.order_id AND seq=NEW.seq',
}


def _install(conn):
    for ddl in _SCHEMA:
        conn.execute(ddl)
    for table, match in _IMMUTABLE.items():
        for operation in ('UPDATE', 'DELETE'):
            conn.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()} BEFORE {operation} ON {table}
                BEGIN SELECT RAISE(ABORT,'append_only'); END''')
        conn.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table}
            WHEN EXISTS(SELECT 1 FROM {table} WHERE {match}) BEGIN SELECT RAISE(ABORT,'append_only'); END''')


def _installed(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invest_decisions'").fetchone() is not None


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and bool(value.strip())


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _address(value):
    return value.lower() if isinstance(value, str) and chains.EVM_ADDRESS.fullmatch(value) else value


def _position(value):
    if not isinstance(value, dict) or set(value) != set(_POSITION_FIELDS):
        return None
    at = value['filled_at']
    if not (_number(at) and at > 0 and chains.valid_chain(value['network'])
            and chains.valid_address(value['mint']) and chains.valid_address(value['pool'])):
        return None
    return dict(network=value['network'], mint=_address(value['mint']), pool=_address(value['pool']), filled_at=float(at))


def _scope(fields):
    return dict({key: fields.get(key) for key in _SCOPE}, mint=_address(fields.get('mint')),
                pool=_address(fields.get('pool')), position=_position(fields.get('position')))


def digest(op, **fields):
    """Hash the frozen decision and Office incarnation, independently of ticket retry reads."""
    preimage = dict(op=op, **_scope(fields), thesis_seq=fields.get('thesis_seq'), strategy=fields.get('strategy'))
    return hashlib.sha256(canonical_json(preimage)).hexdigest()


def _basis(op, fields):
    if op == 'sell':
        return None
    basis = fields.get('basis')
    if not isinstance(basis, dict):
        raise ValueError('decision_basis_invalid')
    claims, bull = basis.get('material_supporting_claims'), basis.get('bull_at')
    if (not isinstance(claims, list) or not claims or not all(map(_text, claims))
            or not isinstance(bull, dict)
            or basis.get('strategy', fields['strategy']) != fields['strategy']
            or basis.get('thesis_seq', fields['thesis_seq']) != fields['thesis_seq']):
        raise ValueError('decision_basis_invalid')
    return dict(material_supporting_claims=claims, bull_at=bull, strategy=fields['strategy'],
                thesis_seq=fields['thesis_seq'])


def _refused(reason):
    return dict(state='refused', reason=reason)


def _decoded(row):
    if row is None:
        return None
    scope = dict(zip(_DECISION_FIELDS, row))
    for key in ('position', 'basis'):
        if scope[key] is not None:
            scope[key] = json.loads(scope[key])
    seq, state, request_id, at, note = row[len(_DECISION_FIELDS):]
    return dict(state=state, decision_id=scope['decision_id'], request_id=request_id, decision=scope,
                seq=seq, at=at, note=note)


def get(conn, decision_id):
    """Return a decision and its latest journal state."""
    if _installed(conn):
        return _decoded(conn.execute(_LATEST + ' WHERE d.decision_id=?', (decision_id,)).fetchone())
    return None


def by_key(conn, idempotency_key):
    if _installed(conn):
        return _decoded(conn.execute(_LATEST + ' WHERE d.idempotency_key=?', (idempotency_key,)).fetchone())
    return None


def revision_decided(conn, *, thesis_seq, network=None, mint=None, order_id=None):
    """Check an exact earlier action before obtaining new evidence."""
    if not _installed(conn):
        return False
    if order_id is not None:
        cursor = conn.execute("SELECT 1 FROM invest_decisions WHERE op='sell' AND order_id=? AND thesis_seq=?",
                              (order_id, thesis_seq))
    else:
        cursor = conn.execute("SELECT 1 FROM invest_decisions WHERE op='buy' AND network=? AND mint=? AND thesis_seq=?",
                              (network, _address(mint), thesis_seq))
    return cursor.fetchone() is not None


def active_decisions(conn, *, actor_id, book_id, limit=50):
    if not _installed(conn):
        return []
    rows = conn.execute(_LATEST + ''' WHERE d.actor_id=? AND d.book_id=? AND s.state IN (?,?,?)
        ORDER BY d.created_at DESC,d.decision_id DESC LIMIT ?''', (actor_id, book_id, *_ACTIVE, limit))
    return [_decoded(row) for row in rows]


def _json(value):
    return canonical_json(value).decode('utf-8') if value is not None else None


def reserve(conn, *, idempotency_key, op, now, ttl_s=60., recheck, **fields):
    """Reserve a decision and check its current thesis under the journal write lock."""
    if op not in ('buy', 'sell') or not _text(idempotency_key) or not _number(now) or not _number(ttl_s) or ttl_s <= 0:
        return _refused('decision_invalid')
    now, expires_at = float(now), float(now) + float(ttl_s)
    if not _number(expires_at) or expires_at <= now:
        return _refused('decision_invalid')
    scope = _scope(fields)
    incarnation, thesis_seq, strategy = scope['incarnation'], fields.get('thesis_seq'), fields.get('strategy')
    position, order_id = scope['position'], scope['order_id']
    ticket_id = fields.get('ticket_id')
    if (scope['book_id'] != INVEST_BOOK or not all(map(_text, (scope['actor_id'], scope['epoch_id'])))
            or not chains.valid_chain(scope['network']) or not chains.valid_address(scope['mint'])
            or not chains.valid_address(scope['pool']) or type(incarnation) is not int or incarnation < 1
            or type(thesis_seq) is not int or thesis_seq < 1 or strategy not in _STRATEGIES):
        return _refused('decision_invalid')
    if op == 'buy':
        if order_id is not None or fields.get('position') is not None:
            return _refused('decision_invalid')
    elif (ticket_id is not None or not _text(order_id) or position is None
          or any(position[key] != scope[key] for key in ('network', 'mint', 'pool'))):
        return _refused('decision_invalid')
    preimage = digest(op, **fields)
    with write_transaction(conn):
        _install(conn)
        existing = by_key(conn, idempotency_key)
        if existing is not None:
            return existing if existing['decision']['digest'] == preimage else _refused('idempotency_key_reused')
        if op == 'buy' and not _text(ticket_id):
            return _refused('decision_invalid')
        try:
            basis = _json(_basis(op, fields))
        except (TypeError, ValueError, RecursionError, OverflowError):
            return _refused('decision_basis_invalid')
        network, mint = scope['network'], scope['mint']
        if conn.execute('SELECT 1 FROM invest_decisions WHERE network=? AND mint=? AND thesis_seq=? AND op=?',
                        (network, mint, thesis_seq, op)).fetchone():
            return _refused('decision_exists')
        veto = recheck(conn, now)
        if veto is not None:
            return _refused(veto if _text(veto) else 'decision_recheck_invalid')
        if op == 'buy':
            row = conn.execute(_LATEST + " WHERE d.op='buy' AND d.network=? AND d.mint=? AND s.state IN ('reserved','queued')",
                               (network, mint)).fetchone()
            if row:
                pending = _decoded(row)
                overdue = pending['state'] == 'reserved' and now > pending['decision']['expires_at'] + EXPIRY_GRACE_S
                return _refused('buy_reconcile_required' if overdue else 'buy_pending')
        else:
            prior = conn.execute(_LATEST + " WHERE d.op='sell' AND d.order_id=? AND s.state NOT IN ('expired','refused')",
                                 (order_id,)).fetchone()
            if prior:
                pending = _decoded(prior)
                if pending['state'] == 'closed':
                    return _refused('position_not_open')
                overdue = pending['state'] == 'reserved' and now > pending['decision']['expires_at'] + EXPIRY_GRACE_S
                return _refused('sell_reconcile_required' if overdue else 'sell_pending')
            # A sell after documented refusal or expiry still needs a new revision.
            if conn.execute("SELECT 1 FROM invest_decisions WHERE op='sell' AND order_id=? AND thesis_seq>=?",
                            (order_id, thesis_seq)).fetchone():
                return _refused('decision_exists')
        decision_id = uuid.uuid4().hex
        bound = tuple(scope[key] if key != 'position' else _json(fields.get('position')) for key in _SCOPE)
        conn.execute('INSERT INTO invest_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (decision_id, idempotency_key, preimage, op, *bound, thesis_seq, strategy, basis, ticket_id,
                      now, expires_at))
        conn.execute("INSERT INTO invest_decision_states VALUES(?,1,'reserved',NULL,?,NULL)", (decision_id, now))
        return get(conn, decision_id)


def _advance(conn, entry, from_state, to_state, *, request_id, now, note):
    op = entry['decision']['op']
    if to_state not in TRANSITIONS[op].get(from_state, ()):
        raise ValueError('decision_transition_invalid')
    if entry['state'] != from_state:
        return False
    stored = entry['request_id']
    if to_state == 'queued':
        if not _text(request_id):
            raise ValueError('decision_request_missing')
        stored = request_id
    elif request_id is not None and stored != request_id:
        raise ValueError('decision_request_changed')
    if not _number(now) or now < entry['at']:
        raise ValueError('decision_clock_regressed')
    conn.execute('INSERT INTO invest_decision_states VALUES(?,?,?,?,?,?)',
                 (entry['decision_id'], entry['seq'] + 1, to_state, stored, float(now), note))
    return True


def advance(conn, decision_id, from_state, to_state, *, request_id=None, now, note=None):
    """Append the next legal state if the caller still holds the expected state."""
    if (from_state, to_state) == ('reserved', 'refused'):
        raise ValueError('decision_office_proof_required')
    with write_transaction(conn):
        entry = get(conn, decision_id)
        return bool(entry and _advance(conn, entry, from_state, to_state, request_id=request_id, now=now, note=note))


def check(conn, decision_id, *, kind, actor_id, epoch_id, incarnation, book_id, network, mint, pool, ticket_id,
          order_id, position, now):
    """Check the exact Office queue request while its caller holds the journal lock."""
    entry = get(conn, decision_id)
    if entry is None:
        return 'invest_authorization_unknown'
    decision = entry['decision']
    if entry['state'] != 'reserved':
        return 'invest_authorization_spent'
    if not _number(now) or not decision['created_at'] <= now < decision['expires_at']:
        return 'invest_authorization_expired'
    actual = _scope(dict(actor_id=actor_id, epoch_id=epoch_id, incarnation=incarnation, book_id=book_id,
                         network=network, mint=mint, pool=pool, order_id=order_id, position=position))
    if (type(incarnation) is not int or actual != _scope(decision) or ticket_id != decision['ticket_id']
            or kind != _ORDER_KINDS[decision['op']] or (decision['op'] == 'buy' and position is not None)):
        return 'invest_authorization_mismatch'
    return None


def _basis_row(row):
    fields = ('order_id', 'seq', 'at', 'strategy', 'material_supporting_claims', 'bull_at', 'thesis_seq', 'reason')
    result = dict(zip(fields, row))
    for key in ('material_supporting_claims', 'bull_at'):
        result[key] = json.loads(result[key])
    return result


def position_basis(conn, order_id, *, seq=None):
    if not _installed(conn):
        return None
    if seq is None:
        row = conn.execute('SELECT * FROM invest_position_basis WHERE order_id=? ORDER BY seq DESC LIMIT 1',
                           (order_id,)).fetchone()
    else:
        row = conn.execute('SELECT * FROM invest_position_basis WHERE order_id=? AND seq=?', (order_id, seq)).fetchone()
    return _basis_row(row) if row is not None else None


def position_basis_history(conn, order_id):
    if not _installed(conn):
        return []
    return [_basis_row(row) for row in conn.execute(
        'SELECT * FROM invest_position_basis WHERE order_id=? ORDER BY seq', (order_id,))]


@contextmanager
def _snapshot(conn):
    if conn.in_transaction:
        raise sqlite3.OperationalError('upstream_snapshot_already_open')
    conn.execute('BEGIN')
    try:
        yield
    finally:
        conn.rollback()


def _office_rows(conn, decision_id):
    fields = ('request_id', 'kind', 'epoch_id', 'actor_id', 'incarnation', 'ticket_id',
              'network_id', 'mint', 'pool', 'order_id', 'detail_json')
    rows = conn.execute(f'''SELECT {','.join(fields)} FROM desk_paper_requests
        WHERE json_extract(CASE WHEN json_valid(detail_json) THEN detail_json END,'$.invest_auth_id')=? LIMIT 2''',
                        (decision_id,)).fetchall()
    return [dict(zip(fields, row)) for row in rows]


def _office_match(row, decision):
    detail = json.loads(row['detail_json'])
    if not isinstance(detail, dict) or detail.get('invest_auth_id') != decision['decision_id']:
        return False
    for key in ('epoch_id', 'actor_id', 'incarnation', 'ticket_id', 'order_id'):
        if row[key] != decision[key]:
            return False
    if row['kind'] != _ORDER_KINDS[decision['op']] or detail.get('book_id') != decision['book_id']:
        return False
    if decision['op'] == 'buy':
        return (row['network_id'], _address(row['mint']), _address(row['pool'])) == (
            decision['network'], decision['mint'], decision['pool'])
    frozen = _position(detail.get('expected_position'))
    return frozen is not None and frozen == _position(decision['position'])


def refuse_unqueued(journal, office_ro, decision_id, *, now, reason):
    """Record a definite refusal once Office confirms it did not queue the request."""
    if not _number(now) or not _text(reason) or journal.in_transaction:
        return None
    try:
        with write_transaction(journal):
            entry = get(journal, decision_id)
            if entry is None or now < entry['at']:
                return None
            if entry['state'] != 'reserved':
                return entry
            with _snapshot(office_ro):
                rows = _office_rows(office_ro, decision_id)
                if len(rows) == 1 and _office_match(rows[0], entry['decision']):
                    _advance(journal, entry, 'reserved', 'queued', request_id=rows[0]['request_id'], now=now, note=None)
                elif not rows:
                    _advance(journal, entry, 'reserved', 'refused', request_id=None, now=now, note=reason)
                else:
                    return None
            return get(journal, decision_id)
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, RecursionError):
        return None


def _ledger_order(conn, order_id):
    fields = ('book_id', 'epoch_id', 'network_id', 'mint', 'pool', 'state', 'filled_at', 'exit_requested_at', 'closed_at', 'voided_at')
    row = conn.execute(f'SELECT {",".join(fields)} FROM orders WHERE order_id=?', (order_id,)).fetchone()
    return dict(zip(fields, row)) if row is not None else None


def _ledger_match(order, decision):
    if order is None or order['book_id'] != decision['book_id'] or order['voided_at'] is not None:
        return False
    position = _position(dict(network=order['network_id'], mint=order['mint'], pool=order['pool'],
                              filled_at=order['filled_at']))
    if position is None:
        return False
    if decision['op'] == 'sell':
        return position == _position(decision['position'])
    return order['epoch_id'] == decision['epoch_id'] and all(position[k] == decision[k] for k in ('network', 'mint', 'pool'))


def proven_open_entry_basis(journal, ledger, *, actor_id, order_id, expected_position, now):
    """Recover an exit-only basis from the actor's frozen buy link and exact ledger fill."""
    if not _installed(journal):
        return None
    row = journal.execute(_LATEST + """ WHERE d.actor_id=? AND d.book_id=? AND d.op='buy'
        AND s.request_id=? AND s.state IN ('queued','filled')""", (actor_id, INVEST_BOOK, order_id)).fetchone()
    if row is None:
        return None
    decision = _decoded(row)['decision']
    with _snapshot(ledger):
        order = _ledger_order(ledger, order_id)
        if not _ledger_match(order, decision) or order['state'] != 'open':
            return None
        at = order['filled_at']
        position = _position(dict(network=order['network_id'], mint=order['mint'], pool=order['pool'], filled_at=at))
        if position != _position(expected_position) or not decision['created_at'] <= at <= now:
            return None
        outcome = ledger.execute('SELECT kind,outcome,at FROM request_outcomes WHERE request_id=?', (order_id,)).fetchone()
        if outcome != ('order', 'filled', at):
            return None
    return dict(order_id=order_id, seq=1, at=at, strategy=decision['strategy'],
                material_supporting_claims=decision['basis']['material_supporting_claims'],
                bull_at=decision['basis']['bull_at'], thesis_seq=decision['thesis_seq'], reason='entry_filled')


def _move(journal, entry, state, now, report, *, request_id=None, note=None):
    _advance(journal, entry, entry['state'], state, request_id=request_id, now=now, note=note)
    report['advanced'] += 1
    return get(journal, entry['decision_id'])


def _mismatch(report, entry, source):
    decision = entry['decision']
    order_id = decision['order_id'] if decision['op'] == 'sell' else entry['request_id']
    report['mismatches'].append(dict(decision_id=entry['decision_id'], source=source, reason='reconcile_mismatch',
                                    network=decision['network'], mint=decision['mint'], pool=decision['pool'],
                                    order_id=order_id, request_id=entry['request_id']))


def _unpriced(ledger, order_id, accepted_at, now):
    mark = ledger.execute('''SELECT price_usd,value_usd FROM marks WHERE order_id=? AND at>=? AND at<=?
                             ORDER BY at DESC,id DESC LIMIT 1''', (order_id, accepted_at, now)).fetchone()
    return mark is None or not all(map(_number, mark)) or mark[0] <= 0


def _reconcile_entry(journal, office, ledger, entry, now, report):
    decision = entry['decision']
    order_id = decision['order_id']
    rows = _office_rows(office, entry['decision_id'])
    if not rows and entry['state'] == 'reserved':
        if now > decision['expires_at'] + EXPIRY_GRACE_S:
            _move(journal, entry, 'expired', now, report, note='office_request_absent')
        return
    if (len(rows) != 1 or not _office_match(rows[0], decision) or entry['at'] > now
            or (entry['request_id'] is not None and entry['request_id'] != rows[0]['request_id'])):
        _mismatch(report, entry, 'office')
        return
    row = rows[0]
    request_id = row['request_id']
    if entry['state'] == 'reserved':
        entry = _move(journal, entry, 'queued', now, report, request_id=request_id)
    ledger_result = ledger.execute('SELECT kind,outcome,reason,at FROM request_outcomes WHERE request_id=?',
                                   (request_id,)).fetchone()
    if ledger_result is None:
        return
    kind, outcome, reason, outcome_at = ledger_result
    if kind != row['kind'] or not _number(outcome_at) or outcome_at > now:
        _mismatch(report, entry, 'ledger')
        return
    if decision['op'] == 'buy':
        if outcome in ('censored', 'refused'):
            _move(journal, entry, outcome, now, report, note=reason)
            return
        order = _ledger_order(ledger, request_id)
        if (outcome != 'filled' or not _ledger_match(order, decision)
                or order['state'] not in ('open', 'closed') or order['filled_at'] != outcome_at):
            _mismatch(report, entry, 'ledger')
            return
        basis = decision['basis']
        journal.execute('INSERT INTO invest_position_basis VALUES(?,1,?,?,?,?,?,?)',
                        (request_id, order['filled_at'], basis['strategy'], _json(basis['material_supporting_claims']),
                         _json(basis['bull_at']), basis['thesis_seq'], 'entry_filled'))
        _move(journal, entry, 'filled', now, report)
        return
    if outcome == 'refused' and entry['state'] == 'queued':
        _move(journal, entry, 'refused', now, report, note=reason)
        return
    order = _ledger_order(ledger, order_id)
    if (outcome != 'accepted' or not _ledger_match(order, decision) or order['exit_requested_at'] != outcome_at
            or order['state'] not in ('open', 'closed')):
        _mismatch(report, entry, 'ledger')
        return
    unpriced = order['state'] == 'open' and _unpriced(ledger, order_id, outcome_at, now)
    if unpriced:
        report['exit_accepted_unpriced'].append(entry['decision_id'])
    if entry['state'] == 'queued':
        entry = _move(journal, entry, 'accepted', now, report, note='exit_accepted_unpriced' if unpriced else None)
    if order['state'] == 'closed':
        if _number(order['closed_at']) and outcome_at <= order['closed_at'] <= now:
            _move(journal, entry, 'closed', now, report)
        else:
            _mismatch(report, entry, 'ledger')


def reconcile(journal, office_ro, ledger_ro, now, *, actor_id=None):
    """Recover exact committed states using the same journal-first lock order as the queue."""
    report = dict(state='known', advanced=0, mismatches=[], exit_accepted_unpriced=[])
    try:
        if not _number(now) or journal.in_transaction or (actor_id is not None and not _text(actor_id)):
            return dict(state='unknown', reason='reconcile_unavailable')
        now = float(now)
        with write_transaction(journal):
            _install(journal)
            with _snapshot(office_ro), _snapshot(ledger_ro):
                # Establish both snapshots and fail closed if either store is unreadable.
                office_ro.execute('SELECT request_id FROM desk_paper_requests LIMIT 1').fetchone()
                ledger_ro.execute('SELECT order_id FROM orders LIMIT 1').fetchone()
                ledger_ro.execute('SELECT request_id FROM request_outcomes LIMIT 1').fetchone()
                ledger_ro.execute('SELECT id FROM marks LIMIT 1').fetchone()
                match = ' WHERE s.state IN (?,?,?)'
                values = _ACTIVE
                if actor_id is not None:
                    match += ' AND d.actor_id=? AND d.book_id=?'
                    values = (*values, actor_id, INVEST_BOOK)
                rows = journal.execute(_LATEST + match + ' ORDER BY d.created_at,d.decision_id', values).fetchall()
                for row in rows:
                    _reconcile_entry(journal, office_ro, ledger_ro, _decoded(row), now, report)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return dict(state='unknown', reason='reconcile_unavailable')
    return report
