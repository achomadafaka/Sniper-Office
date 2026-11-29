"""Paper-only Omo cycle (vendor pipeline.server.ts and omo-brain.server.ts, 48a86f9).

Copyright (c) 2026 omo. The full MIT notice is in omo_prompt.py.
The Office filler owns position management. This service journals the model's
decision before handing any bound buy to the existing sealed paper order path.
"""
import argparse
from contextlib import closing
import fcntl
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import time

from ..desk import chains as CH, fomo_reader as FR
from .omo_prompt import CLOSE_REVIEWS, DECISION_SHADOW, HELD_REVIEWS, LESSONS_ADDENDUM, SYSTEM
from . import (
    omo_chart, omo_close_reviews, omo_dossiers, omo_events, omo_hold_reviews, omo_misses,
    omo_lessons, omo_pool_trades, omo_stalks, omo_summary, omo_theses,
)

BOOK = 'omo-1'
MODEL = 'claude-opus-5-5'
SCHEMA = '''CREATE TABLE IF NOT EXISTS cycles(
    id INTEGER PRIMARY KEY, at REAL NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory(topic TEXT PRIMARY KEY, note TEXT NOT NULL, cycle_id INTEGER NOT NULL);'''
CALLS = {'buying', 'stalking', 'pass'}
PREVIEW_FIELDS = (('symbol', 32), ('network', 32), ('mint', 256), ('source', 32))
PREVIEW_LIMIT = 16
LOG = logging.getLogger(__name__)
JSON_FENCE = re.compile(r'\A```(?:json)?\s*(.*?)\s*```\Z', re.IGNORECASE | re.DOTALL)
RETRY_FORMAT = ('\n\nOutput exactly one complete JSON object and nothing else. No Markdown fences. '
                'Use a verdicts array and the exact supplied model labels.')


def _json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


def recent(path, *, limit=10, before_id=None):
    base = dict(book_id=BOOK, cycles=[], next_before_id=None)
    if type(limit) is not int or not 1 <= limit <= 50 or (
            before_id is not None and (type(before_id) is not int or not 0 <= before_id < 2**63)):
        return dict(base, state='unknown', reason='paging_invalid')
    if not path or not Path(path).is_file():
        return dict(base, state='unknown', reason='pipeline_db_missing')
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
            rows = conn.execute('SELECT payload FROM cycles WHERE (? IS NULL OR id<?) ORDER BY id DESC LIMIT ?',
                                (before_id, before_id, limit + 1)).fetchall()
            if before_id is None:
                base['active_stalks'] = [{k: v for k, v in row.items() if k != 'prior_verdict'}
                                         for row in omo_stalks.active(conn, time.time())]
        reports = [json.loads(row[0]) for row in rows[:limit]]
        for report in reports:
            if isinstance(report, dict):
                report.pop('held_review_diagnostics', None)
        return dict(base, state='known', cycles=reports, next_before_id=reports[-1]['id'] if len(rows) > limit else None)
    except (OSError, sqlite3.Error, ValueError):
        return dict(base, state='unknown', reason='pipeline_db_unreadable')


def _text(value, size=400):
    return value.strip()[:size] if isinstance(value, str) and value.strip() else None


def _rows(doc, name, limit):
    value = doc.get(name)
    return value[:limit] if isinstance(value, list) else []


def _number(value, lower, upper):
    return value if type(value) in (float, int) and math.isfinite(value) and lower <= value <= upper else None


def _ungraded(candidates, seen, reason):
    return [dict(symbol=row['symbol'], model_symbol=row['model_symbol'], network=row['network'],
                 mint=row['mint'], pool=row.get('pool'), status='ungraded', fomo=None, checks=[], reason=reason,
                 required_verdict=True, model=MODEL)
            for row in candidates if row.get('required_verdict') and row['model_symbol'] not in seen]


def _reject_constant(_):
    raise ValueError('non_finite_json')


def _model_json(text, *, stalk=False):
    """Keep malformed optional fields local and let thesis validation reject bad numbers."""
    original_pairs = {}

    def keep_pairs(pairs):
        obj = dict(pairs)
        original_pairs[id(obj)] = pairs
        return obj

    def clean_held_reviews(doc, invalid_rows=(), invalid_forecasts=()):
        field = omo_hold_reviews.OUTPUT_FIELD
        if not isinstance(doc, dict):
            return doc
        if sum(key == field for key, _ in original_pairs[id(doc)]) > 1:
            doc[field] = False
        positions = doc.get(field)
        if not isinstance(positions, list):
            return doc
        clean = []
        for index, row in enumerate(positions):
            if isinstance(row, dict):
                pairs = original_pairs[id(row)]
                if index in invalid_rows or len(pairs) != len(row):
                    # Keep each claimed ID non-actionable, including if a separate row repeats it.
                    clean.extend({'order_id': value} for key, value in pairs if key == 'order_id' and type(value) is str)
                    continue
            if index in invalid_rows:
                clean.append(False)
            else:
                if index in invalid_forecasts and isinstance(row, dict):
                    row['forecast'] = False
                clean.append(row)
        doc[field] = clean
        return doc

    try:
        return clean_held_reviews(json.loads(text, parse_constant=_reject_constant, object_pairs_hook=keep_pairs))
    except ValueError as exc:
        if str(exc) != 'non_finite_json':
            raise
        marker = object()
        original_pairs.clear()
        try:
            doc = json.loads(text, parse_constant=lambda _: marker, object_pairs_hook=keep_pairs)
        except (ValueError, RecursionError):
            raise exc from None
        if not isinstance(doc, dict):
            raise
        # Inspect overwritten keys too. Strict decoding would reject their constants.
        pending = [((), None, None, doc)]
        invalid = set()
        invalid_positions, invalid_position_forecasts = set(), set()
        while pending:
            path, parent, key, value = pending.pop()
            if value is marker:
                if path[0] in ('decision_shadow', 'close_reviews'):
                    invalid.add(path[0])
                elif path[0] == omo_hold_reviews.OUTPUT_FIELD:
                    if len(path) > 1 and type(path[1]) is int:
                        if path[2:3] == ('forecast',):
                            invalid_position_forecasts.add(path[1])
                        else:
                            invalid_positions.add(path[1])
                    else:
                        invalid.add(path[0])
                elif (path[-2:-1] == ('my_thesis',)
                      and key in ('horizon_min', 'target_price_usd', 'target_mcap_usd', 'stop_price_usd')
                      and ((len(path) == 4 and path[0] == 'verdicts' and type(path[1]) is int)
                           or (stalk and path[:-2] in ((), ('verdict',))))):
                    parent[key] = math.nan
                else:
                    raise
            elif isinstance(value, dict):
                pending.extend((path + (key,), value, key, child) for key, child in original_pairs[id(value)])
            elif isinstance(value, list):
                pending.extend((path + (index,), value, index, child) for index, child in enumerate(value))
        for field in invalid:
            doc[field] = False  # Existing field validators report it as invalid, not absent.
        return clean_held_reviews(doc, invalid_positions, invalid_position_forecasts)


def validate_prediction(thesis, *, entry_price=None, entry_mcap=None):
    """Normalize a forecast against the supplied exact entry evidence."""
    if not isinstance(thesis, dict):
        return dict(state='invalid', reason='thesis_not_object')

    def usd(field, source):
        value = source.get(field)
        return value if omo_misses._finite_positive(value) else None

    entry_price = entry_price if omo_misses._finite_positive(entry_price) else None
    entry_mcap = entry_mcap if omo_misses._finite_positive(entry_mcap) else None
    price, cap, stop = (usd(field, thesis) for field in ('target_price_usd', 'target_mcap_usd', 'stop_price_usd'))
    horizon = thesis.get('horizon_min')
    horizon = horizon if type(horizon) is int and horizon in omo_misses.THESIS_HORIZONS else None
    claim, basis = _text(thesis.get('claim'), 240), _text(thesis.get('target_basis'), 160)
    invalid = (
        ('claim_missing', not claim),
        ('invalid_horizon', horizon is None),
        ('invalid_target_price', thesis.get('target_price_usd') is not None and price is None),
        ('invalid_target_mcap', thesis.get('target_mcap_usd') is not None and cap is None),
        ('target_missing', price is None and cap is None),
        ('target_basis_missing', not basis),
        ('invalid_stop_price', stop is None),
        ('entry_price_unavailable', entry_price is None),
        ('entry_mcap_unavailable', cap is not None and entry_mcap is None),
        ('target_price_not_above_entry', price is not None and entry_price is not None and price <= entry_price),
        ('target_mcap_not_above_entry', cap is not None and entry_mcap is not None and cap <= entry_mcap),
        ('stop_price_not_below_entry', stop is not None and entry_price is not None and stop >= entry_price),
    )
    reason = next((name for name, failed in invalid if failed), None)
    return dict(claim=claim, catalyst=_text(thesis.get('catalyst'), 160), horizon_min=horizon,
                proves_wrong=_text(thesis.get('proves_wrong'), 160), target_price_usd=price, target_mcap_usd=cap,
                target_basis=basis, stop_price_usd=stop, entry_price_usd=entry_price, entry_mcap_usd=entry_mcap,
                state='invalid' if reason else 'valid', reason=reason)


def _thesis_fields(row, candidate, thinking_at):
    fields = {}
    if 'my_thesis' in row:
        market = candidate.get('market')
        market = market if isinstance(market, dict) else {}
        observed = market.get('market_fetched_at')
        exact = (CH.valid_address(candidate.get('pool')) and CH.same_address(market.get('pool'), candidate['pool'])
                 and market.get('state') == 'observed')
        timely = thinking_at is None or (omo_misses._finite_positive(observed)
                                         and 0 <= thinking_at - observed <= omo_misses.WINDOW)
        seen = market if exact and timely else {}
        thesis = validate_prediction(row['my_thesis'], entry_price=seen.get('price_usd'),
                                     entry_mcap=seen.get('market_cap_usd'))
        if thesis['state'] == 'valid' and omo_misses._finite_positive(thinking_at):
            thesis['authored_at'] = thinking_at
        fields['my_thesis'] = thesis
    if isinstance(row.get('thesis_checks'), list):
        checks = []
        for check in _rows(row, 'thesis_checks', 4):
            if not isinstance(check, dict):
                continue
            source, claim = _text(check.get('source'), 80), _text(check.get('claim'), 180)
            if not source or not claim:
                continue
            status, evidence = check.get('status'), _text(check.get('evidence'), 180)
            if status not in ('verified', 'refuted') or not evidence:
                status = 'uncheckable'
            checks.append(dict(source=source, claim=claim, status=status, evidence=evidence))
        fields['thesis_checks'] = checks
    return fields


def _parse(raw, candidates, *, stalk=False, shadow_symbol=None, review_ids=(), thinking_at=None,
           held=(), show_held=False, lessons=False):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('empty_model_text')
    if len(raw) > 60_000:
        raise ValueError('model_text_too_large')
    text = raw.strip().removeprefix('\ufeff').strip()
    fenced = JSON_FENCE.fullmatch(text)
    doc = _model_json(fenced[1] if fenced else text, stalk=stalk)
    if not isinstance(doc, dict):
        raise ValueError('model_json_not_object')
    single = stalk and len(candidates) == 1
    candidate_board = [row for row in candidates if not omo_hold_reviews.is_held(row, held)]
    rows = doc.get('verdicts')
    if single and not isinstance(rows, list):
        shorthand = doc.get('verdict', doc)
        if isinstance(shorthand, dict) and ('call' in shorthand or 'status' in shorthand):
            rows = [shorthand]
    if not isinstance(rows, list):
        raise ValueError('missing_verdicts_array')
    labels = {entry['model_symbol']: entry for entry in candidate_board}
    verdicts, seen = [], set()
    fomo = _number(doc.get('fomo'), 0, 100)
    for row in rows[:32]:
        if not isinstance(row, dict):
            continue
        label = row.get('symbol', candidates[0]['model_symbol'] if single else None)
        call = row.get('call', row.get('status') if single else None)
        if not isinstance(label, str) or not isinstance(call, str):
            continue
        candidate = labels.get(label)
        if not candidate or label in seen or call not in CALLS:
            continue
        seen.add(label)
        reason = _text(row.get('reason'))
        trigger = omo_stalks.valid_trigger(row.get('trigger')) if call == 'stalking' else None
        if call == 'stalking' and trigger is None:
            call = 'pass'
            reason = _text('stalk_requires_valid_machine_trigger' + (f': {reason}' if reason else ''))
        verdicts.append(dict(symbol=candidate['symbol'], model_symbol=label,
                             network=candidate['network'], mint=candidate['mint'], pool=candidate['pool'],
                             ticket_id=candidate.get('ticket_id'), status=call, fomo=fomo,
                             checks=[t for item in _rows(row, 'checks', 8) if (t := _text(item))],
                             reason=reason, entry=_text(row.get('entry')),
                             invalidation=_text(row.get('invalidation')), model=MODEL,
                             required_verdict=bool(candidate.get('required_verdict')),
                             **_thesis_fields(row, candidate, thinking_at),
                             **({'trigger': trigger, 'cancel': omo_stalks.valid_trigger(row.get('cancel'))}
                                if trigger else {})))
        if lessons and (cited := list(dict.fromkeys(value for value in _rows(row, 'cited_rules', 32)
                                                     if type(value) is int and 0 < value < 2**63))[:4]):
            verdicts[-1]['cited_rules'] = cited
    if single and candidate_board and not verdicts:
        raise ValueError('stalk_verdict_unbound')
    verdicts.extend(_ungraded(candidate_board, seen, 'model_omitted_required_verdict'))
    remember = [dict(topic=topic, note=note, **(omo_lessons.remember_fields(row, verdicts) if lessons else {}))
                for row in _rows(doc, 'remember', 2) if isinstance(row, dict)
                and (topic := _text(row.get('topic'), 64)) and (note := _text(row.get('note')))]
    pause = doc.get('break')
    if isinstance(pause, dict) and pause.get('taking') is True:
        pause = dict(taking=True, minutes=_number(pause.get('minutes'), 2, 25) or 2,
                     reason=_text(pause.get('reason')))
    else:
        pause = dict(taking=False)
    # Other original display fields are retained only as bounded JSON data.
    extras = {name: _rows(doc, name, cap) for name, cap in
              [('thoughts', 12), ('actions', 4), ('theses', 3), ('watchlist', 5)]}
    extras['screen'] = doc['screen'] if isinstance(doc.get('screen'), dict) else None
    result = dict(verdicts=verdicts, remember=remember, fomo=fomo, **{'break': pause}, **extras)
    if shadow_symbol is not None:
        reply = doc.get('decision_shadow')
        if reply is None:
            result['decision_shadow'] = dict(state='unavailable', reason='shadow_reply_missing')
        elif (not isinstance(reply, dict) or reply.get('symbol') != shadow_symbol
              or reply.get('call') not in ('buy', 'pass') or not (why := _text(reply.get('reason')))):
            result['decision_shadow'] = dict(state='unavailable', reason='shadow_reply_invalid')
        else:
            result['decision_shadow'] = dict(state='recorded', call=reply['call'], reason=why)
    if review_ids:
        result['close_review_answers'] = omo_close_reviews.parse(doc.get('close_reviews'), review_ids)
    if show_held:
        field = omo_hold_reviews.OUTPUT_FIELD
        wire = json.loads(fenced[1] if fenced else text, parse_constant=str)
        diagnostics = dict(present=field in wire)
        if field in wire:
            preview = json.dumps(wire[field], ensure_ascii=True, separators=(',', ':'))
            diagnostics.update(raw_preview=preview[:4096], raw_truncated=len(preview) > 4096)
        result['held_review_answers'] = omo_hold_reviews.parse(doc.get(field), held, diagnostics=diagnostics)
        result['held_review_diagnostics'] = diagnostics
    return result


def _save(conn, doc):
    with conn:
        conn.execute('UPDATE cycles SET payload=? WHERE id=?', (_json(doc), doc['id']))


def _lesson_call(doc, stage, call, *args, **kwargs):
    receipt = doc['lessons']
    started = time.monotonic()
    try:
        return call(*args, **kwargs)
    except Exception as exc:  # isolates optional lesson work from the existing decision path
        LOG.warning('omo_lessons_failed stage=%s %s', stage, type(exc).__name__)
        receipt.update(state='failed', stage=stage)
        return None
    finally:
        receipt['ms'] = round(receipt.get('ms', 0.) + (time.monotonic() - started) * 1000, 3)


def _lesson_setup(conn):
    conn.executescript(omo_lessons.SCHEMA)
    return omo_lessons.backfill(conn)


def _parse_failure(raw, exc):
    # Capture the raw boundary shape only. Text, addresses, numeric values and
    # token characters are masked before either the journal or logs see them.
    text = raw if isinstance(raw, str) else ''
    fragment = text if len(text) <= 480 else text[:240] + '\n…\n' + text[-240:]
    shape = re.sub(r'[^{}\[\]:,"`\s]+', 'x', fragment)
    codes = {'empty_model_text', 'model_text_too_large', 'model_json_not_object', 'missing_verdicts_array',
             'stalk_verdict_unbound', 'non_finite_json'}
    reason = 'json_syntax' if isinstance(exc, json.JSONDecodeError) else (
        str(exc) if str(exc) in codes else 'model_shape_invalid')
    return dict(reason=reason, chars=len(text), offset=exc.pos if isinstance(exc, json.JSONDecodeError) else None,
                sample=shape)


def _reason_with_retry(conn, doc, reason, system, package, candidates, stalk, *, lessons_mode='off'):
    attempts = doc['model_attempts'] = []
    requested = package.get('decision_shadow')
    if requested:
        system += DECISION_SHADOW
    review_ids = {row['order_id'] for row in package.get(omo_close_reviews.INPUT_FIELD) or []}
    if review_ids:
        system += CLOSE_REVIEWS
    held = package.get(omo_hold_reviews.INPUT_FIELD) or []
    if held:
        system += HELD_REVIEWS
    if lessons_mode == 'live':
        system += LESSONS_ADDENDUM
    for instruction in (system, system + RETRY_FORMAT):
        reply = reason(instruction, package)
        attempt = dict(cost_usd=_number(reply.get('cost_usd'), 0, 10_000))
        attempts.append(attempt)
        costs = [row['cost_usd'] for row in attempts if row['cost_usd'] is not None]
        doc['cost_usd'] = sum(costs) if costs else None
        if 'model_usage' in reply:
            attempt['model_usage'] = doc['model_usage'] = reply['model_usage']
        if 'model_timing' in reply:
            attempt['model_timing'] = doc['model_timing'] = reply['model_timing']
        if reply.get('reason'):
            attempt['reason'] = reply['reason']
            return reply['reason'], None, None
        raw = reply.get('text')
        try:
            usage = attempt.get('model_usage')
            dropped = usage.get('prompt_dropped_fields') if isinstance(usage, dict) else None
            dropped = dropped if isinstance(dropped, list) else []
            shown = requested and 'decision_shadow' not in dropped
            parsed = _parse(raw, candidates, stalk=stalk, thinking_at=doc.get('thinking_at'),
                            shadow_symbol=requested['symbol'] if shown else None,
                            review_ids=review_ids if omo_close_reviews.INPUT_FIELD not in dropped else (),
                            held=held, show_held=bool(held) and omo_hold_reviews.INPUT_FIELD not in dropped,
                            lessons=lessons_mode != 'off')
            if requested:
                doc['decision_shadow'].update(parsed.pop('decision_shadow', None) or
                                              dict(state='unavailable', reason='shadow_prompt_budget'))
            review_answers = parsed.pop('close_review_answers', None)
            held_answers = parsed.pop('held_review_answers', None)
            doc.update(parsed)
            return None, review_answers, held_answers
        except (ValueError, TypeError, OverflowError) as exc:
            failure = attempt['parse_failure'] = _parse_failure(raw, exc)
            LOG.warning('omo_parse_failed cycle=%s attempt=%s diagnostic=%s', doc['id'], len(attempts), _json(failure))
            _save(conn, doc)
    return 'invalid_model_output', None, None


def shadow_triggers(triggers):
    kinds = dict.fromkeys(t.get('kind') for t in triggers)
    return [kind for kind in kinds if kind in ('heartbeat', 'j7', 'story', 'dex', 'scanner')] if 'stalk' not in kinds else []


def shadow_candidate(row):
    return dict(symbol=row.get('model_symbol'), **{key: row.get(key) for key in ('network', 'mint', 'pool', 'source')})


def _prepare_shadow(doc, package, candidates, check, clock, kinds):
    selection = package.get('shadow_selection') or dict(state='unavailable', reason='shadow_selection_unavailable')
    receipt = doc['decision_shadow'] = dict(selection, trigger_kinds=kinds)
    target = selection.get('candidate')
    if not target:
        return
    row = next((row for row in candidates if shadow_candidate(row) == target), None)
    now = clock()
    try:
        why = check(row, now) if row is not None and check else 'shadow_recheck_unavailable'
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError):
        why = 'shadow_recheck_unavailable'
    receipt['checked_at'] = now
    if why is not None:
        receipt.update(state='unavailable', reason=why)
        return
    receipt['state'] = 'pending'
    package['decision_shadow'] = target


def _pair_shadow(doc):
    shadow = doc.get('decision_shadow')
    if not shadow or not (target := shadow.get('candidate')):
        return
    if shadow['state'] == 'pending':
        shadow.update(state='unavailable', reason=doc.get('reason') or 'shadow_reply_unavailable')
    shadow['board_verdict'] = next((v['status'] for v in doc['verdicts'] if v['model_symbol'] == target['symbol']), None)
    shadow.setdefault('board_order', None)


def abort_interrupted(conn, now):
    """Close abandoned running rows once the service owns the journal lock."""
    with conn:
        return conn.execute("""UPDATE cycles SET payload=json_set(payload, '$.state', 'aborted',
                             '$.reason', 'service_restarted', '$.completed_at', ?)
                             WHERE json_extract(payload, '$.state')='running'""", (now,)).rowcount


def _known_count(block, key):
    """Count of known items, None when the source was unknown, refused or absent."""
    if not isinstance(block, dict) or block.get('state') != 'known':
        return None
    return len(block.get(key) or [])


FLOW_WINDOW_S = 3600


def trader_flow(j7_db, candidates, now):
    """Stored followed-trader buys/sells and observed amount coverage; None when unreadable."""
    if not j7_db:
        return None
    keys = {(row['network'], mint) for row in candidates if (mint := _flow_key(row['mint'])) is not None}
    flow = {key: dict(buys=0, buy_usd=0.0, buy_usd_n=0, sells=0, sell_usd=0.0, sell_usd_n=0) for key in keys}
    try:
        with closing(sqlite3.connect(f'file:{j7_db}?mode=ro', uri=True, timeout=5)) as conn:
            for chain, token, side, usd in conn.execute(
                    """SELECT chain,token,side,usd FROM j7_signals
                       WHERE recv_at>? AND recv_at<=? AND side IN ('buy','sell')""", (now - FLOW_WINDOW_S, now)):
                block = flow.get((chain, _flow_key(token)))
                if block is not None:
                    block[side + 's'] += 1
                    if type(usd) in (int, float) and math.isfinite(usd) and usd >= 0:
                        block[side + '_usd'] += usd
                        block[side + '_usd_n'] += 1
    except (OSError, sqlite3.Error):
        return None
    return flow


def _flow_key(mint):
    # Listener storage lowercases 0x-prefixed keys. The original case of Move types is unrecoverable.
    if isinstance(mint, str) and '::' not in mint:
        return mint.lower() if mint[:2].lower() == '0x' else mint


def evidence_receipts(candidates, dossiers, now=None, flow=None, charts=None):
    """Per-candidate evidence collected for the model, including decision-time thesis facts."""
    with_dossier = {(d['network'], d['mint']) for d in dossiers}
    receipts = []
    for index, row in enumerate(candidates):
        market_fields = row.get('market') or {}
        theses = market_fields.get('fomo_theses')
        theses = theses if isinstance(theses, dict) else {}
        facts = omo_theses.facts(theses, now)
        fomo_read = None
        if (read_state := theses.get('read_state')) in ('fresh', 'cached', 'rate_limited', 'unavailable'):
            as_of, fetched = FR.numeric(now), facts['fetched_at']
            age = round(as_of - fetched, 1) if as_of is not None and fetched is not None and 0 <= fetched <= as_of else None
            fomo_read = dict(state=read_state, age_s=age, reason=facts['reason'])
        traders = row.get('traders')
        mint = _flow_key(row['mint'])
        block = None if flow is None else flow.get((row['network'], mint))
        flow_60m = dict(basis='stored_j7_signals', state='known', reason=None, **block) if block is not None else dict(
            basis='stored_j7_signals', state='unknown',
            reason='j7_token_identity_case_unavailable' if flow is not None and mint is None else 'j7_unavailable',
            buys=None, buy_usd=None,
            buy_usd_n=None, sells=None, sell_usd=None, sell_usd_n=None)
        if block is not None:
            for side in ('buy', 'sell'):
                usd_key = side + '_usd'
                if not math.isfinite(block[usd_key]):
                    flow_60m.update({usd_key: None, 'reason': 'j7_usd_total_unavailable'})
                elif block[side + 's'] and not block[usd_key + '_n']:
                    flow_60m[usd_key] = None
        tape = market_fields.get(omo_pool_trades.FIELD) if row.get('required_verdict') else None
        if isinstance(tape, dict):
            as_of, fetched = FR.numeric(now), FR.numeric(tape.get('fetched_at'))
            if as_of is not None and fetched is not None and 0 <= fetched <= as_of:
                tape['age_at_thinking_s'] = round(as_of - fetched, 1)
        receipts.append(dict(
            symbol=row.get('symbol'), network=row['network'], mint=row['mint'],
            fomo_theses=dict(state=facts['state'], count=facts.get('sample_size'), reason=facts['reason']),
            thesis_facts=facts, flow_60m=flow_60m,
            **({omo_pool_trades.FIELD: tape} if tape is not None else {}),
            **({'fomo_read': fomo_read} if fomo_read is not None else {}),
            traders=len(traders) if isinstance(traders, list) else None,
            story_matches=_known_count(row.get('story_matches'), 'items'),
            research=bool(row.get('research')), web=bool(row.get('web')),
            dossier=omo_dossiers._identity(row) in with_dossier,
            chart=(charts or {}).get(index) or dict(state='unavailable', reason='chart_not_attempted')))
    return receipts


def cycle(conn, *, gather, reason, place, clock=time.time, triggers=(), system=SYSTEM, stalk=False, charts=True, j7_db=None,
          ledger_db=None, shadow_check=None, close_review_seat=None, hold_review_seat=None, held_context=None,
          pool_trade_get=None, lessons_mode='off'):
    now = clock()
    conn.executescript(SCHEMA + omo_misses.SCHEMA + omo_dossiers.SCHEMA)
    triggers, expired = omo_events.reviewable(conn, triggers, now)
    if expired and not triggers:
        return None
    omo_dossiers.sync(conn, now)
    history = [json.loads(row[0]) for row in conn.execute('SELECT payload FROM cycles ORDER BY id DESC LIMIT 30')]
    memory = [dict(topic=topic, note=note) for topic, note in conn.execute(
        'SELECT topic,note FROM memory ORDER BY cycle_id DESC, rowid DESC LIMIT 20')]
    on_break = max((p.get('break_until') or 0 for p in history), default=0) > now
    with conn:
        doc = dict(id=conn.execute('INSERT INTO cycles(at,payload) VALUES(?,?)', (now, '{}')).lastrowid,
                   at=now, completed_at=None, state='running', model=MODEL, screen_count=0,
                   verdicts=[], orders=[], cost_usd=None, triggers=list(triggers),
                   candidates_preview=[], thinking_at=None, screen_counts_by_chain={})
        if (shadow_kinds := [] if stalk else shadow_triggers(triggers)):
            doc['decision_shadow'] = dict(state='unavailable', reason='shadow_selection_unavailable', trigger_kinds=shadow_kinds)
        conn.execute('UPDATE cycles SET payload=? WHERE id=?', (_json(doc), doc['id']))
        if triggers and not stalk:
            omo_events.consume(conn, triggers, now)
    lessons_ready = False
    if lessons_mode in ('shadow', 'live') and not stalk:
        doc['lessons'] = dict(mode=lessons_mode, state='known')
        lessons_ready = _lesson_call(doc, 'setup', _lesson_setup, conn) is not None
    review_facts = []
    held_facts = []
    try:
        package = gather(now)
        package.pop('decision_shadow', None)
        package.pop(omo_close_reviews.INPUT_FIELD, None)
        package.pop(omo_hold_reviews.INPUT_FIELD, None)
        candidates = package['candidates']
        doc['screen_count'] = len(candidates)
        source_counts = doc['candidate_source_counts'] = dict(
            j7_armed=0, j7_watch=0, j7_tracked=0, screen=0, trigger=0, scanner=0)
        for row in candidates:
            chain = row['network']
            doc['screen_counts_by_chain'][chain] = doc['screen_counts_by_chain'].get(chain, 0) + 1
            source = row.get('source')
            if row.get('required_verdict'):
                source_counts['trigger'] += 1
            elif source == 'j7' and row.get('tier') in ('armed', 'watch', 'tracked'):
                source_counts['j7_' + row['tier']] += 1
            elif source == 'omo_screen':
                source_counts['screen'] += 1
            elif source == 'scanner':
                source_counts['scanner'] += 1
        package.update(at=now, book_id=BOOK, on_break=on_break, remember=memory, triggers=list(triggers))
        package['self_summary'] = omo_summary.latest(conn)
        doc['candidates_preview'] = [{key: _text(candidate.get(key), cap) for key, cap in PREVIEW_FIELDS}
                                     for candidate in candidates[:PREVIEW_LIMIT]]
        doc['candidate_observations'] = [
            dict(symbol=row['symbol'], network=row['network'], mint=row['mint'], pool=row.get('pool'),
                 held_entry_context=omo_hold_reviews.market_context(row.get('market') or {}),
                 **omo_dossiers.observation(row.get('market') or {}))
            for row in candidates
        ]
        if pool_trade_get is not None:
            omo_pool_trades.collect(candidates, pool_trade_get, clock)
        if hold_review_seat is not None:
            held_seat, held_facts, doc['held_reviews'] = omo_hold_reviews.prepare(
                conn, hold_review_seat, clock(), candidates=candidates)
            if held_facts:
                if held_context is not None:
                    try:
                        held_context(held_facts, candidates, full_look=not stalk)
                    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError):
                        doc['held_reviews']['context_reason'] = 'held_context_unavailable'
                package[omo_hold_reviews.INPUT_FIELD] = held_facts
        doc['thinking_at'] = clock()
        package['coin_dossiers'] = omo_dossiers.read(conn, candidates, doc['thinking_at'], ledger_db=ledger_db)
        package['charts'], chart_receipts = (omo_chart.charts_for(candidates, doc['thinking_at'], stalk=stalk) if charts
                                             else ([], {i: dict(state='unavailable', reason='no_model_call') for i in range(len(candidates))}))
        flow = trader_flow(j7_db, [*candidates, *held_facts], doc['thinking_at'])
        doc['evidence_receipts'] = evidence_receipts(candidates, package['coin_dossiers'], doc['thinking_at'], flow, chart_receipts)
        for row in held_facts:
            block = (flow or {}).get((row['network'], _flow_key(row['mint'])))
            row['followed_trader_flow_60m'] = (dict(state='known', **block) if block is not None else
                                              dict(state='unknown', reason='j7_flow_unavailable'))
        for row, receipt in zip(candidates, doc['evidence_receipts']):
            row.setdefault('market', {})['thesis_facts'] = receipt['thesis_facts']
            if 'fomo_read' in receipt:
                row['market']['fomo_read'] = receipt['fomo_read']
            row['flow_60m'] = receipt['flow_60m']
        if close_review_seat is not None and not stalk:
            review_seat, review_facts, doc['close_reviews'] = omo_close_reviews.prepare(
                close_review_seat, clock(), edge_history=lambda order, at: omo_hold_reviews.edge_history(conn, order, at))
            if review_facts:
                package[omo_close_reviews.INPUT_FIELD] = review_facts
        if any(trigger.get('kind') == 'j7' for trigger in triggers):
            triggers, expired_now = omo_events.reviewable(conn, triggers, clock())
            expired += expired_now
        if expired:
            doc['expired_j7_triggers'] = expired
            doc['triggers'] = list(triggers)
            package['triggers'] = list(triggers)
            if not triggers:
                doc.update(state='completed', reason=omo_events.EXPIRED, completed_at=clock())
                _save(conn, doc)
                return doc
            expired_keys = set(expired)
            candidates = package['candidates'] = [row for row in candidates if not (
                row.get('source') == 'j7' and row.get('required_verdict') and row.get('signal_id') in expired_keys)]
        if (shadow_kinds := [] if stalk else shadow_triggers(triggers)):
            _prepare_shadow(doc, package, candidates, shadow_check, clock, shadow_kinds)
        _save(conn, doc)
        failure, review_answers, held_answers = _reason_with_retry(
            conn, doc, reason, system, package, candidates, stalk, lessons_mode=lessons_mode if lessons_ready else 'off')
        if stalk and any(trigger.get('host_trigger') for trigger in triggers):
            prior = (package.get('follow_up') or {}).get('prior_verdict') or {}
            for verdict in doc['verdicts']:
                verdict['thesis_inherited'] = True
                if (isinstance(prior, dict) and isinstance(prior.get('my_thesis'), dict)
                        and prior.get('network') == verdict['network']
                        and CH.same_address(prior.get('mint'), verdict['mint'])
                        and CH.same_address(prior.get('pool'), verdict['pool'])):
                    verdict['my_thesis'] = prior['my_thesis']
        if review_facts:
            if review_answers is not None:
                doc['close_reviews'].update(omo_close_reviews.record(review_seat, review_facts, review_answers))
            else:
                doc['close_reviews']['reason'] = 'model_unavailable' if failure else 'prompt_budget'
        if failure:
            doc.update(state='unknown', reason=failure)
        if doc['state'] == 'unknown':
            doc['verdicts'] = _ungraded([row for row in candidates if not omo_hold_reviews.is_held(row, held_facts)], set(), doc['reason'])
        if held_facts:
            unavailable = 'model_unavailable' if failure else 'prompt_budget' if held_answers is None else None
            held_verdicts, receipt = omo_hold_reviews.record(
                conn, held_seat, held_facts, held_answers, candidates,
                validate=validate_prediction, clock=clock, cycle_id=doc['id'], unavailable=unavailable)
            doc['held_reviews'].update(receipt)
            doc['verdicts'].extend(held_verdicts)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        doc.update(state='unknown', reason='cycle_input_' + type(exc).__name__)
    if doc['state'] == 'running':
        pause = doc['break']
        if pause['taking']:
            doc['break_until'] = now + pause['minutes'] * 60
        _save(conn, doc)
        with conn:
            conn.executemany('''INSERT INTO memory VALUES(?,?,?)
                                ON CONFLICT(topic) DO UPDATE SET note=excluded.note,cycle_id=excluded.cycle_id''',
                             [(item['topic'], item['note'], doc['id']) for item in doc['remember']] if not stalk else [])
        by_label = {entry['model_symbol']: entry for entry in candidates}
        for verdict in doc['verdicts']:
            if verdict['status'] != 'buying':
                continue
            candidate = by_label[verdict['model_symbol']]
            if on_break or pause['taking']:
                order = dict(state='refused', reason='not_on_break')
            elif not verdict['reason']:
                order = dict(state='refused', reason='buy_thesis_missing')
            else:
                try:
                    order = place(candidate, verdict, doc['id'])
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                    order = dict(state='unknown', reason='paper_order_' + type(exc).__name__)
            fields = {key: order[key] for key in
                      ('state', 'reason', 'ticket_id', 'request_id', 'sealed', 'rules', 'gate_results') if key in order}
            doc['orders'].append(dict(network=candidate['network'], mint=candidate['mint'], **fields))
            if (shadow := doc.get('decision_shadow')) and shadow.get('candidate') == shadow_candidate(candidate):
                shadow['board_order'] = {key: fields[key] for key in ('state', 'reason') if key in fields}
            _save(conn, doc)
        doc['state'] = 'completed'
    _pair_shadow(doc)
    doc['completed_at'] = clock()
    if lessons_ready and doc['state'] == 'completed':
        recorded = _lesson_call(doc, 'record', omo_lessons.record, conn, doc, doc['completed_at'])
        if recorded is not None:
            doc['lessons']['recorded'] = len(recorded)
    _save(conn, doc)
    return doc


def full_look_first(triggers, stalk_row, now, poll):
    """A due heartbeat beats any stalk; otherwise an overdue stalk (by >= poll) beats event triggers."""
    if not triggers:
        return False
    if triggers[0].get('kind') == 'heartbeat':
        return True  # ponytail: stalks are re-checked every loop, so one full look per interval cannot starve them
    return not stalk_row or now - stalk_row['next_check_at'] < poll


def host_trigger_buy(stalk, observed):
    """The verdict a fired host trigger stands in for: no model call, cost 0. The buy still goes through place (every gate)."""
    trigger = stalk['trigger']
    prior = stalk.get('prior_verdict') or {}
    if (not isinstance(prior, dict) or not CH.valid_chain(stalk.get('network'))
            or prior.get('network') != stalk['network'] or not CH.same_address(prior.get('mint'), stalk.get('mint'))
            or not CH.same_address(prior.get('pool'), stalk.get('pool'))):
        prior = {}
    verdict = dict(call='buying', reason=f"host trigger {trigger['kind']} {trigger['value']:g} fired (observed {observed})",
                   checks=[f"exact-pool read: {trigger['kind']} observed {observed}"],
                   entry=stalk.get('entry'), invalidation=stalk.get('invalidation'),
                   **{key: value for key, value in prior.items() if key in ('my_thesis', 'thesis_checks')})
    return lambda system, package: dict(text=json.dumps(dict(verdict=verdict)), cost_usd=0., model_usage=None)


def run_triggers(conn, runtime, read_pair, poll, clock=time.time):
    """Host-check every armed stalk trigger once (cancel first); a fired trigger runs one stalk cycle that buys
    through runtime.place. Returns the cycle reports."""
    reports = []
    for stalk in omo_stalks.armed(conn, clock()):
        try:
            snap, fetched, _ = read_pair(mint=stalk['mint'], pool=stalk['pool'], chain=stalk['network'])
        except (OSError, ValueError, TypeError):
            snap, fetched = None, None
        now = clock()
        outcome, observed, why = omo_stalks.check(stalk, snap, fetched, now)
        omo_stalks.record(conn, stalk, now, outcome, observed, why, poll)
        if outcome == 'fired':
            trigger = dict(kind='stalk', stalk_id=stalk['id'], network=stalk['network'], mint=stalk['mint'],
                           pool=stalk['pool'], symbol=stalk['symbol'], host_trigger=stalk['trigger'])
            reports.append(cycle(conn, gather=lambda at, s=stalk: runtime.gather_stalk(s, at),
                                 reason=host_trigger_buy(stalk, observed), place=runtime.place, triggers=[trigger],
                                 system='host trigger', stalk=True, charts=False, ledger_db=runtime.paper.get('ledger_db'), clock=clock))
            omo_stalks.sync(conn, clock())   # close the stalk as ordered before the next check
    return reports


def main():
    from . import omo_runtime
    from ..desk import market
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--once', action='store_true', help='poll once and run a cycle only if due')
    parser.add_argument('--stop-children', action='store_true')
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    path = Path(cfg['omo_pipeline_db'])
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        runtime = omo_runtime.Runtime(cfg)
        if args.stop_children:
            runtime.stop()
            return
        interval = cfg.get('interval_s')
        if interval is not None and (type(interval) is not int or interval != 0 and not 60 <= interval <= 3600):
            raise ValueError('invalid_cycle_interval')
        poll = cfg.get('event_poll_s', 30)
        if type(poll) is not int or not 10 <= poll <= 60:
            raise ValueError('invalid_event_poll_interval')
        with closing(sqlite3.connect(path, timeout=5)) as conn:
            conn.executescript(SCHEMA + omo_misses.SCHEMA + omo_stalks.SCHEMA)
            now = time.time()
            abort_interrupted(conn, now)
            runtime.rotation = conn.execute('SELECT COALESCE(MAX(id),0) FROM cycles').fetchone()[0]
            queue = omo_events.Queue(conn, now)
            omo_events.requeue_aborted(conn, now)
            runtime.start()
            tape_get = market.net().get_tape
            while True:
                start = time.monotonic()
                now = time.time()
                omo_misses.sync(conn, now)
                omo_stalks.sync(conn, now)
                runtime.sample_reviews(conn, now)
                runtime.poll_events(queue, time.time())
                if omo_summary.due(conn, time.time()):
                    try:
                        omo_summary.run(conn, time.time(), runtime.reason,
                                        fills=omo_runtime._recent_fills(runtime.paper['ledger_db'], time.time()),
                                        ledger_db=runtime.paper.get('ledger_db'))
                    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                        LOG.warning('omo_summary_failed %s', type(exc).__name__)
                run_triggers(conn, runtime, market.read_pair, poll)
                report = None
                now = time.time()
                triggers = queue.due(now, interval)
                stalk_row = omo_stalks.due(conn, now)
                if full_look_first(triggers, stalk_row, now, poll):
                    report = cycle(conn, gather=lambda at: runtime.gather(at, triggers=triggers, pool_trade_get=tape_get),
                                   reason=runtime.reason, place=runtime.place, triggers=triggers,
                                   j7_db=runtime.paper.get('j7_db'), ledger_db=runtime.paper.get('ledger_db'),
                                   shadow_check=runtime.shadow_refusal, close_review_seat=runtime._seat,
                                   hold_review_seat=runtime._seat, held_context=runtime.held_context)
                elif stalk_row:
                    trigger = dict(kind='stalk', stalk_id=stalk_row['id'], network=stalk_row['network'],
                                   mint=stalk_row['mint'], pool=stalk_row['pool'], symbol=stalk_row['symbol'])
                    report = cycle(conn, gather=lambda at: runtime.gather_stalk(stalk_row, at, pool_trade_get=tape_get),
                                   reason=runtime.reason, place=runtime.place, triggers=[trigger],
                                   system=omo_stalks.SYSTEM, stalk=True, ledger_db=runtime.paper.get('ledger_db'),
                                   hold_review_seat=runtime._seat, held_context=runtime.held_context)
                if report:
                    omo_stalks.sync(conn, time.time())
                    print(_json({key: report[key] for key in ('id', 'state', 'screen_count', 'screen_counts_by_chain', 'model')}), flush=True)
                if args.once:
                    return
                if report and omo_stalks.due(conn, time.time()):
                    time.sleep(1)
                else:
                    time.sleep(max(1, poll - (time.monotonic() - start)))


if __name__ == '__main__':
    main()
