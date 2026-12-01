"""Versioned Investor work queue, leased reviews, and atomic ingest checkpoints."""

from contextlib import closing
import json
import math
import re
import uuid

from ..store import canonical_json, write_transaction
from . import invest_thesis as T
from .omo_dossiers import _identity


MAX_ATTEMPTS = 3
MAX_REFS = 200
MAX_DAILY_ROLLOVERS = 3
_MAX_EXHAUSTION_RELEASES = 3
_REVISION_EXHAUSTED = 'revision_attempts_exhausted'
_URGENT = 1
_ROUTINE = 2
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
_UNSEEN_URGENT = '''SELECT q.id,q.network,q.mint,q.claimed_refs,u.kind,u.priority,u.tier,u.due_at,u.refs
    FROM invest_queue q JOIN invest_queue_unseen u ON u.item_id=q.id AND u.bucket=?
    WHERE q.version>q.claimed_version'''
_SCHEMA_TABLES = ('invest_queue_ref_counts', 'invest_queue_preempted_items', 'invest_queue_exhaustions')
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
    '''CREATE TABLE IF NOT EXISTS invest_queue_unseen (
        item_id INTEGER NOT NULL, bucket INTEGER NOT NULL, network TEXT NOT NULL, mint TEXT NOT NULL,
        kind TEXT NOT NULL, priority INTEGER NOT NULL, tier TEXT NOT NULL, due_at REAL NOT NULL, refs TEXT NOT NULL,
        PRIMARY KEY(item_id,bucket))''',
    'CREATE INDEX IF NOT EXISTS invest_queue_unseen_coin ON invest_queue_unseen(network,mint)',
    'CREATE INDEX IF NOT EXISTS invest_queue_unseen_urgent ON invest_queue_unseen(network,mint) WHERE bucket=1',
    '''CREATE TABLE IF NOT EXISTS invest_queue_unseen_counts (
        item_id INTEGER NOT NULL, bucket INTEGER NOT NULL, kind TEXT NOT NULL, events INTEGER NOT NULL, refs INTEGER,
        PRIMARY KEY(item_id,bucket,kind))''',
    '''CREATE TABLE IF NOT EXISTS invest_queue_deferred_links (
        previous_item_id INTEGER NOT NULL, bucket INTEGER NOT NULL, next_item_id INTEGER NOT NULL,
        PRIMARY KEY(previous_item_id,bucket))''',
    '''CREATE TABLE IF NOT EXISTS invest_queue_daily_rollovers (
        network TEXT NOT NULL, mint TEXT NOT NULL, day INTEGER NOT NULL, count INTEGER NOT NULL,
        PRIMARY KEY(network,mint,day))''',
    'CREATE TABLE IF NOT EXISTS invest_queue_preempted_items (item_id INTEGER PRIMARY KEY)',
    '''CREATE TABLE IF NOT EXISTS invest_queue_exhaustions (
        item_id INTEGER PRIMARY KEY, releases INTEGER NOT NULL CHECK(releases>0))''',
)


def ensure_schema(conn):
    """Install queue tables within the caller's transaction when one exists."""
    if all(_has_table(conn, table) for table in _SCHEMA_TABLES):
        return
    with write_transaction(conn):
        has_counts = _has_table(conn, 'invest_queue_ref_counts')
        has_unseen = _has_table(conn, 'invest_queue_unseen')
        if has_counts and all(_has_table(conn, table) for table in _SCHEMA_TABLES[1:]):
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
        if not has_counts:
            _migrate_evidence(conn)
        if not has_unseen:
            _migrate_unseen(conn)
        if _has_table(conn, 'invest_queue_preemptions'):
            conn.execute('INSERT OR IGNORE INTO invest_queue_preempted_items SELECT item_id FROM invest_queue_preemptions')
            conn.execute('DROP TABLE invest_queue_preemptions')
        conn.execute('DROP TABLE IF EXISTS invest_queue_revision_leases')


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


def _migrate_unseen(conn):
    conn.execute('''INSERT INTO invest_queue_daily_rollovers
        SELECT q.network,q.mint,CAST(q.created_at/86400 AS INTEGER),count(*) FROM invest_queue_rollovers r
        JOIN invest_queue q ON q.id=r.next_item_id GROUP BY 1,2,3''')
    # The old layout recorded no per-merge priority. Preserve unclaimed evidence as routine.
    rows = conn.execute('''SELECT id,network,mint,tier,due_at,refs,claimed_refs,version-claimed_version
        FROM invest_queue WHERE state IN ('pending','processing') AND version>claimed_version''')
    for item_id, network, mint, tier, due_at, refs, frozen, sources in rows:
        seen = {_wire(ref) for ref in json.loads(frozen or '[]')}
        pending = [ref for ref in json.loads(refs) if _wire(ref) not in seen]
        conn.execute('INSERT INTO invest_queue_unseen VALUES (?,?,?,?,?,?,?,?,?)',
                     (item_id, _ROUTINE, network, mint, 'carried_evidence', _ROUTINE, tier, due_at, _retain_refs((), pending)))
        conn.execute('INSERT INTO invest_queue_unseen_counts VALUES (?,?,?,?,NULL)',
                     (item_id, _ROUTINE, _LEGACY_KIND, sources))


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


def _record_unseen(conn, item_id, identity, kind, priority, tier, due_at, refs):
    bucket = _URGENT if priority <= _URGENT else _ROUTINE
    unseen = conn.execute('SELECT kind,priority,tier,due_at,refs FROM invest_queue_unseen WHERE item_id=? AND bucket=?',
                          (item_id, bucket)).fetchone()
    if unseen:
        old_kind, old_priority, old_tier, old_due, old_refs = unseen
        lead_kind = kind if priority < old_priority else old_kind
        conn.execute('UPDATE invest_queue_unseen SET kind=?,priority=?,tier=?,due_at=?,refs=? WHERE item_id=? AND bucket=?',
                     (lead_kind, min(priority, old_priority), max((tier, old_tier), key=_TIER_RANK.__getitem__),
                      min(due_at, old_due), _retain_refs(json.loads(old_refs), refs), item_id, bucket))
    else:
        conn.execute('INSERT INTO invest_queue_unseen VALUES (?,?,?,?,?,?,?,?,?)',
                     (item_id, bucket, *identity, kind, priority, tier, due_at, _retain_refs((), refs)))
    conn.execute('''INSERT INTO invest_queue_unseen_counts VALUES (?,?,?,1,?)
        ON CONFLICT(item_id,bucket,kind) DO UPDATE SET events=events+1,refs=refs+excluded.refs''',
                 (item_id, bucket, kind, len(refs)))


def _clear_unseen(conn, item_id, bucket):
    for table in ('invest_queue_unseen', 'invest_queue_unseen_counts'):
        conn.execute(f'DELETE FROM {table} WHERE item_id=? AND bucket=?', (item_id, bucket))


def _deferred(conn, network, mint, priority, *, failed_before=None):
    cutoff = '' if failed_before is None else ' AND q.finished_at<?'
    args = (network, mint, _URGENT, priority, _ROUTINE)
    if failed_before is not None:
        args = (*args, failed_before)
    return conn.execute(f'''SELECT q.id,u.bucket,u.kind,u.priority,u.tier,u.due_at,u.refs
        FROM invest_queue_unseen u JOIN invest_queue q ON q.id=u.item_id
        WHERE u.network=? AND u.mint=? AND q.state='failed' AND (u.bucket=? OR ?>=?){cutoff}
        ORDER BY q.finished_at,q.id,u.bucket''', args).fetchall()


def _attach_deferred(conn, item_id, carried):
    for previous, bucket, *_ in carried:
        conn.execute('INSERT INTO invest_queue_deferred_links VALUES (?,?,?)', (previous, bucket, item_id))
        conn.execute('''INSERT INTO invest_queue_ref_counts(item_id,kind,events,refs)
            SELECT ?,kind,events,refs FROM invest_queue_unseen_counts WHERE item_id=? AND bucket=?
            ON CONFLICT(item_id,kind) DO UPDATE SET
                events=events+excluded.events,refs=refs+excluded.refs''', (item_id, previous, bucket))
        _clear_unseen(conn, previous, bucket)


def _seed_pending(conn, identity, *, now, kind, priority, tier, due_at, refs, carried=()):
    accumulated = []
    for _, _, pending_kind, pending_priority, pending_tier, pending_due, pending_refs in carried:
        accumulated = json.loads(_retain_refs(accumulated, json.loads(pending_refs)))
        if pending_priority < priority:
            kind, priority = pending_kind, pending_priority
        tier = max((tier, pending_tier), key=_TIER_RANK.__getitem__)
        due_at = min(due_at, pending_due)
    item_id = conn.execute('''INSERT INTO invest_queue
        (kind,priority,tier,network,mint,refs,version,state,attempts,created_at,due_at)
        VALUES(?,?,?,?,?,?,1,'pending',0,?,?)''',
                           (kind, priority, tier, *identity, _retain_refs(accumulated, refs), now, due_at)).lastrowid
    _attach_deferred(conn, item_id, carried)
    return item_id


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
            carried = _deferred(conn, *identity, priority)
            item_id = _seed_pending(conn, identity, now=now, kind=kind, priority=priority, tier=tier,
                                    due_at=due_at, refs=refs, carried=carried)
        else:
            item_id = previous['id']
            preempt = False
            if priority == 0 and previous['state'] == 'processing' and previous['lease_until'] > now:
                preempt = conn.execute('INSERT OR IGNORE INTO invest_queue_preempted_items VALUES (?)',
                                       (item_id,)).rowcount == 1
            if previous['claimed_version'] is not None:
                _record_unseen(conn, item_id, identity, kind, priority, tier, due_at, refs)
            lead_kind = kind if priority < previous['priority'] else previous['kind']
            lead_priority = min(priority, previous['priority'])
            tier = max((tier, previous['tier']), key=_TIER_RANK.__getitem__)
            due_at = min(due_at, previous['due_at'])
            merged = _retain_refs(previous['refs'], refs)
            # Only one preemption per item. The accumulated expiry attempts survive it.
            release = ",state='pending'," + _CLEAR_LEASE if preempt else ''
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


def _use_rollover(conn, identity, day):
    return conn.execute('''INSERT INTO invest_queue_daily_rollovers VALUES(?,?,?,1)
        ON CONFLICT(network,mint,day) DO UPDATE SET count=count+1 WHERE count<?''',
                        (*identity, day, MAX_DAILY_ROLLOVERS)).rowcount == 1


def _rollover_urgent(conn, unseen, now):
    old_id, network, mint, frozen, kind, priority, tier, due_at, refs = unseen
    if not _use_rollover(conn, (network, mint), int(now // 86400)):
        return
    # Carry the lease snapshot plus urgent unseen evidence. Routine evidence waits for a routine seed.
    rolled_refs = _retain_refs(json.loads(frozen or '[]'), json.loads(refs))
    next_id = conn.execute('''INSERT INTO invest_queue
        (kind,priority,tier,network,mint,refs,version,state,attempts,created_at,due_at)
        VALUES (?,?,?,?,?,?,1,'pending',0,?,?)''',
                           (kind, priority, tier, network, mint, rolled_refs, now, due_at)).lastrowid
    conn.execute('INSERT INTO invest_queue_rollovers VALUES(?,?)', (old_id, next_id))
    conn.execute('''INSERT INTO invest_queue_ref_counts(item_id,kind,events,refs)
        SELECT ?,a.kind,a.events-coalesce(u.events,0),
            CASE WHEN u.events IS NULL THEN a.refs ELSE a.refs-u.refs END
        FROM invest_queue_ref_counts a LEFT JOIN invest_queue_unseen_counts u
        ON u.item_id=a.item_id AND u.kind=a.kind AND u.bucket=?
        WHERE a.item_id=? AND a.events>coalesce(u.events,0)''', (next_id, _ROUTINE, old_id))
    _clear_unseen(conn, old_id, _URGENT)


def _reap(conn, now):
    exhausted = conn.execute(_UNSEEN_URGENT + " AND q.state='processing' AND q.lease_until<=? AND q.attempts+1>=?",
                             (_URGENT, now, MAX_ATTEMPTS)).fetchall()
    expired = conn.execute(f'''UPDATE invest_queue SET attempts=attempts+1,
        state=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END,
        finished_at=CASE WHEN attempts+1>=? THEN ? ELSE NULL END,
        last_error='lease_expired',{_CLEAR_LEASE} WHERE state='processing' AND lease_until<=?''',
                        (MAX_ATTEMPTS, MAX_ATTEMPTS, now, now)).rowcount
    for unseen in exhausted:
        _rollover_urgent(conn, unseen, now)
    return expired


def reap(conn, *, now):
    """Expire leases during background ingestion even when no seat can claim work."""
    now = _clock(now)
    if not _installed(conn):
        return 0
    with write_transaction(conn):
        ensure_schema(conn)
        return _reap(conn, now)


def _reseedable(conn, day):
    # Start from urgent buckets, independent of the size of the terminal queue history.
    return conn.execute('''SELECT DISTINCT u.network,u.mint FROM invest_queue_unseen u
        CROSS JOIN invest_queue failed ON failed.id=u.item_id
        LEFT JOIN invest_queue_daily_rollovers d ON d.network=u.network AND d.mint=u.mint AND d.day=?
        WHERE u.bucket=1 AND failed.state='failed' AND failed.finished_at<? AND coalesce(d.count,0)<?
        AND NOT EXISTS (SELECT 1 FROM invest_queue active
                        WHERE active.network=u.network AND active.mint=u.mint AND active.state IN ('pending','processing'))
        ORDER BY u.network,u.mint''', (day, day * 86400, MAX_DAILY_ROLLOVERS))


def reseed_deferred_urgent(conn, *, now):
    """Create new work for capped urgent evidence once its UTC rollover budget refreshes."""
    now = _clock(now)
    if not _installed(conn):
        return 0
    ensure_schema(conn)
    day = int(now // 86400)
    # Most ingest passes have nothing to reseed. Recheck once under the write lock if work exists.
    with closing(_reseedable(conn, day)) as candidates:
        if candidates.fetchone() is None:
            return 0
    with write_transaction(conn):
        count = 0
        for identity in _reseedable(conn, day).fetchall():
            if not _use_rollover(conn, identity, day):
                continue
            carried = _deferred(conn, *identity, _URGENT, failed_before=day * 86400)
            _, _, kind, priority, tier, due_at, _ = carried[0]
            _seed_pending(conn, identity, now=now, kind=kind, priority=priority, tier=tier,
                          due_at=due_at, refs=(), carried=carried)
            count += 1
        return count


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
                _clear_unseen(conn, item_id, _URGENT)
                _clear_unseen(conn, item_id, _ROUTINE)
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


def release(conn, item_id, lease, *, now, exhausted=False):
    """Release a live lease. Repeated wake exhaustion has its own limit."""
    now = _clock(now)
    authority = _authority(item_id, lease, now)
    if authority is None or not _installed(conn):
        return dict(state='lease_lost')
    with write_transaction(conn):
        if not exhausted:
            changed = conn.execute(f"UPDATE invest_queue SET state='pending',{_CLEAR_LEASE} WHERE {_OWNED}", authority)
            return dict(state='released', id=item_id) if changed.rowcount == 1 else dict(state='lease_lost')
        if not conn.execute(f'SELECT 1 FROM invest_queue WHERE {_OWNED}', authority).fetchone():
            return dict(state='lease_lost')
        ensure_schema(conn)
        conn.execute('''INSERT INTO invest_queue_exhaustions VALUES(?,1)
            ON CONFLICT(item_id) DO UPDATE SET releases=releases+1''', (item_id,))
        releases, = conn.execute('SELECT releases FROM invest_queue_exhaustions WHERE item_id=?', (item_id,)).fetchone()
        failed = releases >= _MAX_EXHAUSTION_RELEASES
        changed = conn.execute(f'''UPDATE invest_queue SET state=?,finished_at=?,last_error=?,{_CLEAR_LEASE}
            WHERE {_OWNED}''', ('failed' if failed else 'pending', now if failed else None, _REVISION_EXHAUSTED, *authority))
        if changed.rowcount != 1:
            raise RuntimeError('queue_release_conflict')
        if failed:
            unseen = conn.execute(_UNSEEN_URGENT + ' AND q.id=?', (_URGENT, item_id)).fetchone()
            if unseen is not None:
                _rollover_urgent(conn, unseen, now)
        return dict(state='failed' if failed else 'released', id=item_id, exhaustion_releases=releases)


CHECK_CONCLUSIONS = ('no_material_change', 'escalate')
MAX_CHECKED = 20
MAX_CHECKED_TEXT = 128


def _work(conn, item, now, thesis_seq, check):
    def missing(field, issue, message):
        return None, dict(state='work_not_done', field=field, issue=issue, message=message,
                          required_tier=item['claimed_tier'], baseline_seq=item['baseline_seq'])

    if item['claimed_tier'] == 'health_check':
        if not isinstance(check, dict):
            return missing('check', 'check_required',
                           'Pass check={"conclusion":"no_material_change","checked":["positions reviewed"]}; '
                           'use "escalate" when deeper review is needed.')
        if check.get('conclusion') not in CHECK_CONCLUSIONS:
            return missing('check.conclusion', 'check_conclusion_invalid',
                           'Use "no_material_change" or "escalate".')
        checked = check.get('checked')
        if not isinstance(checked, list) or not 1 <= len(checked) <= MAX_CHECKED:
            return missing('check.checked', 'checked_list_invalid',
                           f'Pass a list of 1 to {MAX_CHECKED} short strings naming what you checked.')
        for index, entry in enumerate(checked):
            if not _text(entry, MAX_CHECKED_TEXT):
                return missing(f'check.checked[{index}]', 'checked_entry_invalid',
                               f'Each entry must be a non-blank string of at most {MAX_CHECKED_TEXT} characters.')
        return dict(thesis_seq=None, conclusion=check['conclusion'], checked=checked), None
    if not _integer(thesis_seq, 1):
        return missing('thesis_seq', 'revision_required',
                       'Save the matching-tier thesis with invest_thesis_write, then pass the returned integer seq.')
    if thesis_seq <= item['baseline_seq']:
        return missing('thesis_seq', 'revision_at_or_below_baseline',
                       'Pass a saved thesis sequence above baseline_seq for this lease.')
    revision = T.revision(conn, item['network'], item['mint'], thesis_seq)
    if revision is None:
        return missing('thesis_seq', 'revision_missing_for_coin',
                       'Pass the saved sequence for the exact network and mint in this lease.')
    if not item['claimed_at'] < revision['at']:
        return missing('thesis_seq', 'revision_before_claim',
                       'Save the matching-tier revision after this claim, then pass its sequence.')
    if not revision['at'] <= now:
        return missing('thesis_seq', 'revision_after_now',
                       'The revision timestamp is after the current tool time. Read the saved thesis and retry when current.')
    if revision['doc'].get('review_tier') != item['claimed_tier']:
        return missing('thesis_seq', 'revision_wrong_tier',
                       'Save a revision with review_tier equal to required_tier and pass its sequence.')
    return dict(thesis_seq=thesis_seq, conclusion='revised'), None


def complete(conn, item_id, lease, *, now, thesis_seq=None, check=None):
    """Record a review and close only the work captured by the caller's live lease."""
    now = _clock(now)
    authority = _authority(item_id, lease, now)
    if authority is None or not _installed(conn):
        return dict(state='lease_lost')
    with write_transaction(conn):
        ensure_schema(conn)
        item = _item(conn.execute(_ITEMS + ' WHERE ' + _OWNED, authority).fetchone())
        if item is None:
            return dict(state='lease_lost')
        checked, refusal = _work(conn, item, now, thesis_seq, check)
        if refusal is not None:
            return refusal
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


def _deferred_count(conn, bucket):
    if not _has_table(conn, 'invest_queue_unseen'):
        return 0
    return conn.execute('''SELECT count(*) FROM invest_queue_unseen u CROSS JOIN invest_queue q ON q.id=u.item_id
                          WHERE u.bucket=? AND q.state='failed' ''', (bucket,)).fetchone()[0]


def deferred_urgent(conn):
    """Count urgent evidence buckets still deferred in the journal without writing it."""
    return _deferred_count(conn, _URGENT)


def stats(conn, now):
    now = _clock(now)
    states = ('pending', 'processing', 'completed', 'failed')
    report = dict.fromkeys(states, 0)
    report.update(oldest_pending_age_s=None, oldest_due_lag_s=None, reviews_last_hour=0, deferred_urgent=0, deferred_routine=0,
                  last_ingest_at=None, ingest_lag_s=None, failed_revision_exhaustion=0)
    if not _installed(conn):
        return report
    pending, processing, completed, failed, oldest, due, reviews, ingest, exhausted = conn.execute('''SELECT
        count(*) FILTER(WHERE state='pending'), count(*) FILTER(WHERE state='processing'),
        count(*) FILTER(WHERE state='completed'), count(*) FILTER(WHERE state='failed'),
        min(created_at) FILTER(WHERE state='pending'), min(due_at) FILTER(WHERE state='pending' AND due_at<=?),
        (SELECT count(*) FROM invest_reviews WHERE at>? AND at<=?),
        (SELECT max(at) FROM invest_cursors),
        count(*) FILTER(WHERE state='failed' AND last_error=?) FROM invest_queue''',
        (now, now - 3600., now, _REVISION_EXHAUSTED)).fetchone()
    report.update(zip(states, (pending, processing, completed, failed)))
    report.update(oldest_pending_age_s=None if oldest is None else max(0., now - oldest),
                  oldest_due_lag_s=None if due is None else now - due, reviews_last_hour=reviews,
                  last_ingest_at=ingest, ingest_lag_s=None if ingest is None else max(0., now - ingest),
                  failed_revision_exhaustion=exhausted)
    report.update(deferred_urgent=deferred_urgent(conn), deferred_routine=_deferred_count(conn, _ROUTINE))
    return report
