"""Append-only Investor Omo theses with claim-level evidence and review deadlines."""

from collections import Counter
from contextlib import nullcontext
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
DIMENSIONS = ('technology', 'originality', 'feasibility', 'execution', 'market_demand', 'competitive_advantage',
              'token_value_capture', 'valuation', 'trader_conviction', 'evidence_quality', 'downside_risk',
              'upside_potential', 'community_quality_organic_adoption')
MODULES = ('product_test', 'technical', 'team', 'competitors', 'historical_analogues', 'market_size',
           'tokenomics', 'valuation', 'contradicting_search')
MODULE_STATES = ('completed', 'partial', 'unavailable', 'not_applicable')
DEMAND = ('utility', 'revenue', 'attention', 'community', 'catalyst')
TIERS = ('health_check', 'targeted_investigation', 'full_reassessment')
NO_VALUE_CAPTURE_MAX = 30
CHART_NUDGE_MAX = 5
CONVICTION_LOSS = ('core_claim_false', 'milestone_missed', 'development_stalled', 'promises_broken', 'tech_failed',
                   'competitor_won', 'no_value_capture', 'fraud', 'valuation_beyond_bull', 'exposure_too_large',
                   'trader_thesis_invalidated', 'catalyst_gone', 'cumulative_thesis_deterioration')
LIFETIME_S = {topic: days * 86400 for topic, days in dict(
    deployed=180, audited=180, team=90, tokenomics=30, product=30, roadmap=30, partnership=7,
    catalyst=3, liquidity=1, trader_position=1, other=14).items()}
PASSAGE_MIN = 20
TEXT_MAX = 1500
LIST_MAX = 40
DOC_MAX_BYTES = 65536
_NOTE_TEXT_MAX = 240
_CLAIM_ID = re.compile(r'C[1-9][0-9]*')
_EXIT_MONTH_ABBR = r'(?:jan|feb|mar|apr|jun|jul|aug|sep(?:t)?|oct|nov|dec)'
_EXIT_MONTH = '(?:' + '|'.join(month.casefold() for month in R._MONTHS) + '|' + _EXIT_MONTH_ABBR + ')'
_EXIT_DAY = r'[0-9]{1,2}(?:st|nd|rd|th)?'
_EXIT_DATE = re.compile(
    r'(?<![\w-])(?:(?:last\s+updated|updated|posted|published)(?:\s*:\s*|\s+))?(?:'
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[t ]+[0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:\s*utc|z|[+-][0-9]{2}:?[0-9]{2})?)?'
    rf'|{_EXIT_MONTH}\.?\s+(?:{_EXIT_DAY}(?:,?\s+[0-9]{{4}})?|[0-9]{{4}})'
    rf'|{_EXIT_DAY}\s+{_EXIT_MONTH}\.?\s*(?:[0-9]{{4}})?)(?![\w-])')
_EXIT_WEEKDAY_ABBR = r'(?:mon|tues?|weds?|thu(?:rs?)?|fri|sat|sun)'
_EXIT_WEEKDAY = rf'(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|{_EXIT_WEEKDAY_ABBR})'
_EXIT_DOTTED_ABBR = rf'(?:{_EXIT_MONTH_ABBR}|{_EXIT_WEEKDAY_ABBR}|[ap]\.m)'
_EXIT_SENTENCE = re.compile(rf'(?P<abbr>\b{_EXIT_DOTTED_ABBR}\.(?!\w))|[.!?]+(?=\s|$)|[\r\n]+|\Z', re.IGNORECASE)
_EXIT_TIME_WORD = rf'(?:{_EXIT_MONTH}|{_EXIT_WEEKDAY}|[ap]\.?m|utc|gmt|est|edt|pst|pdt|cet|cest)'
_EXIT_TIME_TOKEN = re.compile(rf'\b{_EXIT_TIME_WORD}\.(?!\w)|\b{_EXIT_TIME_WORD}\b')
_EXIT_RELATIVE_TIME = re.compile(
    r'\b(?:(?:\d+|an?)\s+(?:second|minute|hour|day|week|month|year|moment)s?\s+ago'
    r'|moments\s+ago|just\s+now|today|yesterday)\b')
_EXIT_IDENTIFIER = re.compile(
    r'\b(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
    r'|0x(?=[0-9a-f]*[0-9])[0-9a-f]{6,}'
    r'|(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{6,})\b')
_EXIT_DIGITS = re.compile(r'\d+(?:[,.]\d+)*(?:(?:st|nd|rd|th)\b)?')
_EXIT_VOLATILE_LABEL = re.compile(r'\b(?:rendered|generated|(?:last\s+)?updated|posted|published|as\s+of|at)\b')
_EXIT_METADATA_LINE = re.compile(
    r'(?:request\s+(?:id|uuid)|trace(?:\s+id)?|cache[-\s]+buster)\s*[:=]?\s*(?:v\s*=\s*)?#'
    r'|v\s*=\s*#'
    r'|server\s+clock(?:\s+shows)?\s*[:=]?\s*#(?:\s+(?:morning|afternoon|evening|night))?')
_CORE_EVIDENCE_FIELDS = ('identity', 'assessment', 'modules', 'valuation', 'milestones', 'traders')

_FIRM = ('strengthening', 'intact')
_OPEN_LABELS = ('inference', 'speculation', 'contradicted')
_DURABLE_DETAILS = {'product_existence': 'product', 'tokenomics_design': 'tokenomics'}
_TRADER_THESIS_KINDS = ('fomo_thesis', 'trader_signal')
_FACT_RECEIPTS = ('web', 'repo', 'chain', 'product_test')
_VALUATION_RECEIPTS = (*_FACT_RECEIPTS, 'market')
_SUPPORT_FIELDS = ('passage', 'observation', 'chain_query')
_CLAIM_FIELDS = ('id', 'text', 'label', 'topic', 'importance', 'scope', 'compared_to', 'citations',
                 'test_receipt', 'status', 'review_by', 'detail')
_MATERIAL = ('material', 'critical')
_VALUE_DRIVERS = ('utility', 'revenue')
_READY_TEXT = ('edge', 'why_buy_anyway', 'why_now', 'alternative', 'risk_acceptance')
_CAPTURE_STATES = ('proven', 'none', 'unknown')
_VALUATION_FIELDS = ('mcap_usd', 'fdv_usd', 'circulating_supply', 'price_usd')
_CASES = ('bear', 'base', 'bull')
_SHAPE_REFUSALS = frozenset((
    'revision_invalid', 'assessment_incomplete', 'modules_incomplete', 'module_invalid', 'readiness_incomplete',
    'invalidators_required', 'open_questions_required', 'conflicts_required', 'conviction_explain_required',
    'chart_nudge_invalid', 'class_needs_evidence', 'exit_missing_expected_impact', 'exit_reason_not_conviction_loss',
    'investment_needs_value_driver', 'value_capture_needs_value_driver',
))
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
    def __init__(self, reason, repair=None):
        super().__init__(reason)
        self.repair = repair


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


def _checked_evidence(doc, receipts, now):
    found = {}
    for key in sorted(set(_refs(doc))):
        _require(key in receipts, 'receipt_unknown:' + key)
        row = receipts[key]
        at = row.get('retrieved_at')
        _require(_time(at) and at <= now, 'receipt_future:' + key)
        found[key] = row
    return found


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


def _citation(item, *, subject, identity, evidence, paths, branches):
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
        query = receipt.get('query')
        _require(receipt.get('kind') == 'chain' and isinstance(query, dict) and _text(item.get('relation')), reason)
        provider_query = {name: arg for name, arg in query.items() if name != R.WAKE_CONTEXT}
        _require(canonical_json(provider_query) == canonical_json(value), reason)
    observed = receipt.get('observed_at')
    basis = receipt.get('observed_basis', 'unknown')
    source = receipt.get('source_url')
    reader = R.api_reader(source)
    if reader:
        capture = receipt.get('structured')
        timestamp = R.api_created_at(reader, capture.get('created_timestamp')) if isinstance(capture, dict) else None
        if basis != 'published' or timestamp is None or timestamp != observed or not capture.get(f'{reader}_capture_sha256'):
            observed, basis = None, 'unknown'
    if 'date_passage' in item:
        _require(not reader and receipt.get('kind') not in (*R.FOMO_KINDS, 'third_party_render'), reason)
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
                  source_type=R.source_type(receipt, identity, verified_paths=paths, default_branches=branches),
                  source_kind=receipt.get('kind'),
                  observed_at=observed, observed_basis=basis, retrieved_at=receipt['retrieved_at'])
    if receipt.get('sha256'):
        result['source_sha256'] = receipt['sha256']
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


def _identity_anchors(evidence, identity, citations, branches):
    witnesses = [(kind, path, key) for key, receipt in evidence.items()
                 for kind, path in R.identity_paths((receipt,), identity, default_branches=branches).items()]
    groups = _groups(evidence, set(evidence), citations)
    corroborated = {
        (R._official_path(R._url(evidence[key]['source_url']), default_branches=branches),
         evidence[key]['source_url'])
        for kind, path, key in witnesses
        if any(kind != other_kind and path != other_path and groups[key] != groups[other]
               for other_kind, other_path, other in witnesses)
    }
    anchors = {}
    for key, receipt in evidence.items():
        observed = receipt.get('observed_at')
        if not _time(observed) or observed > receipt['retrieved_at']:
            continue
        listed_paths = R.market_link_paths(receipt, identity, default_branches=branches)
        if any(R.market_anchor_matches(listed, path, source_url=url)
               for listed in listed_paths for path, url in corroborated):
            anchors[key] = observed
    return anchors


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
                    and item['source_kind'] in _FACT_RECEIPTS
                    and (item['binding'] == 'associates' or 'chain_query' in item) for item in citations)
    elif label == 'team_claim':
        valid = any(item['source_type'] == 'primary' and item['stance'] == 'supports' for item in citations)
    elif label == 'third_party_claim':
        valid = any(item['source_type'] in ('secondary', 'aggregator') and item['stance'] == 'supports'
                    for item in citations)
    else:
        valid = any(item['stance'] == 'contradicts' for item in citations)
    _require(valid, 'label_unsupported:' + cid)


def _latest_time(values):
    return max((value for value in values if _time(value)), default=None)


def _qualifies(item, now):
    return (item['stance'] == 'supports' and item['about'] in ('coin', 'mentions')
            and item.get('source_kind') in _FACT_RECEIPTS
            and _time(item['observed_at']) and item['observed_at'] <= now and item['retrieved_at'] <= now)


def _clean_citation(item):
    return {field: item[field] for field in ('receipt', 'stance', *_SUPPORT_FIELDS, 'relation', 'restates',
                                            'date_passage', 'proves', 'does_not_prove') if field in item}


def _claim_fields(row):
    doc = {field: row[field] for field in _CLAIM_FIELDS if field in row}
    doc['citations'] = [_clean_citation(item) for item in row.get('citations', [])]
    return doc


def _claim(row, *, before, explanations, identity, evidence, paths, branches, now):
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
    target_paths = paths if target is identity else R.anchored_source_paths(
        evidence.values(), target, now=now, default_branches=branches)
    citations = [_citation(item, subject=cid, identity=target, evidence=evidence, paths=target_paths, branches=branches)
                 for item in _list(row, 'citations')]
    _require(all(item['about'] != 'other' for item in citations) or row['scope'] == 'comparative',
             'receipt_other_subject:' + cid)
    _label_valid(row, citations, evidence)
    summary = _claim_fields(dict(row, citations=citations))
    if row['scope'] == 'comparative':
        summary['compared_to'] = target
    _require((before and summary == _claim_fields(before)) or cid in explanations, 'claim_change_unexplained:' + cid)
    before = before or {}
    prior_support = before if row['text'] == before.get('text') and 'basis_receipt' in before else {}
    timed = [(c['observed_at'], c['receipt']) for c in citations if _qualifies(c, now)]
    if prior_support.get('basis_receipt'):
        timed.append((prior_support['basis_at'], prior_support['basis_receipt']))
    basis, basis_receipt = max(timed, default=(None, None))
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
    independent = len({groups[key] for key in keys
                       if evidence[key].get('independent') and evidence[key]['kind'] not in R.TRADER_KINDS})
    summary.update(citations=citations, basis_at=basis, basis_receipt=basis_receipt,
                   durable_retrieved_at=undated, independent_sources=independent)
    return summary


def _milestone(row, prior, *, identity, evidence, paths, branches, now):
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
    citations = [_citation(item, subject=mid, identity=identity, evidence=evidence, paths=paths, branches=branches)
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
        _require(_text(key) and evidence[key]['kind'] in _TRADER_THESIS_KINDS
                 and R.about(evidence[key], identity) in ('coin', 'mentions'), 'trader_thesis_invalid')
    else:
        _require(key is None, 'trader_thesis_invalid')
    horizon, conviction = row.get('horizon'), row.get('conviction')
    peers = _list(row, 'independent_of')
    _require(horizon in ('short', 'long', 'unknown') and conviction in ('rising', 'falling', 'flat', 'unknown')
             and all(map(_text, peers)), 'revision_invalid:traders')
    return dict(trader_id=row['trader_id'], thesis_state=state, thesis_receipt=key, horizon=horizon,
                conviction=conviction, independent_of=peers)


def _receipt_ids(row, reason):
    references = _list(row, 'receipts')
    _require(all(map(_text, references)), reason)
    return list(dict.fromkeys(references))


def _research_receipts(row, *, reason, field, evidence, identity):
    refs = _receipt_ids(row, reason)
    for key in refs:
        receipt = evidence[key]
        if R.about(receipt, identity) == 'other':
            if scope := R._scope(receipt):
                detail = f'belongs to {"/".join(scope)}'
            else:
                entities = [('/'.join(scope) if (scope := R._scope(item)) else None) if isinstance(item, dict)
                            else item if isinstance(item, str) and R.chains.valid_address(item) else None
                            for item in receipt.get('entities') or ()]
                detail = 'mentions ' + ', '.join([item for item in entities if item][:3])
            raise _Invalid('research_receipt_other_subject:' + field, _repair(
                field, f'Receipt {key} {detail}. Use a host receipt for this exact coin here, or use compared_to in a comparative claim.',
                example=['<same_coin_host_receipt_id>']))
    return refs


def _assessment(revision, evidence, identity, *, full):
    entries = revision.get('assessment', None if full else {})
    _require(isinstance(entries, dict) and entries.keys() <= set(DIMENSIONS)
             and (not full or len(entries) == len(DIMENSIONS)), 'assessment_incomplete')
    result = {}
    for dim in DIMENSIONS:
        item = entries.get(dim, 'unknown')
        if not full and item == 'unknown':
            item = dict(score='unknown', state='unknown')
        reason = 'revision_invalid:assessment.' + dim
        _require(isinstance(item, dict), reason)
        score = item.get('score')
        _require(score == 'unknown' or type(score) is int and 0 <= score <= 100, reason)
        refs = _research_receipts(item, reason=reason, field=f'assessment.{dim}.receipts', evidence=evidence, identity=identity)
        _require(score == 'unknown' or refs, 'dimension_unsupported:' + dim)
        result[dim] = dict(score=score, receipts=refs)
        if dim == 'token_value_capture':
            capture = item.get('state', 'unknown' if not full and score == 'unknown' else None)
            _require(capture in _CAPTURE_STATES, reason)
            result[dim]['state'] = capture
    return result


def _modules(revision, evidence, identity, *, full, require_search, previous_at):
    entries = revision.get('modules', None if full else {})
    _require(isinstance(entries, dict) and entries.keys() <= set(MODULES)
             and (not full or len(entries) == len(MODULES)), 'modules_incomplete')
    result = {}
    for name in MODULES:
        item = entries.get(name, 'unknown')
        if not full and item == 'unknown':
            item = dict(status='unavailable', reason='Not assessed in this revision.')
        reason = 'module_invalid:' + name
        _require(isinstance(item, dict) and item.get('status') in MODULE_STATES, reason)
        status, note = item['status'], item.get('reason')
        refs = _research_receipts(item, reason=reason, field=f'modules.{name}.receipts', evidence=evidence, identity=identity)
        _require((status == 'completed' and refs) or (status != 'completed' and _text(note)), reason)
        _require(note is None or _text(note), reason)
        result[name] = dict(status=status, reason=note, receipts=refs)
    search = result['contradicting_search']
    if require_search:
        _require(search['status'] in ('completed', 'partial') and any(
            evidence[key]['kind'] == 'search' and (previous_at is None or evidence[key]['retrieved_at'] > previous_at)
            for key in search['receipts']), 'contradicting_search_required')
    return result


def _positive(value):
    return _time(value) and value > 0


def _scenario(value, previous_price, name):
    reason = 'revision_invalid:valuation.cases.' + name
    _require(isinstance(value, dict), reason)
    quote_fields = ('mcap_usd', 'future_supply', 'implied_token_price', 'dilution_adjusted_multiple')
    for field in quote_fields:
        _require(value.get(field) == 'unknown' or _positive(value.get(field)), reason)
    horizon = value.get('horizon_days')
    _require(type(horizon) is int and horizon > 0 and _text(value.get('what_must_happen'))
             and _text(value.get('uncertainty')), reason)
    assumptions, comparables = _list(value, 'key_assumptions'), _list(value, 'comparables')
    _require(all(map(_text, assumptions + comparables)), reason)
    size_known = _positive(value['mcap_usd']) and _positive(value['future_supply'])
    implied = value['implied_token_price']
    multiple = value['dilution_adjusted_multiple']
    if size_known:
        expected = value['mcap_usd'] / value['future_supply']
        if not (_positive(implied) and math.isclose(implied, expected, rel_tol=.01)):
            raise _Invalid('valuation_implied_price_mismatch', _repair(
                f'valuation.cases.{name}.implied_token_price',
                f'Set implied_token_price to mcap_usd / future_supply = {value["mcap_usd"]:.12g} / '
                f'{value["future_supply"]:.12g} = {expected:.12g}. Submitted {implied}.'))
    known = _positive(implied) and _positive(previous_price)
    if not (_positive(multiple) and math.isclose(multiple, implied / previous_price, rel_tol=.01)
            if known else multiple == 'unknown'):
        price_math = (f'Case price from mcap_usd / future_supply = {value["mcap_usd"]:.12g} / '
                      f'{value["future_supply"]:.12g} = {expected:.12g}. ' if size_known else
                      'Case mcap_usd or future_supply is unknown. ')
        multiple_math = (f'Set the multiple to implied_token_price / current price = {implied:.12g} / '
                         f'{previous_price:.12g} = {implied / previous_price:.12g}.' if known else
                         'Use "unknown" because the case price or current price is unknown.')
        raise _Invalid('valuation_multiple_mismatch', _repair(
            f'valuation.cases.{name}.dilution_adjusted_multiple', f'{price_math}{multiple_math} Submitted {multiple}.'))
    return {field: value[field] for field in (*quote_fields, 'horizon_days', 'what_must_happen', 'uncertainty',
                                              'key_assumptions', 'comparables') if field in value}


def _valuation(revision, prior, *, evidence, identity, now):
    value = revision.get('valuation')
    _require(isinstance(value, dict), 'revision_invalid:valuation')
    numbers = {field: value.get(field, 'unknown') for field in _VALUATION_FIELDS}
    _require(all(item == 'unknown' or _positive(item) for item in numbers.values()), 'revision_invalid:valuation')
    refs = _receipt_ids(value, 'revision_invalid:valuation')
    if any(_positive(item) for item in numbers.values()):
        _require(any(evidence[key]['kind'] in _VALUATION_RECEIPTS and R.about(evidence[key], identity) == 'coin'
                     for key in refs), 'valuation_needs_exact_coin')
    price = numbers['price_usd']
    if price == 'unknown' and _positive(numbers['mcap_usd']) and _positive(numbers['circulating_supply']):
        price = numbers['mcap_usd'] / numbers['circulating_supply']
    scenarios = value.get('cases')
    _require(isinstance(scenarios, dict) and set(scenarios) == set(_CASES), 'revision_invalid:valuation.cases')
    cases = {name: _scenario(scenarios[name], price, name) for name in _CASES}
    old_bull = prior.get('cases', {}).get('bull')
    prior_history = prior.get('bull_history', [])
    trail = _list(value, 'bull_history')
    changed = old_bull is not None and cases['bull'] != old_bull
    repair = _repair('valuation.bull_history', 'Copy the saved history exactly. If valuation.cases.bull changed, append one '
                     'object with a UTC epoch second between the last event and the host clock, and the reason for the change. '
                     'The host records before and after.', example={'at': now, 'reason': 'The launch timeline changed.'})
    if len(trail) != len(prior_history) + int(changed) or trail[:len(prior_history)] != prior_history:
        raise _Invalid('bull_change_unexplained', repair)
    result = list(prior_history)
    if changed:
        event = trail[-1]
        if not (isinstance(event, dict) and _text(event.get('reason')) and _time(event.get('at'))
                and (not prior_history or prior_history[-1]['at'] <= event['at']) and event['at'] <= now):
            raise _Invalid('bull_change_unexplained', repair)
        result.append(dict(at=event['at'], reason=event['reason'], before=old_bull, after=cases['bull']))
    return dict(numbers, receipts=refs, cases=cases, bull_history=result)


def readiness_claims_current(doc, now):
    """Recheck the current exact-coin support inside a later buy transaction."""
    selected = doc.get('readiness', {}).get('material_supporting_claims')
    if not _time(now) or not isinstance(selected, list) or not selected or not all(map(_text, selected)):
        return False
    known = {claim['id']: claim for claim in doc.get('claims', [])}
    for key in selected:
        claim = known.get(key)
        if not claim or claim['scope'] != 'subject' or claim['importance'] not in _MATERIAL or effective_status(claim, now) not in _FIRM:
            return False
        if not any(item['about'] == 'coin' and _qualifies(item, now)
                   and now < item['observed_at'] + LIFETIME_S[claim['topic']] for item in claim['citations']):
            return False
    return True


def _readiness(doc, now, strategy):
    readiness = doc['readiness']
    state = 'ready_trade' if strategy == 'trade' else 'ready_invest'
    _require(readiness['state'] == state, 'readiness_mismatch')
    _require(type(doc['conviction']) is int, 'readiness_needs_numeric_conviction')
    keys = _list(readiness, 'material_supporting_claims')
    risks = _list(readiness, 'critical_uncertainties')
    horizon = readiness.get('horizon_days')
    _require(all(_text(readiness.get(field)) for field in _READY_TEXT) and 'critical_uncertainties' in readiness and all(map(_text, risks))
             and type(horizon) is int and horizon > 0, 'readiness_incomplete')
    _require(all(map(_text, keys)) and len(set(keys)) == len(keys) and readiness_claims_current(doc, now),
             'readiness_claims_invalid')


def _normalized_passage(text):
    return ' '.join(text.casefold().split())


def _masked_exit_text(text):
    text = _EXIT_DATE.sub(' ', text.casefold())
    text = _EXIT_RELATIVE_TIME.sub('#', text)
    text = _EXIT_TIME_TOKEN.sub('#', text)
    text = _EXIT_IDENTIFIER.sub('#', text)
    return _normalized_passage(_EXIT_DIGITS.sub('#', text))


def _exit_sentences(text):
    start = 0
    sentences = []
    for boundary in _EXIT_SENTENCE.finditer(text):
        if boundary.lastgroup == 'abbr':
            continue
        sentence = _normalized_passage(text[start:boundary.start()].strip(' \t:;,-—'))
        start = boundary.end()
        if len(sentence) < PASSAGE_MIN:
            continue
        masked = _masked_exit_text(sentence).strip(' \t:;,-—')
        if _EXIT_METADATA_LINE.fullmatch(masked):
            continue
        if any(char.isalpha() for char in _EXIT_VOLATILE_LABEL.sub('', masked)):
            sentences.append(masked)
    return sentences


def _same_exit_evidence(citation, prior):
    if citation['receipt'] == prior['receipt']:
        return True
    digest = citation.get('source_sha256')
    observed = citation['observed_at']
    same_text = digest and digest == prior.get('source_sha256')
    same_measurement = (citation.get('observation') is not None and citation['observation'] == prior.get('observation')
                        and observed is not None and observed == prior.get('observed_at'))
    if same_text or same_measurement:
        return True
    sentences = _exit_sentences(citation.get('passage', ''))
    previous = _masked_exit_text(prior.get('passage', ''))
    return bool(sentences) and all(sentence in previous for sentence in sentences)


def _exit_anchors(conn, key, position):
    """Resolve the entry thesis and the first revision of each current supporting premise."""
    entry, basis = position['entry_basis'], position['basis']
    rows = position['basis_history']
    fill = position['filled_at']
    if (not rows or rows[0] != entry or rows[-1] != basis or entry['at'] != fill
            or entry['thesis_seq'] <= 0):
        return None
    first = _revision(conn, *key, entry['thesis_seq'])
    if (first is None or first['at'] > fill or first['doc']['strategy'] != entry['strategy']
            or (entry['reason'] == 'entry_filled' and (
                first['doc']['action'] != 'buy' or first['doc']['readiness']['material_supporting_claims']
                != entry['material_supporting_claims']
                or any(first['doc']['valuation']['cases']['bull'].get(field) != entry['bull_at'].get(field)
                       for field in ('implied_token_price', 'mcap_usd'))))
            or (entry['reason'] == 'frozen_replay_entry' and first['at'] != fill)
            or entry['reason'] not in ('entry_filled', 'frozen_replay_entry')):
        return None
    first_claims = {claim['id']: claim for claim in first['doc']['claims']}
    anchors = {cid: (fill, claim) for cid, claim in first_claims.items()}
    active = set()
    previous = None
    for seq, row in enumerate(rows, 1):
        if row['seq'] != seq or row['order_id'] != position['order_id']:
            return None
        current = set(row['material_supporting_claims'])
        if previous is not None:
            if (row['at'] < previous['at'] or row['thesis_seq'] <= previous['thesis_seq']
                    or row['strategy'] == previous['strategy'] or row['bull_at'] != entry['bull_at']):
                return None
            converted = _revision(conn, *key, row['thesis_seq'])
            if (converted is None or converted['at'] != row['at'] or converted['doc']['strategy'] != row['strategy']
                    or converted['doc']['action'] == 'exit' or converted['doc'].get('strategy_reason') != row['reason']):
                return None
            adopted = converted['doc']['readiness']['material_supporting_claims'] if row['strategy'] == 'investment' else active
            if current != set(adopted):
                return None
            claims = {claim['id']: claim for claim in converted['doc']['claims']}
            if any(cid not in claims for cid in current - active):
                return None
            for cid in current - active:
                anchors[cid] = (row['at'], claims[cid])
        elif not current <= first_claims.keys():
            return None
        previous, active = row, current
    return anchors


def _exit_observation(item, matches, prior_receipts, anchor, now):
    observed, retrieved = item['observed_at'], item['retrieved_at']
    if not (_time(observed) and anchor < observed <= retrieved <= now):
        return None
    digest = item.get('source_sha256')
    passage = _normalized_passage(item.get('passage', ''))
    if any(at <= anchor and (key == item['receipt'] or (digest and sha == digest)
                             or (passage and passage in extract))
           for key, at, sha, extract, _ in prior_receipts):
        return None
    if 'passage' in item:
        sentences = _exit_sentences(item['passage'])
        # An existing receipt can be reused across revisions. Novelty is judged when it was fetched.
        earlier = [text for _, at, _, _, text in prior_receipts if at < retrieved]
        if not any(all(sentence not in text for text in earlier) for sentence in sentences):
            return None
    for at, _, prior in matches:
        if at <= anchor or prior['retrieved_at'] <= anchor or prior['stance'] != item['stance']:
            return None
        # A refetch or a new date line cannot renew an already recorded observation.
        known = prior['observed_at']
        observed = min(observed, known if _time(known) and known <= prior['retrieved_at'] else prior['retrieved_at'])
    return observed if observed > anchor else None


def _restoration_at(claim_ids, history, prior_receipts, anchor, now):
    dates = (_exit_observation(item, (row for row in history if row[0] < at and _same_exit_evidence(item, row[2])),
                               prior_receipts, anchor, now)
             for at, prior, item in history
             if prior['id'] in claim_ids and prior['scope'] == 'subject' and prior['status'] in _FIRM
             and item['about'] == 'coin' and _qualifies(item, now))
    return _latest_time(dates)


def _exit(revision, doc, prior_claims, *, citation_history, positions, evidence, now):
    proposed = revision.get('exit')
    _require(isinstance(proposed, dict) and proposed.get('kind') in CONVICTION_LOSS, 'exit_reason_not_conviction_loss')
    order_id, kind = proposed.get('order_id'), proposed['kind']
    position = next((row for row in positions if row.get('order_id') == order_id), None) if _text(order_id) else None
    _require(position and isinstance(position.get('basis'), dict), 'exit_position_unknown')
    anchors = position.get('exit_anchors')
    _require(anchors is not None, 'exit_entry_unavailable')
    basis, fill = position['basis'], position['filled_at']
    keys = _list(proposed, 'claims')
    _require(keys and all(map(_text, keys)) and len(set(keys)) == len(keys)
             and (kind != 'cumulative_thesis_deterioration' or len(keys) >= 2), 'exit_needs_deteriorated_claims')
    _require(_text(proposed.get('impact_on_expected_outcome')), 'exit_missing_expected_impact')
    novel = {}
    for item in _list(proposed, 'new_material'):
        _require(isinstance(item, dict) and _text(item.get('claim')) and item['claim'] in keys
                 and item['claim'] not in novel and _text(item.get('why_material')), 'revision_invalid:exit.new_material')
        novel[item['claim']] = item['why_material']
    current = {row['id']: row for row in doc['claims']}
    deadlines, nontrader = [], []
    earlier = citation_history or ()
    prior_receipts = position['prior_receipts']
    for key in keys:
        claim = current.get(key)
        old = prior_claims.get(key)
        _require(claim and claim['scope'] == 'subject' and claim['importance'] in _MATERIAL, 'exit_claim_not_material')
        if old:
            _require(IMPORTANCE.index(claim['importance']) <= IMPORTANCE.index(old['importance']), 'exit_claim_promoted')
        supporting = key in basis['material_supporting_claims']
        _require(supporting or key in novel and (old is None or old['importance'] in _MATERIAL), 'exit_claim_not_material')
        anchor, baseline = anchors.get(key, (fill, None))
        if baseline:
            worse = STATUSES.index(claim['status']) > STATUSES.index(baseline['status'])
        else:
            # A newly discovered material invalidator needs the explicit new_material explanation.
            worse = claim['status'] == 'invalidated'
        _require(worse, 'exit_needs_new_observation')
        valid = []
        for item in claim['citations']:
            kind_of_receipt = evidence[item['receipt']]['kind']
            if item['about'] != 'coin' or item['stance'] != 'contradicts' or kind_of_receipt in ('search', 'fast_omo'):
                continue
            matches = [row for row in earlier if _same_exit_evidence(item, row[2])]
            observed = _exit_observation(item, matches, prior_receipts, anchor, now)
            if observed is None:
                continue
            related = {key, *(prior['id'] for _, prior, _ in matches if prior['scope'] == 'subject')}
            restored = _restoration_at(related, earlier, prior_receipts, anchor, now)
            if restored is not None and observed <= restored:
                continue
            topics = {claim['topic'], *(prior['topic'] for _, prior, _ in matches)}
            topics.update(row['topic'] for row in current.values()
                          if any(_same_exit_evidence(item, citation) for citation in row['citations']))
            until = observed + min(LIFETIME_S[topic] for topic in topics)
            if now < until:
                valid.append(until)
                if kind_of_receipt != 'trader_signal':
                    nontrader.append(until)
        _require(valid, 'exit_needs_new_observation')
        deadlines.append(max(valid))
    if kind == 'catalyst_gone':
        _require(basis.get('strategy') == 'trade' and any(current[key]['topic'] == 'catalyst' for key in keys),
                 'catalyst_exit_needs_trade_strategy')
    if kind == 'milestone_missed':
        _require(any(row['status'] == 'missed' and row['importance'] in _MATERIAL for row in doc['milestones']), 'exit_milestone_missing')
    _require(nontrader, 'trader_exit_needs_thesis_evidence')
    if kind == 'valuation_beyond_bull':
        price = doc['valuation']['price_usd']
        bull = (basis.get('bull_at') or {}).get('implied_token_price')
        _require(_positive(price) and _positive(bull) and price > bull, 'exit_valuation_below_frozen_bull')
    return dict(order_id=order_id, kind=kind, claims=keys, entry_thesis_seq=position['entry_basis']['thesis_seq'],
                basis_seq=basis['seq'],
                position={field: position[field] for field in ('network', 'mint', 'pool', 'filled_at')},
                evidence_valid_until=min(*deadlines, max(nontrader)),
                new_material=[dict(claim=key, why_material=why) for key, why in novel.items()],
                impact_on_expected_outcome=proposed['impact_on_expected_outcome'])


def _converts_strategy(revision, positions):
    strategy = revision.get('strategy')
    return revision.get('action') != 'exit' and any(
        (row.get('basis') or {}).get('strategy') not in (None, strategy) for row in positions)


def _full_assessment(revision, positions):
    return (revision.get('action') == 'buy' or _converts_strategy(revision, positions)
            or revision.get('strategy') == 'investment' and revision.get('action') in ('hold', 'exit'))


def _demand_options(revision):
    if revision.get('strategy') == 'investment':
        return _VALUE_DRIVERS
    return DEMAND if revision.get('action') == 'buy' else (*DEMAND, 'unknown')


def _research(revision, doc, prior, *, prior_claims, citation_history, previous_at, evidence, positions, now):
    tier, demand = revision.get('review_tier'), revision.get('demand_driver')
    _require(tier in TIERS, 'revision_invalid:review_tier')
    strategy, action = doc['strategy'], doc['action']
    full = _full_assessment(revision, positions)
    if 'demand_driver' not in revision and not full and strategy == 'trade':
        demand = 'unknown'
    _require(demand in _demand_options(revision) or strategy == 'investment' and demand in DEMAND,
             'revision_invalid:demand_driver')
    _require(strategy != 'investment' or demand in _VALUE_DRIVERS, 'investment_needs_value_driver')
    doc['assessment'] = _assessment(revision, evidence, doc['identity'], full=full)
    capture = doc['assessment']['token_value_capture']['state']
    _require(capture != 'proven' or demand in _VALUE_DRIVERS, 'value_capture_needs_value_driver')
    score = doc['conviction']
    if type(score) is int:
        _require(capture != 'none' or score <= NO_VALUE_CAPTURE_MAX, 'conviction_exceeds_value_capture')
        explain = revision.get('conviction_explain')
        _require(_text(revision.get('conflicts')), 'conflicts_required')
        _require(isinstance(explain, dict) and _text(explain.get('cause')) and isinstance(explain.get('drivers'), list)
                 and isinstance(explain.get('deductions'), list), 'conviction_explain_required')
        drivers, deductions = _list(explain, 'drivers'), _list(explain, 'deductions')
        _require(drivers and all(map(_text, drivers + deductions)), 'conviction_explain_required')
        doc.update(conflicts=revision['conflicts'], conviction_explain=dict(drivers=drivers, deductions=deductions, cause=explain['cause']))
    nudge = revision.get('chart_nudge', None if full else 0)
    _require(type(nudge) is int and -CHART_NUDGE_MAX <= nudge <= CHART_NUDGE_MAX, 'chart_nudge_invalid')
    proven = any(row['label'] in ('verified_fact', 'directly_tested') for row in doc['claims'])
    if (score == 'unknown' or not proven) and not doc['open_questions']:
        _require(doc.get('unverified_notes'), 'open_questions_required')
        doc['open_questions'] = ['What verified evidence would resolve the unverified claims?']
    doc.update(chart_nudge=nudge, demand_driver=demand, review_tier=tier)
    doc['modules'] = _modules(revision, evidence, doc['identity'], full=full,
                              require_search=tier == 'full_reassessment' or action == 'buy', previous_at=previous_at)
    prior_valuation = prior.get('valuation', {})
    if full or 'valuation' in revision:
        doc['valuation'] = _valuation(revision, prior_valuation, evidence=evidence, identity=doc['identity'], now=now)
    else:
        doc['valuation'] = dict.fromkeys(_VALUATION_FIELDS, 'unknown')
        doc['valuation'].update(receipts=[], cases=prior_valuation.get('cases', {}),
                                bull_history=prior_valuation.get('bull_history', []))
    if 'price_note' in revision:
        _require(_text(revision['price_note']), 'revision_invalid:price_note')
        doc['price_note'] = revision['price_note']
    if action == 'buy':
        _readiness(doc, now, strategy)
        _require(_text(doc.get('why_in')), 'revision_invalid:why_in')
    if action == 'exit':
        doc['exit'] = _exit(revision, doc, prior_claims, citation_history=citation_history, positions=positions,
                            evidence=evidence, now=now)
        return
    if _converts_strategy(revision, positions):
        _require(_text(doc.get('strategy_reason')), 'strategy_change_needs_reason')
        if strategy == 'investment':
            _require(doc['readiness']['state'] == 'ready_invest', 'strategy_change_needs_readiness')
            _readiness(doc, now, strategy)


def _claim_note(row, issue, index):
    key = row.get('id') if isinstance(row, dict) else None
    body = row.get('text', row.get('statement')) if isinstance(row, dict) else row
    return dict(claim_id=key if _text(key) and _CLAIM_ID.fullmatch(key) else None, index=index,
                text=body[:_NOTE_TEXT_MAX] if isinstance(body, str) else '', reason=issue)


def _claim_inputs(revision, strict):
    if strict:
        return list(_row_map(_list(revision, 'claims'), prefix='C', field='claims').values())
    rows = revision.get('claims', [])
    return rows[:LIST_MAX] if isinstance(rows, list) else [rows]


def _claim_explanations(revision, ids, strict):
    if strict:
        changes = _list(revision, 'changes')
    else:
        raw = revision.get('changes')
        changes = raw[:LIST_MAX] if isinstance(raw, list) else []
    explanations, duplicates = {}, set()
    for change in changes:
        key = change.get('claim') if isinstance(change, dict) else None
        if _text(key) and key in ids and _text(change.get('why')) and key not in explanations:
            explanations[key] = change['why']
        elif strict:
            raise _Invalid('revision_invalid:changes')
        elif _text(key) and key in ids:
            duplicates.add(key)
    return {key: value for key, value in explanations.items() if key not in duplicates}


def _claims(revision, *, identity, prior, evidence, receipts, now, branches, strict):
    rows = _claim_inputs(revision, strict)
    ids = Counter(row['id'] for row in rows if isinstance(row, dict) and _text(row.get('id')))
    if strict:
        for missing in prior.keys() - ids.keys():
            raise _Invalid('claim_dropped:' + missing)
    explanations = _claim_explanations(revision, ids, strict)
    class_claims = revision.get('class_claims', [])
    if strict:
        class_claims = _list(revision, 'class_claims')
        _require(all(_text(key) and key in ids for key in class_claims), 'revision_invalid:class_claims')
        _require(revision['class'] == 'unknown' or bool(class_claims), 'class_needs_evidence')
    valid, notes, retained = [], [], {}
    paths = R.anchored_source_paths(evidence.values(), identity, now=now, default_branches=branches) if strict else None
    for index, row in enumerate(rows):
        try:
            key = row.get('id') if isinstance(row, dict) else None
            _require(_text(key) and _CLAIM_ID.fullmatch(key) and ids[key] == 1, 'revision_invalid:claims')
            if strict:
                row_evidence, row_paths = evidence, paths
            else:
                # Evidence in a rejected row must never change another claim's source or prove identity.
                row_evidence = evidence | _checked_evidence(row, receipts, now)
                row_paths = R.anchored_source_paths(row_evidence.values(), identity, now=now, default_branches=branches)
            item = _claim(row, before=prior.get(key), explanations=explanations, identity=identity,
                          evidence=row_evidence, paths=row_paths, branches=branches, now=now)
            valid.append(item)
            if not strict:
                retained.update({ref: row_evidence[ref] for ref in _refs(item)})
        except _Invalid as exc:
            if strict:
                raise
            notes.append(_claim_note(row, str(exc), index))
    kept_ids = {row['id'] for row in valid}
    if not strict:
        class_claims = ([key for key in class_claims[:LIST_MAX] if _text(key) and key in kept_ids]
                        if isinstance(class_claims, list) else [])
    changes = [dict(claim=key, why=why) for key, why in explanations.items() if key in kept_ids]
    return valid, notes, changes, class_claims, retained


def _validate(revision, identity, previous, previous_at, receipts, now, positions, default_branches, archived_claims,
              citation_history):
    _require(_time(now), 'clock_unavailable')
    _require(isinstance(revision, dict), 'revision_invalid:doc')
    _doc_bytes(revision)
    identity = _project_identity(identity)
    previous = previous or {}
    tolerant = revision.get('action') in ('watch', 'hold', 'exit')
    submitted = ({key: revision[key] for key in _CORE_EVIDENCE_FIELDS if key in revision} if tolerant else revision)
    checked = _checked_evidence(submitted, receipts, now)
    evidence = checked if tolerant else {key: row for key, row in receipts.items()
                                         if _time(row.get('retrieved_at')) and row['retrieved_at'] <= now}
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
    active_claims = {row['id']: row for row in previous.get('claims', ())}
    prior_claims = archived_claims | active_claims
    branches = R.github_default_branches(evidence.values(), now=now) if default_branches is None else default_branches
    claims, notes, changes, class_claims, retained = _claims(
        revision, identity=identity, prior=prior_claims, evidence=evidence, receipts=receipts,
        now=now, branches=branches, strict=not tolerant)
    if tolerant:
        evidence.update(retained)
        if notes:
            doc['unverified_notes'] = notes
        if not class_claims:
            doc['class'] = 'unknown'
    doc.update(claims=claims, changes=changes, class_claims=class_claims)
    paths = R.anchored_source_paths(evidence.values(), identity, now=now, default_branches=branches)
    milestones = _row_map(_list(revision, 'milestones'), prefix='M', field='milestones')
    prior_milestones = {row['id']: row for row in previous.get('milestones', ())}
    for missing in prior_milestones.keys() - milestones.keys():
        raise _Invalid('milestone_dropped:' + missing)
    doc['milestones'] = [_milestone(row, prior_milestones.get(key), identity=identity, evidence=evidence,
                                   paths=paths, branches=branches, now=now)
                         for key, row in milestones.items()]
    doc['traders'] = [_trader(row, identity, evidence) for row in _list(revision, 'traders')]
    citations = [citation for row in doc['claims'] + doc['milestones'] for citation in row['citations']]
    anchors = _identity_anchors(evidence, identity, citations, branches)
    doc.update(identity=identity, identity_verified=bool(anchors), identity_anchor_receipts=sorted(anchors),
               identity_anchor_at=max(anchors.values(), default=None))
    _research(revision, doc, previous, prior_claims=prior_claims, citation_history=citation_history, previous_at=previous_at,
              evidence=evidence, positions=positions, now=now)
    if tolerant and isinstance(readiness.get('material_supporting_claims'), list):
        kept_ids = {row['id'] for row in claims}
        doc['readiness'] = dict(readiness, material_supporting_claims=[
            key for key in readiness['material_supporting_claims'][:LIST_MAX] if _text(key) and key in kept_ids])
    if tolerant and doc['readiness']['state'] in ('ready_trade', 'ready_invest') and not readiness_claims_current(doc, now):
        doc['readiness'] = dict(doc['readiness'], state='watch')
    _doc_bytes(doc)
    return doc


def validate(revision, *, identity, previous, receipts, now, positions=(), default_branches=None,
             archived_claims=None, citation_history=None, detailed=False):
    """Validate host receipts and build a normalized revision suitable for persistence."""
    try:
        previous_at = previous.get('at') if previous and 'doc' in previous else None
        prior = previous.get('doc', previous) if previous else {}
        return _validate(revision, identity, prior, previous_at, receipts, now, positions, default_branches,
                         archived_claims or {}, citation_history), None
    except _Invalid as err:
        return None, err if detailed else str(err)


def watch_example():
    return dict(identity={'name': 'Example project'}, action='watch', strategy='trade', **{'class': 'unknown'},
                conviction='unknown', demand_driver='unknown', review_tier='health_check', readiness={'state': 'watch'},
                reason='The publisher has not confirmed this contract.',
                open_questions=['Which official source lists this contract?'],
                invalidators=['The publisher disclaims this contract.'])


def _enum(values):
    return {'type': 'string', 'enum': list(values)}


def _object(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required)}


def revision_schema():
    text = {'type': 'string', 'minLength': 1, 'maxLength': TEXT_MAX}
    strings = {'type': 'array', 'items': text, 'maxItems': LIST_MAX}
    score = {'anyOf': [_enum(('unknown',)), {'type': 'integer', 'minimum': 0, 'maximum': 100}]}
    dimension = _object(dict(score=score, receipts=strings), ('score',))
    capture = _object(dict(dimension['properties'], state=_enum(_CAPTURE_STATES)), ('score',))
    module = _object(dict(status=_enum(MODULE_STATES), reason=text, receipts=strings), ('status',))
    properties = dict(action=_enum(ACTIONS), strategy=_enum(STRATEGIES), **{'class': _enum(CLASSES)},
                      review_tier=_enum(TIERS), demand_driver=_enum((*DEMAND, 'unknown')), conviction=score,
                      identity=_object(dict(name=text, ticker=text, site=text, repo=text, accounts=strings, receipts=strings)),
                      reason=text, open_questions=strings, invalidators=strings, strengtheners=strings,
                      readiness=_object(dict.fromkeys(_READY_TEXT, text) | dict(
                          state=_enum(READINESS), material_supporting_claims=strings, critical_uncertainties=strings,
                          horizon_days={'type': 'integer', 'minimum': 1}), ('state',)),
                      assessment=dict(_object({name: {'anyOf': [
                          capture if name == 'token_value_capture' else dimension, _enum(('unknown',))]}
                          for name in DIMENSIONS}), additionalProperties=False),
                      modules=dict(_object({name: {'anyOf': [module, _enum(('unknown',))]} for name in MODULES}),
                                   additionalProperties=False),
                      valuation=_object(dict(cases=_object(dict.fromkeys(_CASES, {'type': 'object'})), receipts=strings)),
                      claims={'type': 'array', 'items': _object(dict(id=text, text=text, label=_enum(LABELS),
                          topic=_enum(LIFETIME_S), importance=_enum(IMPORTANCE), status=_enum(STATUSES),
                          scope=_enum(('subject', 'comparative'))))})
    properties['demand_driver']['description'] = (
        'Investment requires utility or revenue. Unknown is only valid for trade without a buy.')
    properties['assessment']['description'] = 'Buys, conversions and investment holds/exits require every dimension.'
    properties['modules']['description'] = 'Use a fresh contradicting_search receipt for a buy or full_reassessment.'
    properties['valuation']['description'] = 'May be omitted on a watch. Full assessments require bear, base and bull.'
    return dict(_object(properties, ('identity', 'action', 'strategy', 'class', 'review_tier', 'conviction',
                                    'readiness', 'reason', 'invalidators')), examples=[watch_example()])


def _repair(field, expected, allowed=(), *, example=None):
    item = dict(field=field, expected=expected)
    if allowed:
        item['allowed'] = list(allowed)
    if example is not None:
        item['example'] = example
    return item


def _case_example():
    return dict(mcap_usd='unknown', future_supply='unknown', implied_token_price='unknown',
                dilution_adjusted_multiple='unknown', horizon_days=30, what_must_happen='The milestone is reached.',
                uncertainty='Supply and valuations still need verification.')


_REPAIRS = {
    'stale_seq': ('expected_seq', 'Read the latest sequence for this exact coin, or use 0 for its first revision.'),
    'clock_unavailable': ('host_clock', 'Retry on a later wake after the host clock becomes available.'),
    'clock_regressed': ('host_clock', 'Wait until the host clock reaches the last saved revision.'),
    'invalidators_required': ('invalidators', 'Supply a non-empty list of conditions that invalidate the thesis.'),
    'open_questions_required': ('open_questions', 'List what you still need to verify when conviction is unknown or unproven.'),
    'class_needs_evidence': ('class_claims', 'List saved or supplied claim IDs supporting the class, or use class unknown.'),
    'conflicts_required': ('conflicts', 'Describe conflicting evidence when conviction is numeric.'),
    'conviction_explain_required': ('conviction_explain', 'Supply cause text, a non-empty drivers list, and a deductions list.'),
    'conviction_exceeds_value_capture': ('conviction', 'Use unknown or an integer from 0 to 30 when token value capture is none.'),
    'chart_nudge_invalid': ('chart_nudge', 'Use an integer from -5 to 5.'),
    'readiness_needs_numeric_conviction': ('conviction', 'Supply an evidence-backed integer from 0 to 100.'),
    'readiness_claims_invalid': ('readiness.material_supporting_claims', 'Supply unique material claim IDs with fresh exact-coin support.'),
    'strategy_change_needs_readiness': ('readiness.state', 'Use ready_invest and supply investment readiness evidence.'),
    'strategy_change_needs_reason': ('strategy_reason', 'Explain the change to the strategy governing the open position.'),
    'valuation_needs_exact_coin': ('valuation.receipts', 'Cite dated market, source, product, or chain evidence bound to this exact coin.'),
    'valuation_implied_price_mismatch': ('valuation.cases', 'Set implied_token_price to mcap_usd divided by future_supply.'),
    'valuation_multiple_mismatch': ('valuation.cases', 'Set dilution_adjusted_multiple to implied_token_price divided by price_usd, or unknown.'),
    'bull_change_unexplained': ('valuation.bull_history', 'Keep the saved history and append a dated reason when the bull case changes.'),
    'exit_position_unknown': ('exit.order_id', 'Use the exact open order ID from invest_portfolio.'),
    'exit_needs_deteriorated_claims': ('exit.claims', 'List distinct deteriorated claim IDs, at least two for cumulative deterioration.'),
    'exit_missing_expected_impact': ('exit.impact_on_expected_outcome', 'Explain how the deterioration changes the expected outcome.'),
    'exit_claim_not_material': ('exit.claims', 'Use material or critical subject claims from the frozen basis, or explain new material claims.'),
    'exit_claim_promoted': ('claims.importance', 'Keep the prior importance when using this claim to support an exit.'),
    'exit_entry_unavailable': ('exit.order_id', 'The exact position entry thesis could not be verified.'),
    'exit_history_unverifiable': ('exit.claims', 'The host could not verify earlier receipt content for this position. Report the journal issue.'),
    'exit_needs_new_observation': ('claims.citations', 'Cite a fresh exact-coin contradiction first observed after the fill or premise adoption.'),
    'exit_valuation_below_frozen_bull': ('valuation.price_usd', 'Supply evidenced price above the frozen bull value.'),
    'exit_milestone_missing': ('milestones', 'Record a missed material or critical milestone and its dated evidence.'),
    'catalyst_exit_needs_trade_strategy': ('exit.kind', 'Use catalyst_gone only for a trade position with a material catalyst claim.'),
    'trader_exit_needs_thesis_evidence': ('claims.citations', 'Include fresh exact-coin evidence independent of the trader signal.'),
}


def _field_repair(field, revision):
    enums = {'strategy': STRATEGIES, 'action': ACTIONS, 'class': CLASSES, 'review_tier': TIERS,
             'readiness': READINESS, 'demand_driver': _demand_options(revision), 'exit.kind': CONVICTION_LOSS,
             'claims.label': LABELS, 'claims.topic': LIFETIME_S, 'claims.status': STATUSES,
             'claims.scope': ('subject', 'comparative'), 'claims.importance': IMPORTANCE,
             'claims.detail': _DURABLE_DETAILS}
    if field == 'readiness':
        return _repair('readiness.state', 'Pass readiness as an object, for example {"state":"watch"}.', READINESS)
    if field in enums:
        detail = 'Use one of the allowed values.'
        if field == 'demand_driver':
            detail = ('Use utility or revenue for investment.' if revision.get('strategy') == 'investment'
                      else 'Use a demand driver from the trade enum. Unknown is allowed on a watch.')
        return _repair(field, detail, enums[field])
    if field == 'valuation.cases' or field in {f'valuation.cases.{name}' for name in _CASES}:
        is_cases = field == 'valuation.cases'
        return _repair(field, ('Pass an object with exactly bear, base and bull. ' if is_cases else '') +
                       'Each case needs positive numbers or "unknown" for mcap_usd, future_supply, implied_token_price '
                       'and dilution_adjusted_multiple, a positive integer horizon_days, and text in what_must_happen '
                       'and uncertainty. key_assumptions and comparables are optional text arrays.',
                       example={name: _case_example() for name in _CASES} if is_cases else _case_example())
    if field == 'accounts':
        return _repair('identity.accounts', 'Pass an array of account URL strings, or an empty array.',
                       example=['https://x.com/example_project'])
    if field == 'milestones':
        return _repair(field, 'Pass an array of milestone objects with unique M1-style IDs and UTC epoch deadlines. '
                       'Use pending, met or missed. Met and missed require dated evidence.', example=[dict(
                           id='M1', deliverable='Public release', verification='Check official releases',
                           importance='material', original_deadline=1798761600, deadline=1798761600,
                           status='pending', history=[], citations=[])])
    if field == 'traders':
        return _repair(field, 'Pass a list of tool-backed trader observations with trader_id, thesis_state, horizon '
                       '(short, long, unknown), conviction (rising, falling, flat, unknown), and optional independent_of.',
                       example=[dict(trader_id='<listed_trader_id>', thesis_state='unavailable', horizon='unknown', conviction='unknown')])
    expected = {
        'identity': 'Pass network and contract as the top-level subject and pass identity as an object for that coin.',
        'arguments': 'Pass exactly network, mint, expected_seq and revision as the tool arguments.',
        'doc': f'Pass revision as a JSON object no larger than {DOC_MAX_BYTES} bytes.',
        'conviction': 'Use unknown or an integer from 0 to 100.',
        'claims': 'Pass an array of claims with unique IDs such as C1.',
        'changes': 'Pass objects with claim and why fields for the changed claims.',
        'class_claims': 'Pass an array of valid claim IDs.',
        'citations': 'Pass citations as objects with a host receipt ID in receipt.',
        'valuation': 'Pass an object with positive numbers or unknown, receipts, and bear, base and bull cases.',
        'exit.new_material': 'Pass objects with claim and why_material for new exit claims.',
        'claims.compared_to': 'Provide a different exact coin identity for a comparative claim only.',
        'milestones.history': 'Pass ordered events with timestamp, deadline and reason.',
    }
    if field.startswith('assessment.'):
        if field.endswith('.token_value_capture'):
            return _repair(field, 'Supply score (unknown or 0–100), receipts, and state from the allowed values.',
                           _CAPTURE_STATES, example={'score': 'unknown', 'state': 'unknown', 'receipts': []})
        return _repair(field + '.score', 'Supply an object with score (unknown or 0–100) and receipt IDs for a score.')
    if field in ('open_questions', 'invalidators', 'strengtheners', 'identity.accounts'):
        return _repair(field, 'Pass an array of non-empty strings.')
    return _repair(field, expected.get(field, f'Use non-empty text of at most {TEXT_MAX} characters.'))


def _reason_repairs(reason, revision, positions):
    code, _, subject = reason.partition(':')
    if code == 'trader_thesis_invalid':
        return [_repair('traders[].thesis_state', 'For stored, supply a FOMO thesis or J7 trader-signal receipt for this coin '
                        'in thesis_receipt. For not_stored or unavailable, omit thesis_receipt or set it to null.',
                        ('stored', 'not_stored', 'unavailable'), example={'thesis_state': 'not_stored', 'thesis_receipt': None})]
    if code in _REPAIRS:
        return [_repair(*_REPAIRS[code])]
    if code == 'contradicting_search_required':
        return [_repair('modules.contradicting_search.receipts', 'Use a host search receipt obtained after the previous revision. '
                        'Set status to completed or partial and give a reason if partial.',
                        example={'status': 'completed', 'receipts': ['<fresh_host_search_receipt_id>']})]
    if code == 'revision_invalid':
        return [_field_repair(subject, revision)]
    if code in ('assessment_incomplete', 'modules_incomplete'):
        field, allowed = ('assessment', DIMENSIONS) if code == 'assessment_incomplete' else ('modules', MODULES)
        entries = revision.get(field)
        if isinstance(entries, dict):
            missing = [name for name in allowed if name not in entries] if _full_assessment(revision, positions) else []
            extra = [name for name in entries if name not in allowed]
            errors = [_repair(field + '.' + name, 'Supply this required field as an object.') for name in missing]
            if extra:
                errors.append(_repair(field, 'Remove these unsupported keys: ' + ', '.join(str(name)[:50] for name in extra[:10]), allowed))
            if errors:
                return errors
        return [_repair(field, 'Pass an object keyed by the allowed names.', allowed)]
    if code == 'readiness_incomplete':
        ready = revision.get('readiness', {})
        fields = [_repair('readiness.' + field, 'Supply a non-empty explanation.')
                  for field in _READY_TEXT if not _text(ready.get(field))]
        if not isinstance(ready.get('critical_uncertainties'), list) or not all(map(_text, ready['critical_uncertainties'])):
            fields.append(_repair('readiness.critical_uncertainties', 'Pass an array of uncertainty texts.'))
        if type(ready.get('horizon_days')) is not int or ready['horizon_days'] <= 0:
            fields.append(_repair('readiness.horizon_days', 'Use a positive integer.'))
        return fields
    if code == 'readiness_mismatch':
        return [_repair('readiness.state', 'Match readiness to the chosen strategy.',
                        ('ready_trade' if revision.get('strategy') == 'trade' else 'ready_invest',))]
    if code in ('investment_needs_value_driver', 'value_capture_needs_value_driver'):
        return [_repair('demand_driver', 'A proven value-capture or investment thesis needs a utility or revenue driver.', _VALUE_DRIVERS)]
    if code == 'exit_reason_not_conviction_loss':
        return [_field_repair('exit.kind', revision)]
    if code == 'module_invalid':
        return [_repair(f'modules.{subject}', 'Use a status from the enum. Completed needs receipts. Other statuses need a reason.', MODULE_STATES)]
    if code == 'dimension_unsupported':
        return [_repair(f'assessment.{subject}.receipts', 'Supply host receipt IDs for the score or use score unknown.')]
    if code == 'research_receipt_other_subject':
        return [_repair(subject, 'Pass an array of host receipt IDs for this exact network and mint. Move other-coin '
                        'evidence to a comparative claim with compared_to.', example=['<same_coin_host_receipt_id>'])]
    if code.startswith('receipt_') and code != 'receipt_other_subject':
        return [_repair('receipts', f'Replace {subject[:120]!r} with an existing host receipt retrieved by this wake or earlier.')]
    if code in ('claim_dropped', 'claim_repurposed'):
        return [_repair(f'claims[{subject}]', 'Carry forward the saved entry with its original ID and scope.')]
    if code == 'milestone_dropped':
        return [_repair(f'milestones[{subject}]', 'Copy this saved milestone into the draft with the same ID and original_deadline. '
                        'Record progress using status and dated citations.')]
    if code == 'milestone_original_changed':
        return [_repair(f'milestones[{subject}].original_deadline', 'Keep the saved original_deadline. If the schedule changed, '
                        'update deadline and append a history entry with at, deadline, and reason.')]
    if code == 'claim_change_unexplained':
        return [_repair('changes', f'Add an object with claim={subject!r} and explain why it changed.')]
    if code == 'review_by_invalid':
        return [_repair(f'claims[{subject}].review_by', 'Use a UTC epoch second within the evidence lifetime for the topic.')]
    if code == 'citation_invalid':
        return [_repair(f'citations[{subject.split(":", 1)[0]}]',
                        'Use the exact receipt and passage, observation or chain_query. Give stance, proves and does_not_prove.',
                        ('supports', 'contradicts'))]
    if code in ('directly_tested_needs_product_receipt', 'label_unsupported', 'receipt_other_subject', 'claim_unverifiable_freshness'):
        return [_repair(f'claims[{subject}].citations', 'Use fresh exact-subject receipts that support the label, or lower the claim to an inference.')]
    if code.startswith('milestone_'):
        return [_repair(f'milestones[{subject}]', 'Keep prior deadline history and cite dated evidence for a met or missed status.')]
    return [_repair('traders', 'Use stored trader and thesis receipt IDs that bind the observation to this coin.')]


def revision_refusal(reason, revision=None, *, positions=()):
    revision = revision if isinstance(revision, dict) else {}
    repair = reason.repair if isinstance(reason, _Invalid) else None
    reason = str(reason)
    errors = [repair] if repair else _reason_repairs(reason, revision, positions)
    ready = revision.get('readiness')
    if (reason not in ('revision_invalid:readiness', 'revision_invalid:doc', 'revision_invalid:identity', 'stale_seq')
            and (not isinstance(ready, dict) or ready.get('state') not in READINESS)):
        errors.append(_field_repair('readiness', revision))
    message = ' '.join(f"{item['field']}: {item['expected']}" +
                       (f" Allowed: {', '.join(item['allowed'])}." if item.get('allowed') else '') +
                       (f" Example: {json.dumps(item['example'], separators=(',', ':'))}" if 'example' in item else '')
                       for item in errors)
    return dict(state='refused', reason=reason, message=message, errors=errors)


def is_shape_refusal(reply):
    reason = reply.get('reason')
    return (reply.get('state') == 'refused' and isinstance(reason, str)
            and reason.split(':', 1)[0] in _SHAPE_REFUSALS)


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


def _archived_claims(conn, key, versions):
    archived = {}
    for seq in set(versions.values()):
        revision = _revision(conn, *key, seq)
        if revision:
            for row in revision['doc']['claims']:
                if versions.get(row['id']) == seq:
                    archived[row['id']] = row
    return archived


def _exit_citation_history(conn, key):
    rows = conn.execute('''SELECT MIN(thesis.at), json_extract(claim.value,'$.id'),
        json_extract(claim.value,'$.status'), json_extract(claim.value,'$.scope'),
        json_extract(claim.value,'$.topic'), citation.value, receipt.sha256
        FROM invest_theses AS thesis
        JOIN json_each(thesis.doc,'$.claims') AS claim
        JOIN json_each(claim.value,'$.citations') AS citation
        LEFT JOIN invest_receipts AS receipt ON receipt.id=json_extract(citation.value,'$.receipt')
        WHERE thesis.network=? AND thesis.mint=?
        GROUP BY 2,3,4,5,6,7''', key)
    history = []
    for at, cid, status, scope, topic, raw, digest in rows:
        citation = json.loads(raw)
        if digest:
            citation['source_sha256'] = digest
        history.append((at, dict(id=cid, status=status, scope=scope, topic=topic), citation))
    return history


def _position_exit_context(conn, key, row, identity, actor_id, now, replay_run_id):
    anchors = _exit_anchors(conn, key, row)
    if anchors is None:
        return row
    receipts = R.prior_coin_receipts(conn, actor_id=actor_id, identity=identity, through=now, replay_run_id=replay_run_id)
    return dict(row, exit_anchors=anchors, prior_receipts=[
        (receipt, at, sha, _normalized_passage(extract or ''), _masked_exit_text(extract or ''))
        for receipt, at, sha, extract in receipts])


def append(conn, *, network, mint, actor_id, expected_seq, revision, now, positions=(), replay_run_id=None, check=False):
    key = _identity(dict(network=network, mint=mint))
    if key is None or not isinstance(revision, dict):
        return revision_refusal('revision_invalid:identity' if key is None else 'revision_invalid:doc', revision)
    identity = revision.get('identity')
    if not isinstance(identity, dict) or any(identity.get(field) is not None for field in ('network', 'mint')) and _identity(identity) != key:
        return revision_refusal('revision_invalid:identity', revision)
    if not _time(now):
        return revision_refusal('clock_unavailable', revision)
    try:
        _doc_bytes(revision)
    except _Invalid as err:
        return revision_refusal(str(err), revision)
    with nullcontext() if check else write_transaction(conn):
        if not check:
            ensure_schema(conn)
        before = latest(conn, *key)
        current = before['seq'] if before else 0
        if type(expected_seq) is not int or expected_seq != current:
            return revision_refusal('stale_seq', revision)
        if before and now < before['at']:
            return revision_refusal('clock_regressed', revision)
        claims = revision.get('claims')
        comparisons = [claim.get('compared_to') for claim in claims if isinstance(claim, dict)
                       and claim.get('scope') == 'comparative'] if isinstance(claims, list) else []
        branches = R.journal_github_default_branches(conn, [identity, *comparisons], now=now)
        previous_doc = before['doc'] if before else {}
        versions = previous_doc.get('inactive_claim_versions', {})
        archived = _archived_claims(conn, key, versions)
        if archived.keys() != versions.keys():
            return dict(state='unknown', reason='invest_claim_history_unavailable')
        identity = dict(identity, network=key[0], mint=key[1])
        receipts = R.get(conn, _refs(revision))
        citation_history = (_exit_citation_history(conn, key)
                            if before and receipts and revision.get('action') == 'exit' else None)
        proposed = revision.get('exit')
        if revision.get('action') == 'exit' and receipts and isinstance(proposed, dict):
            try:
                positions = [_position_exit_context(conn, key, row, identity, actor_id, now, replay_run_id)
                             if row.get('entry_basis') and row['order_id'] == proposed.get('order_id') else row
                             for row in positions]
            except R.ExitHistoryUnverifiable:
                return revision_refusal('exit_history_unverifiable', revision)
        doc, refusal = validate(revision, identity=identity, previous=before,
                                receipts=receipts, now=now, positions=positions, default_branches=branches,
                                archived_claims=archived, citation_history=citation_history, detailed=True)
        if refusal:
            return revision_refusal(refusal, revision, positions=positions)
        seq = current + 1
        conviction = doc['conviction'] if type(doc['conviction']) is int else None
        kept = {row['id'] for row in doc['claims']}
        # Keep previous accepted IDs reserved without carrying their proof into a current decision.
        inactive = versions | {row['id']: current for row in previous_doc.get('claims', []) if row['id'] not in kept}
        inactive = {claim_id: at_seq for claim_id, at_seq in inactive.items() if claim_id not in kept}
        if inactive:
            doc['inactive_claim_versions'] = inactive
        dropped = [dict(claim_id=note['claim_id'], index=note['index'], reason=note['reason'],
                        errors=_reason_repairs(note['reason'], revision, positions))
                   for note in doc.get('unverified_notes', [])]
        try:
            packed = _doc_bytes(doc).decode('utf-8')
        except _Invalid as err:
            return revision_refusal(err, revision, positions=positions)
        response = dict(state='valid' if check else 'appended', changed_claims=[change['claim'] for change in doc['changes']])
        if not check:
            conn.execute('INSERT INTO invest_theses VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                         (*key, seq, now, actor_id, doc['class'], doc['strategy'], doc['action'], doc['readiness']['state'],
                          conviction, doc['reason'], packed))
            response.update(seq=seq, doc=doc)
        if dropped:
            response['dropped_claims'] = dropped
        return response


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
