"""Bounded per-token decision history from the Omo journal."""
import json
import math

from ..desk import chains as CH

RETENTION = 90 * 86400
KEEP = 5
SCHEMA = '''
CREATE TABLE IF NOT EXISTS omo_dossiers(
    network TEXT NOT NULL, mint TEXT NOT NULL, cycle_id INTEGER NOT NULL,
    at REAL NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(network,mint,cycle_id)
);
CREATE INDEX IF NOT EXISTS omo_dossiers_at ON omo_dossiers(at);
CREATE TABLE IF NOT EXISTS omo_dossier_cursor(last_cycle INTEGER NOT NULL);
'''


def _identity(row):
    network, mint = row.get('network'), row.get('mint')
    if CH.valid_chain(network) and CH.valid_address(mint):
        return network, mint.lower() if mint.startswith('0x') and '::' not in mint else mint
    return None


def observation(market):
    flow = market.get('flow') or {}
    volume = flow.get('volume_usd')
    trades = (flow.get('txns') or {}).get('h1') or {}
    return dict(price_at=market.get('market_fetched_at'), price_usd=market.get('price_usd'),
                flow=dict(volume_1h_usd=volume.get('h1') if isinstance(volume, dict) else None,
                          buys_1h=trades.get('buys'), sells_1h=trades.get('sells')))


def _store(conn, cycle):
    observations = {_identity(row): row for row in cycle.get('candidate_observations', [])}
    orders = {_identity(row): row for row in cycle.get('orders', [])}
    for identity, current in observations.items():
        if not identity:
            continue
        for cycle_id, raw in conn.execute('SELECT cycle_id,payload FROM omo_dossiers WHERE network=? AND mint=?',
                                          identity).fetchall():
            entry = json.loads(raw)
            later = _later(entry, current, current.get('pool'), cycle.get('completed_at') or cycle['at'])
            if later:
                entry['later'] = later
                conn.execute('UPDATE omo_dossiers SET payload=? WHERE network=? AND mint=? AND cycle_id=?',
                             (json.dumps(entry), *identity, cycle_id))

    for verdict in cycle.get('verdicts', []):
        identity = _identity(verdict)
        if not identity:
            continue
        entry = {key: verdict.get(key) for key in ('status', 'reason', 'entry', 'invalidation', 'pool')}
        evidence = observations.get(identity, {})
        entry.update(at=cycle.get('completed_at') or cycle['at'], cycle_id=cycle['id'],
                     market={key: evidence[key] for key in ('price_at', 'price_usd', 'flow') if key in evidence})
        if identity in orders:
            entry['order'] = {key: orders[identity].get(key) for key in ('state', 'reason', 'request_id')}
        conn.execute('INSERT OR IGNORE INTO omo_dossiers VALUES(?,?,?,?,?)',
                     (*identity, cycle['id'], entry['at'], json.dumps(entry)))
        conn.execute('''DELETE FROM omo_dossiers WHERE network=? AND mint=? AND cycle_id NOT IN
                        (SELECT cycle_id FROM omo_dossiers WHERE network=? AND mint=?
                         ORDER BY cycle_id DESC LIMIT ?)''', (*identity, *identity, KEEP))


def sync(conn, now):
    """Index terminal journal rows incrementally, including the pre-dossier history."""
    cursor = conn.execute('SELECT last_cycle FROM omo_dossier_cursor').fetchone()
    last = cursor[0] if cursor else 0
    with conn:
        conn.execute('DELETE FROM omo_dossiers WHERE at<?', (now - RETENTION,))
        rows = conn.execute('SELECT id, payload FROM cycles WHERE id>? AND at>=? ORDER BY id LIMIT 500',
                            (last, now - RETENTION)).fetchall()
        for cycle_id, raw in rows:
            cycle = json.loads(raw)
            if cycle.get('state') == 'running':
                break
            _store(conn, cycle)
            last = cycle_id
        conn.execute('DELETE FROM omo_dossier_cursor')
        conn.execute('INSERT INTO omo_dossier_cursor VALUES(?)', (last,))


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _later(entry, current, pool, now):
    before = entry['market']
    observed = current.get('price_at')
    if (CH.same_address(entry['pool'], pool) and _positive(observed)
            and max(entry['at'], (entry.get('later') or {}).get('price_at') or 0) < observed <= now):
        later = dict(current)
        for field, base, mark in (
            ('return_pct', before.get('price_usd'), current.get('price_usd')),
            ('volume_1h_change_pct', (before.get('flow') or {}).get('volume_1h_usd'),
             (current.get('flow') or {}).get('volume_1h_usd')),
        ):
            if _positive(base) and type(mark) in (int, float) and math.isfinite(mark) and mark >= 0:
                change = (mark / base - 1) * 100
                if math.isfinite(change):
                    later[field] = change
        return later
    return None


def read(conn, candidates, now):
    dossiers = []
    for candidate in candidates:
        identity = _identity(candidate)
        if not identity:
            continue
        current = observation(candidate.get('market') or {})
        calls = []
        for raw, review in conn.execute('''SELECT d.payload, r.payload FROM omo_dossiers d
                                           LEFT JOIN omo_reviews r ON r.cycle_id=d.cycle_id
                                           AND r.network=d.network AND r.mint=?
                                           WHERE d.network=? AND d.mint=? AND d.at BETWEEN ? AND ?
                                           ORDER BY d.cycle_id DESC LIMIT ?''',
                                        (candidate['mint'], *identity, now - RETENTION, now, KEEP)):
            entry = json.loads(raw)
            later = _later(entry, current, candidate.get('pool'), now)
            if later:
                entry['later'] = later
            if review:
                payload = json.loads(review)
                marks = {key: mark['return_pct'] for key, mark in payload['marks'].items()
                         if mark.get('at') is not None and mark['at'] <= now and mark.get('return_pct') is not None}
                if marks and CH.same_address(entry['pool'], payload.get('pool')):
                    entry['review_returns_pct'] = marks
            calls.append(entry)
        if calls:
            dossiers.append(dict(network=identity[0], mint=identity[1], calls=calls))
    return dossiers
