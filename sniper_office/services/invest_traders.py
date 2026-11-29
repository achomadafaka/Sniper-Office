"""Append-only trader list, J7 signal observations and their measured outcomes."""

import hashlib
import json
import math

from ..store import canonical_json, write_transaction
from . import invest_receipts as R
from .omo_dossiers import _identity


_ACTIONS = ('add', 'drop')
_KINDS = ('buy', 'sell', 'thesis', 'outcome')
_SIGNAL_FIELDS = frozenset(('usd', 'price_usd', 'token_qty', 'native_amount', 'mcap_usd', 'holding_usd',
                            'pnl_usd', 'pnl_pct', 'trade_at', 'j7_at', 'recv_at', 'watch_until'))
_WATCH_FIELDS = frozenset(('n_ticks', 'first_lag_s', 'window_s', 'first_price', 'last_price', 'ret_pct',
                           'max_up_pct', 'max_dn_pct'))
_TRADER_COLUMNS = 'seq,at,actor_id,trader_id,handle,action,reason,receipts'
_OBSERVATION_COLUMNS = 'id,trader_id,network,mint,kind,source_ref,at,outcome_of,evidence'
_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS invest_traders(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, actor_id TEXT NOT NULL,
        trader_id TEXT NOT NULL, handle TEXT, action TEXT NOT NULL CHECK(action IN ('add','drop')),
        reason TEXT NOT NULL, receipts TEXT NOT NULL)''',
    'CREATE INDEX IF NOT EXISTS invest_traders_latest ON invest_traders(trader_id,seq)',
    '''CREATE TABLE IF NOT EXISTS invest_trader_observations(
        id TEXT NOT NULL PRIMARY KEY, trader_id TEXT NOT NULL, network TEXT NOT NULL, mint TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('buy','sell','thesis','outcome')), source_ref TEXT NOT NULL UNIQUE,
        at REAL NOT NULL, outcome_of TEXT REFERENCES invest_trader_observations(id), evidence TEXT NOT NULL,
        CHECK((kind='outcome')=(outcome_of IS NOT NULL)))''',
    'CREATE INDEX IF NOT EXISTS invest_trader_observed ON invest_trader_observations(trader_id,at)',
)
_IMMUTABLE = {
    'invest_traders': 'seq=NEW.seq',
    'invest_trader_observations': 'id=NEW.id OR source_ref=NEW.source_ref',
}


def _install(conn):
    for ddl in _SCHEMA:
        conn.execute(ddl)
    for table, same in _IMMUTABLE.items():
        for action in ('UPDATE', 'DELETE'):
            conn.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} BEFORE {action} ON {table}
                             BEGIN SELECT RAISE(ABORT,'append_only'); END''')
        conn.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table}
                         WHEN EXISTS(SELECT 1 FROM {table} WHERE {same})
                         BEGIN SELECT RAISE(ABORT,'append_only'); END''')


def _listed(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invest_traders'").fetchone() is not None


def _text(value, size=256):
    return isinstance(value, str) and 0 < len(value) <= size and value.isprintable() and bool(value.strip())


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _refused(reason):
    return dict(state='refused', reason=reason)


def _decode(columns, row, payload):
    doc = dict(zip(columns.split(','), row))
    doc[payload] = json.loads(doc[payload])
    return doc


def trader_log(conn, trader_id=None):
    """Read all actions in journal order, optionally for a single trader."""
    if not _listed(conn):
        return []
    where, args = ('', ()) if trader_id is None else (' WHERE trader_id=?', (trader_id,))
    rows = conn.execute(f'SELECT {_TRADER_COLUMNS} FROM invest_traders{where} ORDER BY seq', args)
    return [_decode(_TRADER_COLUMNS, row, 'receipts') for row in rows]


def traders(conn):
    """Read the last action for each currently listed trader."""
    if not _listed(conn):
        return []
    rows = conn.execute(f'''SELECT {_TRADER_COLUMNS} FROM invest_traders AS action
        WHERE action.action='add' AND action.seq=(SELECT max(seq) FROM invest_traders WHERE trader_id=action.trader_id)
        ORDER BY action.trader_id''')
    return [_decode(_TRADER_COLUMNS, row, 'receipts') for row in rows]


def _check_receipts(conn, receipts, trader_id, now):
    stored = R.get(conn, receipts)
    for rid in receipts:
        receipt = stored.get(rid)
        if receipt is None:
            return 'trader_receipt_unknown'
        retrieved, observed = receipt.get('retrieved_at'), receipt.get('observed_at')
        if (not _number(retrieved) or retrieved > now
                or observed is not None and (not _number(observed) or observed > now)):
            return 'trader_receipt_future'
        data = receipt.get('structured')
        if (receipt.get('kind') != 'trader_signal' or not isinstance(data, dict)
                or data.get('trader_id') != trader_id or not _text(data.get('signal_id'), 512)):
            return 'trader_receipt_mismatch'
    return None


def set_trader(conn, *, actor_id, trader_id, handle=None, action, reason, receipts, now):
    """Append a list decision. The caller checks current J7 follow eligibility."""
    if (not _text(actor_id) or not _text(trader_id) or not _text(reason, 600) or action not in _ACTIONS
            or (handle is not None and not _text(handle, 128)) or not _number(now) or now < 0):
        return _refused('trader_action_invalid')
    if not isinstance(receipts, (list, tuple)) or len(receipts) > 40 or not all(map(_text, receipts)):
        return _refused('trader_receipts_invalid')
    ids = list(dict.fromkeys(receipts))
    if action == 'add' and not ids:
        return _refused('trader_receipts_required')
    with write_transaction(conn):
        if (error := _check_receipts(conn, ids, trader_id, now)) is not None:
            return _refused(error)
        prior = conn.execute('SELECT handle FROM invest_traders WHERE trader_id=? ORDER BY seq DESC LIMIT 1',
                             (trader_id,)).fetchone() if _listed(conn) else None
        if action == 'drop' and prior is None:
            return _refused('trader_not_listed')
        if handle is None and prior is not None:
            handle = prior[0]
        _install(conn)
        row = conn.execute(f'''INSERT INTO invest_traders(at,actor_id,trader_id,handle,action,reason,receipts)
            VALUES(?,?,?,?,?,?,?) RETURNING {_TRADER_COLUMNS}''',
            (now, actor_id, trader_id, handle, action, reason, canonical_json(ids).decode('utf-8'))).fetchone()
        return dict(state='recorded', **_decode(_TRADER_COLUMNS, row, 'receipts'))


def _evidence_valid(evidence, kind):
    if kind != 'outcome':
        return evidence is None or (isinstance(evidence, dict) and evidence.keys() <= _SIGNAL_FIELDS
                                    and all(value is None or _number(value) for value in evidence.values()))
    if not isinstance(evidence, dict) or evidence.keys() != {'watch_window'}:
        return False
    window = evidence['watch_window']
    if not isinstance(window, dict) or window.keys() - _WATCH_FIELDS or not all(map(_number, window.values())):
        return False
    ticks = window.get('n_ticks')
    return type(ticks) is int and (ticks > 0 or (ticks == 0 and window.keys() == {'n_ticks'}))


def observe(conn, *, trader_id, network, mint, kind, source_ref, at, outcome_of=None, evidence=None):
    """Record persisted J7 fields from the ingest service or the host tool."""
    scope = _identity(dict(network=network, mint=mint))
    if (scope is None or not _text(trader_id) or kind not in _KINDS or not _text(source_ref, 512)
            or not _number(at) or at < 0 or ((kind == 'outcome') != (outcome_of is not None))
            or (outcome_of is not None and not _text(outcome_of))):
        return _refused('trader_observation_invalid')
    if not _evidence_valid(evidence, kind):
        return _refused('trader_evidence_invalid')
    key = 'obs_' + hashlib.sha256(source_ref.encode('utf-8')).hexdigest()
    doc = dict(id=key, trader_id=trader_id, network=scope[0], mint=scope[1], kind=kind,
               source_ref=source_ref, at=float(at), outcome_of=outcome_of, evidence=evidence)
    with write_transaction(conn):
        _install(conn)
        saved = conn.execute(f'SELECT {_OBSERVATION_COLUMNS} FROM invest_trader_observations WHERE source_ref=?',
                             (source_ref,)).fetchone()
        if saved is not None:
            stored = _decode(_OBSERVATION_COLUMNS, saved, 'evidence')
            return dict(state='recorded', **stored) if stored == doc else _refused('trader_observation_conflict')
        if outcome_of is not None:
            original = conn.execute('''SELECT trader_id,network,mint,kind,at FROM invest_trader_observations
                                      WHERE id=?''', (outcome_of,)).fetchone()
            if original is None or tuple(original[:3]) != (trader_id, *scope) or original[3] == 'outcome' or original[4] >= at:
                return _refused('trader_outcome_mismatch')
        bind = dict(doc, evidence=canonical_json(evidence).decode('utf-8'))
        conn.execute(f'''INSERT INTO invest_trader_observations({_OBSERVATION_COLUMNS})
            VALUES(:id,:trader_id,:network,:mint,:kind,:source_ref,:at,:outcome_of,:evidence)''', bind)
        return dict(state='recorded', **doc)
