"""Versioned Investor work queue, leased reviews, and atomic ingest checkpoints."""

import json
import math
import re
import uuid

from ..store import canonical_json, write_transaction
from . import invest_thesis as T
from .omo_dossiers import _identity


MAX_ATTEMPTS = 3
MAX_REFS = 200
_LEGACY_KIND = 'legacy_unknown'
_TIERS = ('health_check', 'targeted_investigation', 'full_reassessment')
_TIER_RANK = {tier: rank for rank, tier in enumerate(_TIERS)}
_KIND = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
_OWNER = re.compile(r'[A-Za-z0-9_.-]{1,128}:[1-9][0-9]{0,19}\Z')
_FIELDS = ('id', 'kind', 'priority', 'tier', 'network', 'mint', 'refs', 'version', 'state', 'attempts',
           'created_at', 'due_at', 'claimed_at', 'claimed_version', 'baseline_seq', 'lease_owner', 'lease_epoch',
           'lease_token', 'lease_until', 'finished_at', 'last_error', 'result', 'claimed_kind', 'claimed_priority',
           'claimed_tier', 'claimed_refs')
_ITEMS = 'SELECT ' + ','.join(_FIELDS) + ' FROM invest_queue'
_SELECTION_FIELDS = ('id', 'version', 'kind', 'priority', 'tier', 'lease_epoch')
_SELECTABLE = """due_at<=? AND
    (state='pending' OR (state='processing' AND lease_until<=? AND attempts+1<?))"""
_OWNED = "id=? AND state='processing' AND lease_owner=? AND lease_epoch=? AND lease_token=? AND lease_until>?"
_CLEAR_LEASE = 'lease_owner=NULL,lease_token=NULL,lease_until=NULL'
_DDL = (
    '''CREATE TABLE IF NOT EXISTS invest_queue (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 5),
        tier TEXT NOT NULL, network TEXT NOT NULL, mint TEXT NOT NULL, refs TEXT NOT NULL,
        version INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','processing','completed','failed')),
        attempts INTEGER NOT NULL, created_at REAL NOT NULL, due_at REAL NOT NULL, claimed_at REAL,
        claimed_version INTEGER, baseline_seq INTEGER, lease_owner TEXT, lease_epoch INTEGER NOT NULL DEFAULT 0,
        lease_token TEXT, lease_until REAL, finished_at REAL, last_error TEXT, result TEXT,
        claimed_kind TEXT, claimed_priority INTEGER, claimed_tier TEXT, claimed_refs TEXT)''',
    'CREATE INDEX IF NOT EXISTS invest_queue_dispatch ON invest_queue(state,priority,due_at)',
    "CREATE UNIQUE INDEX IF NOT EXISTS invest_queue_open_coin ON invest_queue(network,mint) WHERE state IN ('pending','processing')",
    '''CREATE TABLE IF NOT EXISTS invest_queue_sources (
        source_key TEXT PRIMARY KEY NOT NULL, item_id INTEGER NOT NULL, at REAL NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS invest_cursors (
        source TEXT PRIMARY KEY NOT NULL, cursor INTEGER NOT NULL, at REAL NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS invest_reviews (
        network TEXT NOT NULL, mint TEXT NOT NULL, at REAL NOT NULL, item_id INTEGER NOT NULL,
        tier TEXT NOT NULL, thesis_seq INTEGER, conclusion TEXT NOT NULL, lease_epoch INTEGER NOT NULL,
        PRIMARY KEY(item_id,lease_epoch))''',
    'CREATE INDEX IF NOT EXISTS invest_reviews_coin_at ON invest_reviews(network,mint,at)',
    'CREATE INDEX IF NOT EXISTS invest_reviews_at ON invest_reviews(at)',
    '''CREATE TABLE IF NOT EXISTS invest_queue_rollovers (
        previous_item_id INTEGER PRIMARY KEY, next_item_id INTEGER NOT NULL UNIQUE)''',
    '''CREATE TABLE IF NOT EXISTS invest_queue_ref_counts (
        item_id INTEGER NOT NULL, kind TEXT NOT NULL, events INTEGER NOT NULL, refs INTEGER,
        PRIMARY KEY(item_id,kind))''',
)


def ensure_schema(conn):
    """Install queue tables within the caller's transaction when one exists."""
    if _has_table(conn, 'invest_queue_ref_counts'):
        return
    with write_transaction(conn):
        if _has_table(conn, 'invest_queue_ref_counts'):
            return
        for statement in _DDL:
            conn.execute(statement)
        for table, identity in (('invest_queue_sources', 'source_key=NEW.source_key'),
                                ('invest_reviews', 'item_id=NEW.item_id AND lease_epoch=NEW.lease_epoch')):
            for operation in ('UPDATE', 'DELETE'):
                conn.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_immutable_{operation} BEFORE {operation} ON {table}
                                BEGIN SELECT RAISE(ABORT,'append_only'); END''')
            conn.execute(f'''CREATE TRIGGER IF NOT EXISTS {table}_immutable_insert BEFORE INSERT ON {table}
                WHEN EXISTS(SELECT 1 FROM {table} WHERE {identity}) BEGIN SELECT RAISE(ABORT,'append_only'); END''')
        _migrate_evidence(conn)


def _migrate_evidence(conn):
    # Legacy source keys did not store each event's kind or pre-dedup reference count.
    conn.execute('''INSERT INTO invest_queue_ref_counts(item_id,kind,events,refs)
                    SELECT item_id,?,count(*),NULL FROM invest_queue_sources GROUP BY item_id''', (_LEGACY_KIND,))
    over_limit = conn.execute('''SELECT id,refs,claimed_refs FROM invest_queue
        WHERE json_array_length(refs)>? OR json_array_length(claimed_refs)>?''', (MAX_REFS, MAX_REFS))
    for item_id, refs, claimed_refs in over_limit:
        current = _wire(json.loads(refs)[-MAX_REFS:])
        frozen = _wire(json.loads(claimed_refs)[-MAX_REFS:]) if claimed_refs is not None else None
        conn.execute('UPDATE invest_queue SET refs=?,claimed_refs=? WHERE id=?', (current, frozen, item_id))


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _installed(conn):
    return _has_table(conn, 'invest_queue')


def _text(value, limit=256):
    return isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())


def _clock(value):
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError('queue_clock_invalid')
    return float(value)


def _integer(value, minimum=0):
    return type(value) is int and minimum <= value <= 2**63 - 1


def _owner(value):
    return isinstance(value, str) and _OWNER.fullmatch(value) is not None


def _wire(value):
    return canonical_json(value).decode('utf-8')


def _clean_refs(refs):
    if isinstance(refs, dict):
        refs = [refs]
    if not isinstance(refs, (list, tuple)) or any(not isinstance(ref, (str, dict)) for ref in refs):
        raise ValueError('queue_refs_invalid')
    try:
        return json.loads(canonical_json(list(refs)))
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError('queue_refs_invalid') from exc


def _retain_refs(previous, incoming):
    recent = {_wire(ref): ref for ref in previous}
    for ref in incoming:
        key = _wire(ref)
        recent.pop(key, None)
        recent[key] = ref
    return _wire(list(recent.values())[-MAX_REFS:])


def ref_counts(conn, item_id):
    """Cumulative source and submitted reference occurrences per kind, including rollover."""
    if not _has_table(conn, 'invest_queue_ref_counts'):
        return {}
    rows = conn.execute('SELECT kind,events,refs FROM invest_queue_ref_counts WHERE item_id=? ORDER BY kind', (item_id,))
    return {kind: dict(events=events, refs=refs) for kind, events, refs in rows}


def _item(row):
    if row is None:
        return None
    item = dict(zip(_FIELDS, row))
    for key in ('refs', 'claimed_refs', 'result'):
        if item[key] is not None:
            item[key] = json.loads(item[key])
    item['lease'] = (dict(owner=item['lease_owner'], epoch=item['lease_epoch'], token=item['lease_token'])
                     if item['state'] == 'processing' else None)
    return item


def _get(conn, item_id):
    return _item(conn.execute(_ITEMS + ' WHERE id=?', (item_id,)).fetchone())


def enqueue(conn, *, source_key, kind, priority, tier, network, mint, refs=(), now, due_at=None):
    """Remember one source key and merge its evidence into the open item for this coin."""
    identity = _identity(dict(network=network, mint=mint))
    if (identity is None or not _text(source_key, 1024) or not isinstance(kind, str) or not _KIND.fullmatch(kind)
            or kind == _LEGACY_KIND or not _integer(priority) or priority > 5 or tier not in _TIERS):
        raise ValueError('queue_item_invalid')
    now = _clock(now)
    due_at = now if due_at is None else _clock(due_at)
    refs = _clean_refs(refs)
    with write_transaction(conn):
        ensure_schema(conn)
        if conn.execute('SELECT 1 FROM invest_queue_sources WHERE source_key=?', (source_key,)).fetchone():
            return None
        previous = _item(conn.execute(_ITEMS + " WHERE network=? AND mint=? AND state IN ('pending','processing')",
                                      identity).fetchone())
        if previous is None:
            item_id = conn.execute('''INSERT INTO invest_queue
                (kind,priority,tier,network,mint,refs,version,state,attempts,created_at,due_at)
                VALUES(?,?,?,?,?,?,1,'pending',0,?,?)''',
                                   (kind, priority, tier, *identity, _retain_refs((), refs), now, due_at)).lastrowid
        else:
            item_id = previous['id']
            preempt = priority == 0 and previous['state'] == 'processing'
            lead_kind = kind if priority < previous['priority'] else previous['kind']
            lead_priority = min(priority, previous['priority'])
            tier = max((tier, previous['tier']), key=_TIER_RANK.__getitem__)
            due_at = min(due_at, previous['due_at'])
            merged = _retain_refs(previous['refs'], refs)
            # A new P0 revokes the old authority and gets its own retry budget.
            release = ",state='pending',attempts=0,last_error=NULL," + _CLEAR_LEASE if preempt else ''
            changed = conn.execute(f'''UPDATE invest_queue SET kind=?,priority=?,tier=?,refs=?,due_at=?,version=version+1{release}
                WHERE id=? AND version=? AND state=?''',
                                   (lead_kind, lead_priority, tier, merged, due_at, item_id, previous['version'], previous['state']))
            if changed.rowcount != 1:
                raise RuntimeError('queue_merge_conflict')
        conn.execute('INSERT INTO invest_queue_sources(source_key,item_id,at) VALUES(?,?,?)', (source_key, item_id, now))
        conn.execute('''INSERT INTO invest_queue_ref_counts(item_id,kind,events,refs) VALUES(?,?,1,?)
            ON CONFLICT(item_id,kind) DO UPDATE SET events=events+1,refs=refs+excluded.refs''',
                     (item_id, kind, len(refs)))
        return _get(conn, item_id)


def cursor(conn, source, default=0):
    if not _installed(conn):
        return default
    row = conn.execute('SELECT cursor FROM invest_cursors WHERE source=?', (source,)).fetchone()
    return default if row is None else row[0]


def advance_cursor(conn, source, value, *, now, expected=None):
    """Publish a monotone source checkpoint, atomically with any enclosing ingest writes."""
    now = _clock(now)
    if not _text(source) or not _integer(value) or (expected is not None and not _integer(expected)):
        raise ValueError('queue_cursor_invalid')
    with write_transaction(conn):
        ensure_schema(conn)
        row = conn.execute('SELECT cursor,at FROM invest_cursors WHERE source=?', (source,)).fetchone()
        old = 0 if row is None else row[0]
        if (expected is not None and expected != old) or value < old:
            return False
        if row is None:
            conn.execute('INSERT INTO invest_cursors(source,cursor,at) VALUES(?,?,?)', (source, value, now))
            return True
        return conn.execute('UPDATE invest_cursors SET cursor=?,at=? WHERE source=? AND cursor=? AND at=?',
                            (value, max(now, row[1]), source, old, row[1])).rowcount == 1


def _urgency(urgent):
    if urgent is None:
        return ''
    if type(urgent) is not bool:
        raise ValueError('queue_urgency_invalid')
    return ' AND priority<=1' if urgent else ' AND priority>1'


def claimable(conn, *, now, urgent=None):
    now = _clock(now)
    predicate = _urgency(urgent)
    if not _installed(conn):
        return False
    return conn.execute(f'SELECT 1 FROM invest_queue WHERE {_SELECTABLE} {predicate} LIMIT 1',
                        (now, now, MAX_ATTEMPTS)).fetchone() is not None


def select_candidates(conn, *, now, limit, urgent=None):
    """Read ordered wake candidates. Their lease epochs are for the host's exact claim."""
    now = _clock(now)
    predicate = _urgency(urgent)
    if not _integer(limit, 1):
        raise ValueError('queue_selection_invalid')
    if not _installed(conn):
        return []
    fields = ','.join(_SELECTION_FIELDS)
    rows = conn.execute(f'''SELECT {fields} FROM invest_queue WHERE {_SELECTABLE} {predicate}
                            ORDER BY priority,due_at,id LIMIT ?''', (now, now, MAX_ATTEMPTS, limit))
    return [dict(zip(_SELECTION_FIELDS, row)) for row in rows]


def _reap(conn, now):
    exhausted = conn.execute('''SELECT id FROM invest_queue WHERE state='processing'
        AND lease_until<=? AND attempts+1>=? AND version>claimed_version''', (now, MAX_ATTEMPTS)).fetchall()
    expired = conn.execute(f'''UPDATE invest_queue SET attempts=attempts+1,
        state=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END,
        finished_at=CASE WHEN attempts+1>=? THEN ? ELSE NULL END,
        last_error='lease_expired',{_CLEAR_LEASE} WHERE state='processing' AND lease_until<=?''',
                        (MAX_ATTEMPTS, MAX_ATTEMPTS, now, now)).rowcount
    for (old_id,) in exhausted:
        # The exhausted lease never received the merged evidence. Keep it reviewable.
        next_id = conn.execute('''INSERT INTO invest_queue
            (kind,priority,tier,network,mint,refs,version,state,attempts,created_at,due_at)
            SELECT kind,priority,tier,network,mint,refs,1,'pending',0,?,due_at FROM invest_queue WHERE id=?''',
                               (now, old_id)).lastrowid
        conn.execute('INSERT INTO invest_queue_rollovers VALUES(?,?)', (old_id, next_id))
        conn.execute('''INSERT INTO invest_queue_ref_counts(item_id,kind,events,refs)
            SELECT ?,kind,events,refs FROM invest_queue_ref_counts WHERE item_id=?''', (next_id, old_id))
    return expired


def reap(conn, *, now):
    """Expire leases during background ingestion even when no seat can claim work."""
    now = _clock(now)
    if not _installed(conn):
        return 0
    with write_transaction(conn):
        ensure_schema(conn)
        return _reap(conn, now)


def _deadline(now, lease_s):
    lease_s = _clock(lease_s)
    until = now + lease_s
    if not math.isfinite(until) or until <= now:
        raise ValueError('queue_lease_invalid')
    return until


def _preselected_rows(conn, selection, now, predicate):
    for candidate in selection:
        if not isinstance(candidate, dict) or candidate.keys() != set(_SELECTION_FIELDS):
            continue
        item_id, version, kind, priority, tier, epoch = (candidate[k] for k in _SELECTION_FIELDS)
        if (not _integer(item_id, 1) or not _integer(version, 1) or not _integer(priority) or priority > 5
                or not _integer(epoch) or not isinstance(kind, str) or not _KIND.fullmatch(kind) or tier not in _TIERS):
            continue
        row = conn.execute(f'''SELECT id,network,mint,version,lease_epoch FROM invest_queue
            WHERE state='pending' AND due_at<=? {predicate}
            AND id=? AND version=? AND kind=? AND priority=? AND tier=? AND lease_epoch=?''',
                           (now, item_id, version, kind, priority, tier, epoch)).fetchone()
        if row is not None:
            yield row


def claim(conn, *, owner, now, limit, lease_s, urgent=None, selection=None):
    """Claim due work with a fresh owner-bound lease and an immutable version snapshot."""
    now = _clock(now)
    until = _deadline(now, lease_s)
    predicate = _urgency(urgent)
    if not _owner(owner) or not _integer(limit, 1):
        raise ValueError('queue_claim_invalid')
    if selection is not None and not isinstance(selection, (list, tuple)):
        raise ValueError('queue_selection_invalid')
    if selection == [] or selection == ():
        return []
    with write_transaction(conn):
        ensure_schema(conn)
        _reap(conn, now)
        if selection is None:
            rows = conn.execute(f'''SELECT id,network,mint,version,lease_epoch FROM invest_queue
                WHERE state='pending' AND due_at<=? {predicate} ORDER BY priority,due_at,id LIMIT ?''', (now, limit)).fetchall()
        else:
            rows = _preselected_rows(conn, selection[:limit], now, predicate)
        claimed_rows = []
        for item_id, network, mint, version, epoch in rows:
            baseline = T.latest(conn, network, mint)
            changed = conn.execute('''UPDATE invest_queue SET state='processing',claimed_at=?,claimed_version=version,
                baseline_seq=?,lease_owner=?,lease_epoch=lease_epoch+1,lease_token=?,lease_until=?,
                claimed_kind=kind,claimed_priority=priority,claimed_tier=tier,claimed_refs=refs,finished_at=NULL
                WHERE id=? AND state='pending' AND version=? AND lease_epoch=?''',
                                   (now, baseline['seq'] if baseline else 0, owner, uuid.uuid4().hex, until,
                                    item_id, version, epoch))
            if changed.rowcount == 1:
                claimed_rows.append(_get(conn, item_id))
        return claimed_rows


def claimed(conn, *, owner, now):
    """Return live work for this actor and incarnation with its lease token."""
    now = _clock(now)
    if not _owner(owner):
        raise ValueError('queue_claim_invalid')
    if not _installed(conn):
        return []
    rows = conn.execute(_ITEMS + " WHERE state='processing' AND lease_owner=? AND lease_until>? ORDER BY claimed_priority,claimed_at,id",
                        (owner, now))
    return [_item(row) for row in rows]


def prompt_item(item):
    """Expose only queue identifiers and typed scheduling metadata to a wake prompt."""
    fields = ('kind', 'priority', 'tier', 'version')
    prefix = 'claimed_' if item['state'] == 'processing' else ''
    return dict(id=item['id'], **{field: item[prefix + field] for field in fields})


def _authority(item_id, lease, now):
    if (not _integer(item_id, 1) or not isinstance(lease, dict) or not _owner(lease.get('owner'))
            or not _integer(lease.get('epoch'), 1) or not _text(lease.get('token'), 128)):
        return None
    return item_id, lease['owner'], lease['epoch'], lease['token'], now


def renew(conn, item_id, lease, *, now, lease_s):
    now = _clock(now)
    until = _deadline(now, lease_s)
    authority = _authority(item_id, lease, now)
    if authority is None or not _installed(conn):
        return dict(state='lease_lost')
    with write_transaction(conn):
        changed = conn.execute(f'UPDATE invest_queue SET lease_until=MAX(lease_until,?) WHERE {_OWNED}', (until, *authority))
        if changed.rowcount != 1:
            return dict(state='lease_lost')
        return dict(state='renewed', id=item_id, lease_until=_get(conn, item_id)['lease_until'])


def release(conn, item_id, lease, *, now):
    """Return unstarted work to pending without consuming an attempt or changing its evidence."""
    authority = _authority(item_id, lease, _clock(now))
    if authority is None or not _installed(conn):
        return dict(state='lease_lost')
    with write_transaction(conn):
        changed = conn.execute(f"UPDATE invest_queue SET state='pending',{_CLEAR_LEASE} WHERE {_OWNED}", authority)
        if changed.rowcount != 1:
            return dict(state='lease_lost')
        return dict(state='released', id=item_id)


def _work(conn, item, now, thesis_seq, check):
    if item['claimed_tier'] == 'health_check':
        if not isinstance(check, dict) or check.get('conclusion') not in ('no_material_change', 'escalate'):
            return None
        checked = check.get('checked')
        if not isinstance(checked, list) or not 1 <= len(checked) <= 20 or not all(_text(ref, 128) for ref in checked):
            return None
        return dict(thesis_seq=None, conclusion=check['conclusion'], checked=checked)
    if not _integer(thesis_seq, 1) or thesis_seq <= item['baseline_seq']:
        return None
    revision = T.revision(conn, item['network'], item['mint'], thesis_seq)
    if (revision is None or not item['claimed_at'] < revision['at'] <= now
            or revision['doc'].get('review_tier') != item['claimed_tier']):
        return None
    return dict(thesis_seq=thesis_seq, conclusion='revised')


def complete(conn, item_id, lease, *, now, thesis_seq=None, check=None):
    """Record a review and close only the work captured by the caller's live lease."""
    now = _clock(now)
    authority = _authority(item_id, lease, now)
    if authority is None or not _installed(conn):
        return dict(state='lease_lost')
    with write_transaction(conn):
        item = _item(conn.execute(_ITEMS + ' WHERE ' + _OWNED, authority).fetchone())
        if item is None:
            return dict(state='lease_lost')
        checked = _work(conn, item, now, thesis_seq, check)
        if checked is None:
            return dict(state='work_not_done')
        superseded = item['version'] > item['claimed_version']
        escalated = checked['conclusion'] == 'escalate'
        pending = superseded or escalated
        state = 'pending' if pending else 'completed'
        tier = max((item['tier'], 'targeted_investigation'), key=_TIER_RANK.__getitem__) if escalated else item['tier']
        result = dict(checked, superseded=superseded, escalated=escalated, reviewed_version=item['claimed_version'])
        changed = conn.execute(f'''UPDATE invest_queue SET state=?,tier=?,version=version+?,attempts=?,
            finished_at=?,last_error=NULL,result=?,{_CLEAR_LEASE} WHERE {_OWNED}''',
                               (state, tier, int(escalated), 0 if pending else item['attempts'],
                                None if pending else now, _wire(result), *authority))
        if changed.rowcount != 1:
            return dict(state='lease_lost')
        conn.execute('''INSERT INTO invest_reviews(network,mint,at,item_id,tier,thesis_seq,conclusion,lease_epoch)
            VALUES(?,?,?,?,?,?,?,?)''', (item['network'], item['mint'], now, item_id, item['claimed_tier'],
                                         checked['thesis_seq'], checked['conclusion'], item['lease_epoch']))
        return dict(state=state, id=item_id, result=result)


def last_review_at(conn, network, mint):
    identity = _identity(dict(network=network, mint=mint))
    if identity is None or not _installed(conn):
        return None
    return conn.execute('SELECT MAX(at) FROM invest_reviews WHERE network=? AND mint=?', identity).fetchone()[0]


def stats(conn, now):
    now = _clock(now)
    states = ('pending', 'processing', 'completed', 'failed')
    report = dict.fromkeys(states, 0)
    report.update(oldest_pending_age_s=None, oldest_due_lag_s=None, reviews_last_hour=0,
                  last_ingest_at=None, ingest_lag_s=None)
    if not _installed(conn):
        return report
    pending, processing, completed, failed, oldest, due, reviews, ingest = conn.execute('''SELECT
        count(*) FILTER(WHERE state='pending'), count(*) FILTER(WHERE state='processing'),
        count(*) FILTER(WHERE state='completed'), count(*) FILTER(WHERE state='failed'),
        min(created_at) FILTER(WHERE state='pending'), min(due_at) FILTER(WHERE state='pending' AND due_at<=?),
        (SELECT count(*) FROM invest_reviews WHERE at>? AND at<=?),
        (SELECT max(at) FROM invest_cursors) FROM invest_queue''', (now, now - 3600., now)).fetchone()
    report.update(zip(states, (pending, processing, completed, failed)))
    report.update(oldest_pending_age_s=None if oldest is None else max(0., now - oldest),
                  oldest_due_lag_s=None if due is None else now - due, reviews_last_hour=reviews,
                  last_ingest_at=ingest, ingest_lag_s=None if ingest is None else max(0., now - ingest))
    return report
