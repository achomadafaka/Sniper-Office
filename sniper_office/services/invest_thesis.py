"""Append-only Investor Omo theses with claim-level evidence and review deadlines."""

import json
import math
import re

from ..store import canonical_json, write_transaction
from . import invest_receipts as R
from .omo_dossiers import _identity


CLASSES = ('tech', 'narrative', 'meme', 'speculative', 'unknown')
LABELS = ('verified_fact', 'directly_tested', 'team_claim', 'third_party_claim', 'inference', 'speculation', 'contradicted')
STATUSES = ('strengthening', 'intact', 'weakened', 'uncertain', 'invalidated')
IMPORTANCE = ('minor', 'material', 'critical')
STRATEGIES = ('trade', 'investment')
ACTIONS = ('watch', 'buy', 'hold', 'exit')
READINESS = ('researching', 'watch', 'ready_trade', 'ready_invest')
LIFETIME_S = {topic: days * 86400 for topic, days in dict(
    deployed=180, audited=180, team=90, tokenomics=30, product=30, roadmap=30, partnership=7,
    catalyst=3, liquidity=1, trader_position=1, other=14).items()}
PASSAGE_MIN = 20
TEXT_MAX = 600
LIST_MAX = 40
DOC_MAX_BYTES = 65536

_FIRM = ('strengthening', 'intact')
_OPEN_LABELS = ('inference', 'speculation', 'contradicted')
_DURABLE_DETAILS = {'product_existence': 'product', 'tokenomics_design': 'tokenomics'}
_TRADER_KINDS = ('fomo_thesis', 'trader_signal')
_SUPPORT_FIELDS = ('passage', 'observation', 'chain_query')
_CLAIM_FIELDS = ('id', 'text', 'label', 'topic', 'importance', 'scope', 'compared_to', 'citations',
                 'test_receipt', 'status', 'review_by', 'detail')
_DDL = (
    '''CREATE TABLE IF NOT EXISTS invest_theses(
        network TEXT NOT NULL, mint TEXT NOT NULL, seq INTEGER NOT NULL, at REAL NOT NULL,
        actor_id TEXT NOT NULL, class TEXT NOT NULL, strategy TEXT NOT NULL, action TEXT NOT NULL,
        readiness TEXT NOT NULL, conviction INTEGER, reason TEXT NOT NULL, doc TEXT NOT NULL,
        PRIMARY KEY(network,mint,seq))''',
    '''CREATE TRIGGER IF NOT EXISTS invest_theses_immutable_update BEFORE UPDATE ON invest_theses
        BEGIN SELECT RAISE(ABORT, 'append_only'); END''',
    '''CREATE TRIGGER IF NOT EXISTS invest_theses_immutable_delete BEFORE DELETE ON invest_theses
        BEGIN SELECT RAISE(ABORT, 'append_only'); END''',
    '''CREATE TRIGGER IF NOT EXISTS invest_theses_immutable_insert BEFORE INSERT ON invest_theses
        WHEN EXISTS (SELECT 1 FROM invest_theses WHERE network=NEW.network AND mint=NEW.mint AND seq=NEW.seq)
        BEGIN SELECT RAISE(ABORT, 'append_only'); END''',
)


class _Invalid(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise _Invalid(reason)


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= TEXT_MAX and bool(value.strip())


def _time(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _doc_bytes(doc):
    try:
        encoded = canonical_json(doc)
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise _Invalid('revision_invalid:doc') from None
    _require(len(encoded) <= DOC_MAX_BYTES, 'revision_invalid:doc')
    return encoded


def _list(doc, field):
    rows = doc.get(field, [])
    _require(isinstance(rows, list) and len(rows) <= LIST_MAX, 'revision_invalid:' + field)
    return rows


def _row_map(rows, *, prefix, field):
    items = {}
    for row in rows:
        key = row.get('id') if isinstance(row, dict) else None
        _require(_text(key) and re.fullmatch(prefix + r'[1-9][0-9]*', key) and key not in items,
                 'revision_invalid:' + field)
        items[key] = row
    return items


def _project_identity(identity):
    key = _identity(identity) if isinstance(identity, dict) else None
    _require(key is not None, 'revision_invalid:identity')
    doc = dict(network=key[0], mint=key[1])
    for field in ('name', 'ticker', 'site', 'repo'):
        if identity.get(field) is not None:
            _require(_text(identity[field]), 'revision_invalid:identity.' + field)
            doc[field] = identity[field]
    accounts = _list(identity, 'accounts')
    _require(all(map(_text, accounts)), 'revision_invalid:identity.accounts')
    if accounts:
        doc['accounts'] = accounts
    return doc


def _refs(doc):
    if isinstance(doc, list):
        for item in doc:
            yield from _refs(item)
    elif isinstance(doc, dict):
        for field, value in doc.items():
            if field in ('observation', 'chain_query'):
                continue
            if field in ('receipt', 'test_receipt', 'thesis_receipt') and _text(value):
                yield value
            elif field in ('receipts', 'restates'):
                values = value if isinstance(value, list) else (value,)
                yield from (item for item in values if _text(item))
            else:
                yield from _refs(value)


def _observation_matches(value, observation):
    if not isinstance(observation, dict) or set(observation) != {'path', 'value'}:
        return False
    path = observation['path']
    if isinstance(path, str):
        path = path.split('.') if path else []
    if not isinstance(path, list) or not 0 < len(path) <= LIST_MAX:
        return False
    for key in path:
        if isinstance(value, dict) and isinstance(key, str) and key in value:
            value = value[key]
        elif isinstance(value, list) and type(key) is int and 0 <= key < len(value):
            value = value[key]
        else:
            return False
    return canonical_json(value) == canonical_json(observation['value'])


def _citation(item, *, subject, identity, evidence, paths):
    _require(isinstance(item, dict) and _text(item.get('receipt')), 'revision_invalid:citations')
    key = item['receipt']
    reason = f'citation_invalid:{subject}:{key}'
    receipt = evidence[key]
    supplied = [field for field in _SUPPORT_FIELDS if field in item]
    _require(item.get('stance') in ('supports', 'contradicts') and len(supplied) == 1
             and _text(item.get('proves')) and _text(item.get('does_not_prove')), reason)
    field = supplied[0]
    value = item[field]
    if field == 'passage':
        _require(_text(value) and len(value) >= PASSAGE_MIN and value in (receipt.get('extract') or ''), reason)
    elif field == 'observation':
        _require(_observation_matches(receipt.get('structured'), value), reason)
    else:
        _require(receipt.get('kind') == 'chain' and canonical_json(receipt.get('query')) == canonical_json(value)
                 and _text(item.get('relation')), reason)
    observed = receipt.get('observed_at')
    basis = receipt.get('observed_basis', 'unknown')
    if 'date_passage' in item:
        observed = R.dated_observed_at(receipt.get('extract'), item['date_passage'])
        _require(observed is not None, reason)
        basis = 'dated_passage'
    restates = item.get('restates')
    restates = [restates] if isinstance(restates, str) else restates if restates is not None else []
    _require(isinstance(restates, list) and len(restates) <= LIST_MAX
             and all(_text(other) and other in evidence and other != key for other in restates), reason)
    result = {name: item[name] for name in ('receipt', 'stance', field, 'proves', 'does_not_prove', 'relation', 'date_passage')
              if name in item}
    if restates:
        result['restates'] = list(dict.fromkeys(restates))
    result.update(about=R.about(receipt, identity), binding=R.binding_of(receipt, identity),
                  source_type=R.source_type(receipt, identity, verified_paths=paths),
                  observed_at=observed, observed_basis=basis, retrieved_at=receipt['retrieved_at'])
    return result


def _groups(evidence, keys, citations):
    keys = set(keys)
    for item in citations:
        keys.update(item.get('restates', ()))
    parents = {key: key for key in keys}

    def root(key):
        while key != parents[key]:
            key = parents[key]
        return key

    def merge(left, right):
        parents[root(right)] = root(left)

    owners = {}
    for key in sorted(keys):
        receipt = evidence[key]
        for field in ('publisher', 'content_root'):
            if value := receipt.get(field):
                merge(key, owners.setdefault((field, value), key))
    for item in citations:
        for other in item.get('restates', ()):
            merge(item['receipt'], other)
    return {key: root(key) for key in keys}


def _identity_evidence(evidence, identity, citations):
    witnesses = [(kind, path, key) for key, receipt in evidence.items()
                 for kind, path in R.identity_paths((receipt,), identity).items()]
    groups = _groups(evidence, set(evidence), citations)
    verified = any(kind != other_kind and path != other_path and groups[key] != groups[other]
                   for i, (kind, path, key) in enumerate(witnesses)
                   for other_kind, other_path, other in witnesses[:i])
    return verified, {path for _, path, _ in witnesses}


def _label_valid(claim, citations, evidence):
    label = claim['label']
    cid = claim['id']
    if label == 'directly_tested':
        key = claim.get('test_receipt')
        _require(any((key is None or item['receipt'] == key) and item['about'] == 'coin' and item['stance'] == 'supports'
                     and evidence[item['receipt']].get('kind') == 'product_test' for item in citations),
                 'directly_tested_needs_product_receipt:' + cid)
        return
    if label in ('inference', 'speculation'):
        return
    if label == 'verified_fact':
        valid = any(item['about'] == 'coin' and item['stance'] == 'supports'
                    and (item['binding'] == 'associates' or 'chain_query' in item) for item in citations)
    elif label == 'team_claim':
        valid = any(item['source_type'] == 'primary' and item['stance'] == 'supports' for item in citations)
    elif label == 'third_party_claim':
        valid = any(item['source_type'] in ('secondary', 'aggregator', 'trader') and item['stance'] == 'supports'
                    for item in citations)
    else:
        valid = any(item['stance'] == 'contradicts' for item in citations)
    _require(valid, 'label_unsupported:' + cid)


def _latest_time(values):
    return max((value for value in values if _time(value)), default=None)


def _qualifies(item, now):
    return item['stance'] == 'supports' and item['about'] in ('coin', 'mentions') and _time(item['observed_at']) and item['observed_at'] <= now


def _clean_citation(item):
    return {field: item[field] for field in ('receipt', 'stance', *_SUPPORT_FIELDS, 'relation', 'restates',
                                            'date_passage', 'proves', 'does_not_prove') if field in item}


def _claim_fields(row):
    doc = {field: row[field] for field in _CLAIM_FIELDS if field in row}
    doc['citations'] = [_clean_citation(item) for item in row.get('citations', [])]
    return doc


def _claim(row, *, before, explanations, identity, evidence, paths, now):
    cid = row['id']
    for field, options in dict(label=LABELS, topic=LIFETIME_S, importance=IMPORTANCE,
                               scope=('subject', 'comparative'), status=STATUSES).items():
        value = row.get(field)
        _require(isinstance(value, str) and value in options, f'revision_invalid:claims.{field}')
    _require(_text(row.get('text')), 'revision_invalid:claims.text')
    if row.get('detail') is not None:
        detail = row['detail']
        _require(isinstance(detail, str) and _DURABLE_DETAILS.get(detail) == row['topic'], 'revision_invalid:claims.detail')
    target = identity
    if row['scope'] == 'comparative':
        target = _project_identity(row.get('compared_to'))
        _require(_identity(target) != _identity(identity), 'revision_invalid:claims.compared_to')
    elif row.get('compared_to') is not None:
        raise _Invalid('revision_invalid:claims.compared_to')
    if before:
        _require(all(row.get(field) == before.get(field) for field in ('topic', 'scope', 'detail')),
                 'claim_repurposed:' + cid)
        if row['scope'] == 'comparative':
            _require(_identity(target) == _identity(before['compared_to']), 'claim_repurposed:' + cid)
    target_paths = paths if target is identity else _identity_evidence(evidence, target, ())[1]
    citations = [_citation(item, subject=cid, identity=target, evidence=evidence, paths=target_paths)
                 for item in _list(row, 'citations')]
    _require(all(item['about'] != 'other' for item in citations) or row['scope'] == 'comparative',
             'receipt_other_subject:' + cid)
    _label_valid(row, citations, evidence)
    summary = _claim_fields(dict(row, citations=citations))
    if row['scope'] == 'comparative':
        summary['compared_to'] = target
    _require((before and summary == _claim_fields(before)) or cid in explanations, 'claim_change_unexplained:' + cid)
    before = before or {}
    prior_support = before if row['text'] == before.get('text') else {}
    basis = _latest_time([prior_support.get('basis_at'), *(c['observed_at'] for c in citations if _qualifies(c, now))])
    durable = row['topic'] in ('deployed', 'audited', 'team') or row.get('detail') in _DURABLE_DETAILS
    undated = _latest_time([prior_support.get('durable_retrieved_at'), *(c['retrieved_at'] for c in citations
        if durable and c['stance'] == 'supports' and row['scope'] == 'subject' and c['about'] == 'coin'
        and c['observed_at'] is None and c['source_type'] == 'primary' and evidence[c['receipt']]['kind'] in ('web', 'repo'))])
    due = row.get('review_by')
    _require(_time(due), 'review_by_invalid:' + cid)
    life = LIFETIME_S[row['topic']]
    if row['status'] in _FIRM and row['label'] not in _OPEN_LABELS:
        eligible = _latest_time((basis, undated if row['status'] == 'intact' else None))
        _require(eligible is not None, 'claim_unverifiable_freshness:' + cid)
        _require(now < due <= eligible + life, 'review_by_invalid:' + cid)
    else:
        _require(due == before.get('review_by') or now < due <= now + life, 'review_by_invalid:' + cid)
    keys = {item['receipt'] for item in citations}
    groups = _groups(evidence, keys, citations)
    independent = len({groups[key] for key in keys if evidence[key].get('independent')})
    summary.update(citations=citations, basis_at=basis, durable_retrieved_at=undated, independent_sources=independent)
    return summary


def _milestone(row, prior, *, identity, evidence, paths, now):
    mid = row['id']
    original, deadline = row.get('original_deadline'), row.get('deadline')
    status = row.get('status')
    _require(_time(original) and _time(deadline) and status in ('pending', 'met', 'missed')
             and row.get('importance') in IMPORTANCE and _text(row.get('deliverable'))
             and _text(row.get('verification')), 'revision_invalid:milestones')
    history = _list(row, 'history')
    _require(all(isinstance(event, dict) and _time(event.get('at')) and event['at'] <= now
                 and _time(event.get('deadline')) and _text(event.get('reason')) for event in history),
             'revision_invalid:milestones.history')
    if prior:
        _require(original == prior['original_deadline'], 'milestone_original_changed:' + mid)
    old_history = prior['history'] if prior else []
    old_deadline = prior['deadline'] if prior else original
    changed = deadline != old_deadline
    _require(history[:len(old_history)] == old_history
             and len(history) == len(old_history) + int(changed)
             and (not changed or history[-1]['deadline'] == deadline), 'milestone_deadline_change_unexplained:' + mid)
    citations = [_citation(item, subject=mid, identity=identity, evidence=evidence, paths=paths)
                 for item in _list(row, 'citations')]
    dated = [item['observed_at'] for item in citations if _qualifies(item, now)
             and item['observed_basis'] in ('measured', 'published', 'dated_passage')]
    if status == 'met':
        _require(bool(dated), 'milestone_met_needs_evidence:' + mid)
    if status == 'missed':
        _require(now > deadline, 'milestone_not_due:' + mid)
        _require(any(at > deadline for at in dated), 'milestone_missed_needs_evidence:' + mid)
    return dict(id=mid, deliverable=row['deliverable'], verification=row['verification'], importance=row['importance'],
                original_deadline=original, deadline=deadline, status=status, history=history, citations=citations)


def _trader(row, identity, evidence):
    _require(isinstance(row, dict) and _text(row.get('trader_id')), 'revision_invalid:traders')
    state, key = row.get('thesis_state'), row.get('thesis_receipt')
    _require(state in ('stored', 'not_stored', 'unavailable'), 'trader_thesis_invalid')
    if state == 'stored':
        _require(_text(key) and evidence[key]['kind'] in _TRADER_KINDS
                 and R.about(evidence[key], identity) in ('coin', 'mentions'), 'trader_thesis_invalid')
    else:
        _require(key is None, 'trader_thesis_invalid')
    horizon, conviction = row.get('horizon'), row.get('conviction')
    peers = _list(row, 'independent_of')
    _require(horizon in ('short', 'long', 'unknown') and conviction in ('rising', 'falling', 'flat', 'unknown')
             and all(map(_text, peers)), 'revision_invalid:traders')
    return dict(trader_id=row['trader_id'], thesis_state=state, thesis_receipt=key, horizon=horizon,
                conviction=conviction, independent_of=peers)


def _validate(revision, identity, previous, receipts, now):
    _require(_time(now), 'clock_unavailable')
    _require(isinstance(revision, dict), 'revision_invalid:doc')
    _doc_bytes(revision)
    identity = _project_identity(identity)
    previous = previous or {}
    needed = set(_refs(revision))
    for key in sorted(needed):
        _require(key in receipts, 'receipt_unknown:' + key)
        at = receipts[key].get('retrieved_at')
        _require(_time(at) and at <= now, 'receipt_future:' + key)
    evidence = {key: row for key, row in receipts.items() if _time(row.get('retrieved_at')) and row['retrieved_at'] <= now}
    for field, options in dict(strategy=STRATEGIES, action=ACTIONS, **{'class': CLASSES}).items():
        _require(revision.get(field) in options, 'revision_invalid:' + field)
    reason = revision.get('reason')
    _require(_text(reason), 'revision_invalid:reason')
    conviction = revision.get('conviction')
    _require(conviction == 'unknown' or type(conviction) is int and 0 <= conviction <= 100, 'revision_invalid:conviction')
    readiness = revision.get('readiness')
    _require(isinstance(readiness, dict) and readiness.get('state') in READINESS, 'revision_invalid:readiness')
    doc = {field: revision[field] for field in ('class', 'strategy', 'action', 'conviction', 'reason', 'readiness')}
    for field in ('why_in', 'could_become', 'strategy_reason'):
        if field in revision:
            _require(_text(revision[field]), 'revision_invalid:' + field)
            doc[field] = revision[field]
    for field in ('open_questions', 'strengtheners', 'invalidators'):
        doc[field] = _list(revision, field)
        _require(all(map(_text, doc[field])), 'revision_invalid:' + field)
    _require(bool(doc['invalidators']), 'invalidators_required')
    claims = _row_map(_list(revision, 'claims'), prefix='C', field='claims')
    prior_claims = {row['id']: row for row in previous.get('claims', ())}
    for missing in prior_claims.keys() - claims.keys():
        raise _Invalid('claim_dropped:' + missing)
    explanations = {}
    for change in _list(revision, 'changes'):
        _require(isinstance(change, dict) and _text(change.get('claim')) and change['claim'] in claims
                 and change['claim'] not in explanations and _text(change.get('why')), 'revision_invalid:changes')
        explanations[change['claim']] = change['why']
    doc['changes'] = [dict(claim=key, why=why) for key, why in explanations.items()]
    class_claims = _list(revision, 'class_claims')
    _require(all(_text(key) and key in claims for key in class_claims), 'revision_invalid:class_claims')
    _require(doc['class'] == 'unknown' or bool(class_claims), 'class_needs_evidence')
    doc['class_claims'] = class_claims
    _, paths = _identity_evidence(evidence, identity, ())
    doc['claims'] = [_claim(row, before=prior_claims.get(key), explanations=explanations, identity=identity,
                            evidence=evidence, paths=paths, now=now) for key, row in claims.items()]
    milestones = _row_map(_list(revision, 'milestones'), prefix='M', field='milestones')
    prior_milestones = {row['id']: row for row in previous.get('milestones', ())}
    for missing in prior_milestones.keys() - milestones.keys():
        raise _Invalid('milestone_dropped:' + missing)
    doc['milestones'] = [_milestone(row, prior_milestones.get(key), identity=identity, evidence=evidence, paths=paths, now=now)
                         for key, row in milestones.items()]
    doc['traders'] = [_trader(row, identity, evidence) for row in _list(revision, 'traders')]
    citations = [citation for row in doc['claims'] + doc['milestones'] for citation in row['citations']]
    verified, _ = _identity_evidence(evidence, identity, citations)
    doc.update(identity=identity, identity_verified=verified)
    _doc_bytes(doc)
    return doc


def validate(revision, *, identity, previous, receipts, now, positions=()):
    """Validate host receipts and build a normalized revision suitable for persistence."""
    try:
        return _validate(revision, identity, previous and previous.get('doc', previous), receipts, now), None
    except _Invalid as err:
        return None, str(err)


def ensure_schema(conn):
    for statement in _DDL:
        conn.execute(statement)


def _installed(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invest_theses'").fetchone())


def _revision(conn, network, mint, seq=None, *, now=None):
    key = _identity(dict(network=network, mint=mint))
    if key is None or not _installed(conn):
        return None
    filters = 'network=? AND mint=?'
    if seq is not None:
        filters += ' AND seq=?'
        key = (*key, seq)
    if now is not None:
        filters += ' AND at<=?'
        key = (*key, now)
    row = conn.execute('SELECT seq,at,doc FROM invest_theses WHERE ' + filters + ' ORDER BY seq DESC LIMIT 1', key).fetchone()
    return dict(seq=row[0], at=row[1], doc=json.loads(row[2])) if row else None


def latest(conn, network, mint):
    return _revision(conn, network, mint)


def revision(conn, network, mint, seq):
    return _revision(conn, network, mint, seq)


def append(conn, *, network, mint, actor_id, expected_seq, revision, now, positions=()):
    key = _identity(dict(network=network, mint=mint))
    if key is None or not isinstance(revision, dict):
        return dict(state='refused', reason='revision_invalid:identity' if key is None else 'revision_invalid:doc')
    identity = revision.get('identity')
    if not isinstance(identity, dict) or any(identity.get(field) is not None for field in ('network', 'mint')) and _identity(identity) != key:
        return dict(state='refused', reason='revision_invalid:identity')
    if not _time(now):
        return dict(state='refused', reason='clock_unavailable')
    try:
        _doc_bytes(revision)
    except _Invalid as err:
        return dict(state='refused', reason=str(err))
    with write_transaction(conn):
        ensure_schema(conn)
        before = latest(conn, *key)
        current = before['seq'] if before else 0
        if type(expected_seq) is not int or expected_seq != current:
            return dict(state='refused', reason='stale_seq')
        if before and now < before['at']:
            return dict(state='refused', reason='clock_regressed')
        doc, refusal = validate(revision, identity=dict(identity, network=key[0], mint=key[1]), previous=before,
                                receipts=R.get(conn, _refs(revision)), now=now, positions=positions)
        if refusal:
            return dict(state='refused', reason=refusal)
        seq = current + 1
        conviction = doc['conviction'] if type(doc['conviction']) is int else None
        conn.execute('INSERT INTO invest_theses VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                     (*key, seq, now, actor_id, doc['class'], doc['strategy'], doc['action'], doc['readiness']['state'],
                      conviction, doc['reason'], _doc_bytes(doc).decode('utf-8')))
        return dict(state='appended', seq=seq, doc=doc, changed_claims=[change['claim'] for change in doc['changes']])


def history(conn, network, mint, limit=50):
    key = _identity(dict(network=network, mint=mint))
    if key is None or not _installed(conn):
        return []
    fields = ('seq', 'at', 'conviction', 'class', 'strategy', 'action', 'readiness', 'reason')
    rows = conn.execute('SELECT ' + ','.join(fields) + ' FROM invest_theses WHERE network=? AND mint=? ORDER BY seq DESC LIMIT ?',
                        (*key, limit))
    return [dict(zip(fields, row)) for row in rows]


def _changes(before, after):
    return {key: [before.get(key), after.get(key)] for key in sorted(before.keys() | after.keys())
            if before.get(key) != after.get(key)}


def diff(conn, network, mint, seq_a, seq_b):
    before = revision(conn, network, mint, seq_a)
    after = revision(conn, network, mint, seq_b)
    if before is None or after is None:
        return None
    a, b = before['doc'], after['doc']
    out = dict(assessment=_changes(a.get('assessment', {}), b.get('assessment', {})))
    for field in ('claims', 'milestones'):
        x = {row['id']: row for row in a[field]}
        y = {row['id']: row for row in b[field]}
        out[field] = dict(added=sorted(y.keys() - x.keys()), removed=sorted(x.keys() - y.keys()),
                          changed={key: _changes(x[key], y[key]) for key in sorted(x.keys() & y.keys()) if x[key] != y[key]})
    return out


def claim_history(conn, network, mint, claim_id):
    key = _identity(dict(network=network, mint=mint))
    if key is None or not _installed(conn):
        return []
    rows = conn.execute('SELECT seq,at,doc FROM invest_theses WHERE network=? AND mint=? ORDER BY seq', key)
    result = []
    for seq, at, raw in rows:
        doc = json.loads(raw)
        claim = next((row for row in doc['claims'] if row['id'] == claim_id), None)
        if claim is not None:
            why = next((row['why'] for row in doc['changes'] if row['claim'] == claim_id), None)
            result.append(dict(seq=seq, at=at, label=claim['label'], status=claim['status'], review_by=claim['review_by'],
                               receipts=[item['receipt'] for item in claim['citations']], why=why))
    return result


def basis_at(conn, network, mint, claim_id, now):
    row = _revision(conn, network, mint, now=now)
    if row:
        return next((claim['basis_at'] for claim in row['doc']['claims'] if claim['id'] == claim_id), None)
    return None


def effective_status(claim, now):
    status = claim['status']
    if status in _FIRM and (not _time(claim.get('review_by')) or now >= claim['review_by']):
        return 'uncertain'
    return status
