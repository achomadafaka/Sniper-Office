"""Public runtime observation tables and typed receipt references; never a source of action authority."""
import hashlib
import json
import math

from . import store as S

TABLES = {'model_calls':'ended_at', 'handoff_events':'at'}
REF_KINDS = {'memo.commit':'memo', 'org.propose':'proposal', 'ticket.propose':'proposal', 'decision.bundle':'decision'}


def _number(value):
    try:
        return type(value) in (int,float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def ensure_schema(conn):
    """Called only by store bootstrap, inside its existing transaction."""
    conn.execute('CREATE TABLE IF NOT EXISTS model_calls('
        'seq INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT NOT NULL UNIQUE, actor_id TEXT NOT NULL,'
        'generation INTEGER NOT NULL, turn_id TEXT NOT NULL, decision_id TEXT,'
        'requested_provider TEXT NOT NULL, requested_model TEXT NOT NULL, served_provider TEXT, served_model TEXT,'
        'started_at REAL, ended_at REAL, latency_s REAL, outcome TEXT NOT NULL, reason TEXT,'
        'input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, cache_creation_tokens INTEGER,'
        'cost_usd REAL, usage_state TEXT NOT NULL, cost_basis TEXT NOT NULL, invalid_metadata_n INTEGER)')
    if 'invalid_metadata_n' not in {r[1] for r in conn.execute('PRAGMA table_info(model_calls)')}:
        conn.execute('ALTER TABLE model_calls ADD COLUMN invalid_metadata_n INTEGER')
    if 'served_model_basis' not in {r[1] for r in conn.execute('PRAGMA table_info(model_calls)')}:
        conn.execute('ALTER TABLE model_calls ADD COLUMN served_model_basis TEXT')
    conn.execute('CREATE TABLE IF NOT EXISTS handoff_events('
        'seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, at REAL NOT NULL,'
        'from_actor_id TEXT, to_actor_id TEXT, from_record_kind TEXT NOT NULL, from_record_id TEXT NOT NULL,'
        'to_record_kind TEXT NOT NULL, to_record_id TEXT NOT NULL, decision_id TEXT, order_id TEXT,'
        'kind TEXT NOT NULL, public_summary TEXT NOT NULL)')
    for table, columns in {
        'model_calls': [('actor_id, ended_at, call_id'), ('ended_at, call_id')],
        'handoff_events': [('at, event_id'), ('from_actor_id, at'), ('to_actor_id, at')],
    }.items():
        for fields in columns:
            conn.execute('CREATE INDEX IF NOT EXISTS '+table+'_'+fields.replace(', ','_')+' ON '+table+'('+fields+')')
        conn.execute('CREATE TRIGGER IF NOT EXISTS '+table+'_no_update BEFORE UPDATE ON '+table+
                     " BEGIN SELECT RAISE(ABORT,'insert_only'); END")
    for table in TABLES:
        if 'epoch_id' not in {r[1] for r in conn.execute('PRAGMA table_info('+table+')')}:
            conn.execute('ALTER TABLE '+table+' ADD COLUMN epoch_id TEXT')
    conn.execute('CREATE TABLE IF NOT EXISTS runtime_observation_state('
        'table_name TEXT PRIMARY KEY, consumed_seq INTEGER NOT NULL DEFAULT 0, retained_from REAL,'
        'pruned_n INTEGER NOT NULL DEFAULT 0, dropped_n INTEGER NOT NULL DEFAULT 0,'
        'receipt_seq INTEGER NOT NULL DEFAULT 0, ledger_seq INTEGER NOT NULL DEFAULT 0)')
    for table in TABLES:
        conn.execute('INSERT OR IGNORE INTO runtime_observation_state(table_name) VALUES(?)',(table,))


def _public(value, depth=0):
    if depth > 16:
        return False
    if isinstance(value,dict):
        return not any(value.get(k) is True for k in ('evaluation_derived','blind','private')) and all(
            _public(v,depth+1) for v in value.values())
    if isinstance(value,list):
        return all(_public(v,depth+1) for v in value)
    return True


def _receipt(conn, key):
    if not isinstance(key,str) or len(key)!=64 or any(c not in '0123456789abcdef' for c in key):
        raise ValueError('handoff_reference_invalid')
    row=conn.execute('SELECT substr(payload_json,1,65537),prev_hash,row_hash FROM receipts WHERE row_hash=?',(key,)).fetchone()
    if row is None or len(row[0].encode())>65536:
        raise ValueError('handoff_reference_unknown')
    doc=json.loads(row[0])
    if (hashlib.sha256(S.canonical_json(doc)+row[1].encode()).hexdigest()!=key or not _public(doc)
            or doc.get('outcome','success')!='success'):
        raise ValueError('handoff_reference_unproven')
    return doc


def _at(doc):
    value=doc.get('known_at')
    if value is None and isinstance(doc.get('cut'),dict):
        value=doc['cut'].get('receipt_cut')
    if not _number(value):
        raise ValueError('handoff_time_unknown')
    return value


def validate_refs(conn, refs, *, before, supplied=None):
    """Typed refs are host-verified immutable receipt identities, never prose links."""
    if not _number(before) or not isinstance(refs,list) or len(refs)>32:
        raise ValueError('handoff_reference_invalid')
    checked=[]
    for ref in refs:
        if not isinstance(ref,dict) or set(ref)!={'kind','receipt_id'}:
            raise ValueError('handoff_reference_invalid')
        if supplied is not None and ref not in supplied:
            raise ValueError('handoff_reference_not_supplied')
        doc=_receipt(conn,ref['receipt_id'])
        if REF_KINDS.get(doc.get('kind',doc.get('tool')))!=ref['kind'] or _at(doc)>before:
            raise ValueError('handoff_reference_unproven')
        if ref not in checked:
            checked.append(dict(ref))
    return checked


def _insert(conn, table, row, *, key, identity):
    prior=conn.execute('SELECT '+','.join(identity)+' FROM '+table+' WHERE '+key+'=?',(row[key],)).fetchone()
    if prior is not None:
        if tuple(prior)!=tuple(row[k] for k in identity):
            raise ValueError('observation_identity_conflict')
        return
    keys=tuple(row)
    conn.execute('INSERT INTO '+table+'('+','.join(keys)+') VALUES('+','.join('?' for _ in keys)+')',
                 tuple(row[k] for k in keys))
