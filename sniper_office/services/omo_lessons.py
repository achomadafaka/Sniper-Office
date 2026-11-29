"""Decision-linked observations and evaluation for Fast Omo's lesson book."""

import json
import math

from ..desk import chains
from .omo_misses import WINDOW


MODES = ('off', 'shadow', 'live')
FEATURE_VERSION = 1
SCORABLE = frozenset(('buyers_lead_5m', 'sellers_lead_5m', 'buyers_lead_1h', 'sellers_lead_1h',
                      'volume_rising', 'volume_fading', 'story', 'no_story', 'trader_flow'))
TAGS = SCORABLE | {'chase_5m', 'falsifier_exit', 'people_check'}
CATEGORIES = ('direction', 'execution', 'exit_timing', 'risk_avoidance')
SCORED_CATEGORIES = CATEGORIES[:2]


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


def _number(value, *, nonnegative=False):
    try:
        return type(value) in (int, float) and math.isfinite(value) and (not nonnegative or value >= 0)
    except OverflowError:
        return False


def _rows(value):
    return value if isinstance(value, (tuple, list)) else ()


def _dict(value):
    return value if isinstance(value, dict) else {}


def _tags(values, *, strict=False):
    if not isinstance(values, (tuple, list)):
        return None if strict else []
    known = [value for value in values[:32] if isinstance(value, str) and value in TAGS]
    if strict and len(known) != len(values):
        return None
    return list(dict.fromkeys(known))


def _text(value, max_chars):
    return value.strip()[:max_chars] if isinstance(value, str) else ''


def features(doc, index, decided_at):
    """Deterministic features of one frozen pre-model observation and receipt."""
    result = dict.fromkeys(SCORABLE)
    observations = _rows(doc.get('candidate_observations'))
    receipts = _rows(doc.get('evidence_receipts'))
    if 0 <= index < len(observations):
        ctx = _dict(_dict(observations[index]).get('held_entry_context'))
        at = ctx.get('at')
        if _number(at) and _number(decided_at) and 0 <= decided_at - at <= WINDOW:
            for period, floor in (('5m', 20), ('1h', 100)):
                buys, sells = (ctx.get(f'{side}_{period}') for side in ('buys', 'sells'))
                if _number(buys, nonnegative=True) and _number(sells, nonnegative=True):
                    enough = buys + sells >= floor
                    result[f'buyers_lead_{period}'] = enough and buys >= 1.5 * sells
                    result[f'sellers_lead_{period}'] = enough and sells >= 1.5 * buys
            vol_5m, vol_1h = (ctx.get(f'volume_{period}_usd') for period in ('5m', '1h'))
            if _number(vol_5m, nonnegative=True) and _number(vol_1h, nonnegative=True):
                result['volume_rising'] = vol_5m * 12 >= 1.5 * vol_1h > 0
                result['volume_fading'] = vol_5m * 12 <= .5 * vol_1h
    if 0 <= index < len(receipts):
        receipt = _dict(receipts[index])
        count = receipt.get('story_matches')
        if type(count) is int and count >= 0:
            result['story'], result['no_story'] = count >= 1, count == 0
        flow = _dict(receipt.get('flow_60m'))
        if flow.get('state') == 'known' and _number(flow.get('buys'), nonnegative=True):
            result['trader_flow'] = flow['buys'] >= 1
    return result


def _scorable(version):
    required = set(version['required'])
    return (version['category'] in SCORED_CATEGORIES and len(required) >= 2
            and required | set(version['disqualifiers']) <= SCORABLE)


def hypothesis(item):
    """Validate a proposal. Unsupported features may survive as qualitative advice."""
    item = _dict(item)
    topic, note = _text(item.get('topic'), 64), _text(item.get('note'), 400)
    required, optional, disqualifiers = (_tags(item.get(key, []), strict=True)
                                         for key in ('required', 'optional', 'disqualifiers'))
    scopes = item.get('chains')
    chain_reason = _text(item.get('chain_reason'), 200)
    stance, horizon, category = (item.get(key) for key in ('stance', 'horizon_min', 'category'))
    if (not topic or not note or required is None or optional is None or disqualifiers is None
            or set(required) & set(disqualifiers) or not isinstance(scopes, list) or not scopes
            or len(scopes) > 20 or stance not in ('favor', 'avoid') or type(horizon) is not int
            or horizon not in (15, 60) or category not in CATEGORIES):
        return None
    if scopes == ['*']:
        if not chain_reason:
            return None
    elif not all(chains.valid_chain(chain) for chain in scopes):
        return None
    if category in SCORED_CATEGORIES and set(required + disqualifiers) <= SCORABLE and len(required) < 2:
        return None
    doc = dict(topic=topic, note=note, required=required, optional=optional, disqualifiers=disqualifiers,
               chains=list(dict.fromkeys(scopes)), chain_reason=chain_reason or None,
               stance=stance, horizon_min=horizon, category=category)
    return dict(doc, scorable=_scorable(doc))


def match(version, network, feats):
    if not version or not _scorable(version):
        return None
    scopes = version['chains']
    if network not in scopes and not (scopes == ['*'] and version.get('chain_reason')):
        return None
    required = version['required']
    if all(feats.get(tag) is True for tag in required) and all(
            feats.get(tag) is False for tag in version['disqualifiers']):
        return required
    return None


def remember_fields(item, verdicts):
    """Keep bounded fields with a uniquely bound example; never trust a supplied chain."""
    result = dict(tags=_tags(item.get('tags'))[:4])
    label = item.get('example')
    if _example({'verdicts': verdicts}, label)[0] is not None:
        result['example'] = label
    for key in ('required', 'optional', 'disqualifiers'):
        if key in item and (tags := _tags(item[key], strict=True)) is not None:
            result[key] = tags
        elif key in ('required', 'disqualifiers') and key in item:
            # An invalid condition must not disappear and widen a rule.
            result[key] = None
    if item.get('stance') in ('favor', 'avoid'):
        result['stance'] = item['stance']
    if type(item.get('horizon_min')) is int and item['horizon_min'] in (15, 60):
        result['horizon_min'] = item['horizon_min']
    if item.get('category') in CATEGORIES:
        result['category'] = item['category']
    return result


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


def _insert_rule(conn, proposal, now, *, origin, parents, source_key, sources):
    cur = conn.execute('INSERT OR IGNORE INTO omo_rules(created_at,origin,parents,source_key) VALUES(?,?,?,?)',
                       (now, origin, _json(parents), source_key))
    if not cur.rowcount:
        return None
    rule_id = cur.lastrowid
    conn.execute('''INSERT INTO omo_rule_versions(rule_id,version,at,topic,note,required,optional,disqualifiers,
                    chains,chain_reason,stance,horizon_min,category,sources) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                 (rule_id, 1, now, proposal['topic'], proposal['note'], _json(proposal['required']),
                  _json(proposal['optional']), _json(proposal['disqualifiers']), _json(proposal['chains']),
                  proposal.get('chain_reason'), proposal['stance'], proposal['horizon_min'], proposal['category'], _json(sources)))
    return rule_id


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
            stance = item.get('stance') if item.get('stance') in ('favor', 'avoid') else None
            cur = conn.execute('''INSERT OR IGNORE INTO omo_lessons(source,cycle_id,at,topic,note,tags,stance,network,mint,pool,order_id)
                                  VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                               (source, cycle_id, now, topic, note, _json(_tags(item.get('tags'))[:4]), stance, *identity))
            lesson_id = conn.execute('SELECT id FROM omo_lessons WHERE source=?', (source,)).fetchone()[0]
            ids.append(lesson_id)
            if cur.rowcount and identity[0] and (version := hypothesis(dict(item, chains=[identity[0]]))):
                _insert_rule(conn, version, now, origin='note', parents=[], source_key=source, sources=[lesson_id])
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
