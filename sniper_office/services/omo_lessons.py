"""Decision-linked observations and evaluation for Fast Omo's lesson book."""

import json

from ..desk import chains


MODES = ('off', 'shadow', 'live')
FEATURE_VERSION = 1
SCORABLE = frozenset(('buyers_lead_5m', 'sellers_lead_5m', 'buyers_lead_1h', 'sellers_lead_1h',
                      'volume_rising', 'volume_fading', 'story', 'no_story', 'trader_flow'))
TAGS = SCORABLE | {'chase_5m', 'falsifier_exit', 'people_check'}


def _immutable(table, *unique_keys):
    match = ' OR '.join('(' + ' AND '.join(f'{key}=NEW.{key}' for key in keys) + ')' for keys in unique_keys)
    return f'''
CREATE TRIGGER IF NOT EXISTS {table}_immutable_update BEFORE UPDATE ON {table}
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER IF NOT EXISTS {table}_immutable_delete BEFORE DELETE ON {table}
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER IF NOT EXISTS {table}_immutable_insert BEFORE INSERT ON {table}
WHEN EXISTS (SELECT 1 FROM {table} WHERE {match})
BEGIN SELECT RAISE(IGNORE); END;
'''


SCHEMA = '''
CREATE TABLE IF NOT EXISTS omo_lessons(
    id INTEGER PRIMARY KEY, source TEXT NOT NULL UNIQUE, cycle_id INTEGER NOT NULL, at REAL,
    topic TEXT NOT NULL, note TEXT NOT NULL, tags TEXT NOT NULL, stance TEXT,
    network TEXT, mint TEXT, pool TEXT, order_id TEXT
);
CREATE INDEX IF NOT EXISTS omo_lessons_cycle ON omo_lessons(cycle_id, id);
CREATE TABLE IF NOT EXISTS omo_rules(
    id INTEGER PRIMARY KEY, created_at REAL NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('note','dedup','general')),
    parents TEXT NOT NULL, source_key TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS omo_rule_versions(
    rule_id INTEGER NOT NULL, version INTEGER NOT NULL, at REAL NOT NULL, topic TEXT NOT NULL, note TEXT NOT NULL,
    required TEXT NOT NULL, optional TEXT NOT NULL, disqualifiers TEXT NOT NULL,
    chains TEXT NOT NULL, chain_reason TEXT, stance TEXT NOT NULL CHECK(stance IN ('favor','avoid')),
    horizon_min INTEGER NOT NULL CHECK(horizon_min IN (15,60)), category TEXT NOT NULL, sources TEXT NOT NULL,
    PRIMARY KEY(rule_id, version)
);
CREATE INDEX IF NOT EXISTS omo_rule_versions_at ON omo_rule_versions(at, rule_id);
CREATE TABLE IF NOT EXISTS omo_rule_events(
    id INTEGER PRIMARY KEY, rule_id INTEGER NOT NULL, at REAL NOT NULL, status TEXT NOT NULL,
    reason TEXT, merged_into INTEGER
);
CREATE INDEX IF NOT EXISTS omo_rule_events_rule ON omo_rule_events(rule_id, id);
CREATE TABLE IF NOT EXISTS omo_lesson_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
''' + _immutable('omo_lessons', ('id',), ('source',)) + _immutable('omo_rules', ('id',), ('source_key',)) + _immutable(
    'omo_rule_versions', ('rule_id', 'version')) + _immutable('omo_rule_events', ('id',))


def _json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


def _example(doc, label):
    if not isinstance(label, str) or not label:
        return None, None, None, None
    eligible = [row for row in doc.get('verdicts', ()) if isinstance(row, dict)
                and chains.valid_chain(row.get('network')) and chains.valid_address(row.get('mint'))]
    matches = [row for row in eligible if row.get('model_symbol') == label]
    if not matches:
        matches = [row for row in eligible if row.get('symbol') == label]
    identities = {(row['network'], row['mint'], row.get('pool')) for row in matches}
    if len(identities) != 1:
        return None, None, None, None
    network, mint, pool = next(iter(identities))
    requests = {row['request_id'] for row in doc.get('orders', ()) if isinstance(row, dict)
                and row.get('network') == network and chains.same_address(row.get('mint'), mint)
                and isinstance(row.get('request_id'), str) and row['request_id']
                and (row.get('pool') is None or chains.same_address(row['pool'], pool))}
    return network, mint, pool, next(iter(requests)) if len(requests) == 1 else None


def record(conn, doc, now):
    """Append raw observations once per cycle and ordinal."""
    if doc.get('stalk') or doc.get('kind') == 'stalk' or any(
            isinstance(trigger, dict) and trigger.get('kind') == 'stalk' for trigger in doc.get('triggers', ())):
        return []
    cycle_id = doc['id']
    if type(cycle_id) is not int or cycle_id < 1:
        raise ValueError('lesson_cycle_invalid')
    ids = []
    with conn:
        for index, item in enumerate(doc.get('remember', ())):
            if not isinstance(item, dict):
                continue
            topic, note = item.get('topic'), item.get('note')
            if not isinstance(topic, str) or not topic.strip() or not isinstance(note, str) or not note.strip():
                continue
            source = f'cycle:{cycle_id}:{index}'
            identity = _example(doc, item.get('example'))
            conn.execute('''INSERT OR IGNORE INTO omo_lessons(source,cycle_id,at,topic,note,tags,network,mint,pool,order_id)
                            VALUES(?,?,?,?,?,?,?,?,?,?)''',
                         (source, cycle_id, now, topic, note, '[]', *identity))
            ids.append(conn.execute('SELECT id FROM omo_lessons WHERE source=?', (source,)).fetchone()[0])
    return ids


def backfill(conn):
    """Import the legacy store once, leaving unavailable identity or time null."""
    with conn:
        claimed = conn.execute("INSERT OR IGNORE INTO omo_lesson_state VALUES('backfill_v1','done')").rowcount
        if not claimed:
            return 0
        return conn.execute('''INSERT OR IGNORE INTO omo_lessons(source,cycle_id,at,topic,note,tags)
            SELECT 'legacy:'||m.topic||':'||m.cycle_id,m.cycle_id,
                   COALESCE(json_extract(CASE WHEN json_valid(c.payload) THEN c.payload END,'$.completed_at'),c.at),
                   m.topic,m.note,'[]'
            FROM memory m LEFT JOIN cycles c ON c.id=m.cycle_id ORDER BY m.cycle_id,m.rowid''').rowcount
