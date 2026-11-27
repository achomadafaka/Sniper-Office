"""Exact open Omo paper positions, their advisory forecasts and existing exits."""
from contextlib import closing
import json
import math
import sqlite3

from ..desk import chains, paper
from ..ledger_voids import active_orders
from .omo_book import BOOK

INPUT_FIELD = 'held_positions'
OUTPUT_FIELD = 'position_reviews'
REVIEW_INTERVAL_S = 900
SCHEMA = '''CREATE TABLE IF NOT EXISTS omo_held_forecasts (
    order_id TEXT NOT NULL, filled_at REAL NOT NULL, network TEXT, mint TEXT, pool TEXT,
    cycle_id INTEGER NOT NULL, proposed_at REAL NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(order_id,filled_at,cycle_id)
); CREATE TABLE IF NOT EXISTS omo_held_edges (
    order_id TEXT NOT NULL, filled_at REAL NOT NULL, cycle_id INTEGER NOT NULL, reviewed_at REAL NOT NULL,
    edge TEXT NOT NULL, comparison TEXT NOT NULL, call TEXT NOT NULL, exit_requested_at REAL,
    PRIMARY KEY(order_id,filled_at,cycle_id)
);'''


def _text(value, limit):
    if isinstance(value, str):
        return value.strip().encode(errors='replace')[:limit].decode(errors='ignore') or None
    return None


def _positive(value):
    try:
        return value if type(value) in (int, float) and value > 0 and math.isfinite(value) else None
    except OverflowError:
        return None


def _number(value):
    if type(value) in (int, float) and value == 0:
        return 0
    return _positive(value)


def _object(raw):
    try:
        data = json.loads(raw or '{}')
    except (ValueError, TypeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _identity(position, other, *, pool=True):
    return (position['network'] == other.get('network') and chains.same_address(position['mint'], other.get('mint'))
            and (not pool or position['pool'] is None and other.get('pool') is None
                 or chains.same_address(position['pool'], other.get('pool'))))


def is_held(candidate, facts):
    return any(_identity(position, candidate, pool=False) for position in facts)


def _open_rows(conn, now):
    conn.row_factory = sqlite3.Row
    return conn.execute(
        f"""SELECT o.order_id,o.network_id AS network,o.mint,o.pool,o.requested_at,o.filled_at,
                   o.entry_price_usd,m.at AS mark_at,m.price_usd AS mark_price_usd
            FROM orders o LEFT JOIN marks m ON m.id=(
                SELECT id FROM marks WHERE order_id=o.order_id AND at<=? ORDER BY at DESC,id DESC LIMIT 1
            ) WHERE o.book_id=? AND o.state='open' AND {active_orders(conn)}
            ORDER BY o.filled_at,o.order_id""", (now, BOOK)).fetchall()


def _plans(path, positions, *, actor=None):
    by_id = {row['order_id']: row for row in positions}
    if not path or not by_id:
        return {}
    actor_filter = 'AND actor_id=?' if actor is not None else ''
    actor_args = (actor,) if actor is not None else ()
    try:
        with closing(paper.ro(path)) as conn:
            rows = conn.execute(
                f"""SELECT request_id,network_id,mint,pool,substr(detail_json,1,8192) FROM desk_paper_requests
                    WHERE kind='order' {actor_filter} AND request_id IN ({','.join('?' for _ in by_id)})""",
                (*actor_args, *by_id)).fetchall()
    except (OSError, sqlite3.Error):
        return {}
    plans = {}
    for order_id, network, mint, pool, raw in rows:
        data = _object(raw)
        if data.get('book_id', BOOK) == BOOK and _identity(by_id[order_id], dict(network=network, mint=mint, pool=pool)):
            plans[order_id] = data
    return plans


def _entry_verdict(journal, position, plan):
    pipeline = plan.get('pipeline')
    stored_id = pipeline.get('cycle_id') if isinstance(pipeline, dict) else None
    rows = []
    if isinstance(stored_id, str) and 0 < len(stored_id) <= 18 and stored_id.isascii() and stored_id.isdecimal():
        rows = journal.execute("SELECT payload FROM cycles WHERE id=?", (int(stored_id),)).fetchall()
    else:
        # Legacy requests may lack a cycle pointer. Queue and cycle timestamps share the host clock.
        # Only read terminal cycles containing the exact request around its recorded enqueue time.
        rows = journal.execute("""SELECT c.payload FROM cycles c WHERE c.at<=?
            AND json_extract(c.payload,'$.completed_at')>=? AND EXISTS (
                SELECT 1 FROM json_each(c.payload,'$.orders') o WHERE json_extract(o.value,'$.request_id')=?
            ) ORDER BY c.id DESC""", (position['requested_at'], position['requested_at'], position['order_id'])).fetchall()
    for (raw,) in rows:
        cycle = _object(raw)
        if cycle.get('state') not in ('running', 'completed') or not any(
                isinstance(row, dict) and row.get('request_id') == position['order_id'] and _identity(position, row, pool=False)
                for row in cycle.get('orders') or ()):
            continue
        verdict = next((row for row in cycle.get('verdicts') or ()
                        if isinstance(row, dict) and row.get('status') == 'buying' and _identity(position, row)), None)
        if verdict is not None:
            entry = next((row for row in cycle.get('candidate_observations') or ()
                          if isinstance(row, dict) and _identity(position, row)), {})
            return dict(verdict, entry_observation=entry, authored_at=cycle.get('thinking_at') or cycle.get('at'))
    return {}


def _current_forecast(journal, position, verdict, now):
    try:
        row = journal.execute('''SELECT network,mint,pool,proposed_at,payload FROM omo_held_forecasts
                                 WHERE order_id=? AND filled_at=? AND proposed_at<=? ORDER BY cycle_id DESC LIMIT 1''',
                              (position['order_id'], position['filled_at'], now)).fetchone()
    except sqlite3.OperationalError as exc:
        if 'no such table' not in str(exc):
            raise
        row = None
    if row is not None and _identity(position, dict(network=row[0], mint=row[1], pool=row[2])):
        forecast = _mapping(_object(row[4]).get('forecast'))
        if forecast.get('state') == 'valid':
            return dict(forecast, authored_at=_positive(row[3]), source='held_review')
    thesis = _mapping(verdict.get('my_thesis'))
    if thesis.get('state') == 'valid':
        inherited = verdict.get('thesis_inherited') is True
        at = _positive(thesis.get('authored_at')) or (None if inherited else _positive(verdict.get('authored_at')))
        if at is None or at <= now:
            return dict(thesis, authored_at=at, source='inherited' if inherited else 'entry')
    return {}


def _entry_market(verdict):
    """Use price and cap from one exact entry observation, never FDV or the current quote."""
    entry = _mapping(_mapping(verdict.get('entry_observation')).get('held_entry_context'))
    at, seen = _positive(verdict.get('authored_at')), _positive(entry.get('at'))
    if at is not None and seen is not None and 0 <= at - seen <= 120:
        if cap := _positive(entry.get('market_cap_usd')):
            return _positive(entry.get('price_usd')), cap
    if verdict.get('thesis_inherited') is not True:
        thesis = _mapping(verdict.get('my_thesis'))
        return _positive(thesis.get('entry_price_usd')), _positive(thesis.get('entry_mcap_usd'))
    return None, None


def chart_forecast(path, position, *, office_db, now):
    """Read advisory levels for this exact fill, without changing its policy or consulting a provider."""
    if not _positive(position.get('filled_at')):
        return dict(state='missing')
    try:
        with closing(paper.ro(path)) as journal:
            plan = _plans(office_db, [position]).get(position['order_id'], {})
            try:
                verdict = _entry_verdict(journal, position, plan)
            except sqlite3.OperationalError as exc:
                if 'no such table' not in str(exc):
                    raise
                verdict = {}
            forecast = _current_forecast(journal, position, verdict, now)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return dict(state='unavailable')
    target, cap, stop = (_positive(forecast.get(key)) for key in ('target_price_usd', 'target_mcap_usd', 'stop_price_usd'))
    horizon = forecast.get('horizon_min')
    if (target is None and cap is None) or stop is None or type(horizon) is not int or not 0 < horizon <= 1440:
        return dict(state='missing')
    basis = 'price' if target is not None else None
    if target is None and cap is not None:
        entry_price, entry_cap = _entry_market(verdict)
        if entry_price is not None and entry_cap is not None:
            target = _positive(cap / entry_cap * entry_price)
            if target is not None:
                basis = 'entry_market_cap_ratio'
    at = forecast['authored_at']
    return dict(state='known', source=forecast['source'], target_price_usd=target, target_mcap_usd=cap,
                target_price_basis=basis, stop_price_usd=stop, horizon_min=horizon,
                authored_at=at, horizon_ends_at=at + horizon * 60 if at is not None else None)


def _distance(mark, level):
    if mark is None or level is None:
        return None
    distance = 100 * abs(level / mark - 1)
    return round(distance, 4) if math.isfinite(distance) else None


def market_context(market):
    """Only flow and prices actually reported by the exact pool."""
    market = _mapping(market)
    flow = _mapping(market.get('flow')) or market
    txns = _mapping(flow.get('txns'))
    volumes = _mapping(flow.get('volume_usd'))
    result = dict(price_usd=_positive(market.get('price_usd')), market_cap_usd=_positive(market.get('market_cap_usd')),
                  at=_positive(market.get('market_fetched_at')))
    for key, window in (('m5', '5m'), ('h1', '1h')):
        side = _mapping(txns.get(key))
        result['volume_' + window + '_usd'] = _number(volumes.get(key))
        for direction in ('buys', 'sells'):
            result[direction + '_' + window] = _number(side.get(direction))
    return result


def attach_market(position, market, now):
    market = _mapping(market)
    current = market_context(market)
    at = current['at']
    if (market.get('state') != 'observed' or at is None or not 0 <= now - at <= 120
            or not chains.same_address(position['pool'], market.get('pool') or market.get('pair'))):
        position['current_market'] = dict(state='unknown', reason=market.get('reason') or 'market_stale', at=at)
        return
    current['state'] = 'observed'
    if market.get('pool_trades_60m') is not None:
        current['pool_trades_60m'] = market['pool_trades_60m']
    earlier = _positive(position['entry_metrics'].get('volume_1h_usd'))
    latest = current['volume_1h_usd']
    current['volume_1h_change_pct'] = (round(100 * (latest / earlier - 1), 4)
                                       if earlier and latest is not None and math.isfinite(100 * (latest / earlier - 1)) else None)
    position['current_market'] = current
    _comparison(position, current['price_usd'], current['market_cap_usd'])


def _comparison(position, mark, mark_mcap=None):
    target_price = position['target_price_usd']
    target_distance = _distance(mark, target_price) if target_price is not None else _distance(mark_mcap, position['target_mcap_usd'])
    stop_distance = _distance(mark, position['stop_price_usd'])
    closer = 'unknown' if target_distance is None or stop_distance is None else (
        'target' if target_distance < stop_distance else 'stop' if stop_distance < target_distance else 'equal')
    position.update(target_distance_pct=target_distance, stop_distance_pct=stop_distance, closer=closer)


def edge_history(journal, order_id, filled_at, *, include_latest=False):
    """Bounded close-review evidence from the exact order and its lifetime."""
    try:
        count, lost, acted, latest = journal.execute('''SELECT COUNT(*),
                MIN(CASE WHEN edge='lost' THEN reviewed_at END), MIN(exit_requested_at), MAX(reviewed_at)
                FROM omo_held_edges WHERE order_id=? AND filled_at=?''', (order_id, filled_at)).fetchone()
    except sqlite3.Error:
        count, lost, acted, latest = 0, None, None, None
    result = dict(review_count=count, first_lost_at=lost, exit_requested_at=acted)
    return dict(result, last_review_at=latest) if include_latest else result


def _original_thesis(verdict, thesis, disproof):
    fields = {key: _text(thesis.get(key), 160) for key in ('claim', 'catalyst', 'proves_wrong', 'target_basis')}
    fields.update({key: _positive(thesis.get(key)) for key in ('target_price_usd', 'target_mcap_usd', 'stop_price_usd')})
    horizon = thesis.get('horizon_min')
    fields['horizon_min'] = horizon if type(horizon) is int and 0 < horizon <= 1440 else None
    if fields['claim'] is None:
        fields['claim'] = _text(verdict.get('reason'), 160)
    if fields['proves_wrong'] is None:
        fields['proves_wrong'] = disproof or _text(verdict.get('invalidation'), 160)
    checks = verdict.get('thesis_checks')
    if isinstance(checks, list):
        fields['thesis_checks'] = [dict((key, _text(row.get(key), 100)) for key in ('source', 'claim', 'status', 'evidence'))
                                  for row in checks[:4] if isinstance(row, dict)]
    return {key: val for key, val in fields.items() if val is not None}


def _fact(journal, row, plan, candidates, now):
    verdict = _entry_verdict(journal, row, plan)
    thesis = verdict.get('my_thesis')
    thesis = thesis if isinstance(thesis, dict) else {}
    forecast = _current_forecast(journal, row, verdict, now)
    has_targets = forecast.get('state') == 'valid'
    stop = _positive(forecast.get('stop_price_usd')) if has_targets else None
    target_price = _positive(forecast.get('target_price_usd')) if has_targets else None
    target_mcap = _positive(forecast.get('target_mcap_usd')) if has_targets else None
    horizon = forecast.get('horizon_min') if has_targets else thesis.get('horizon_min')
    horizon = horizon if type(horizon) is int and 0 < horizon <= 1440 else None
    details = plan.get('plan')
    disproof = _text(details.get('disproof'), 160) if isinstance(details, dict) else None
    original = _original_thesis(verdict, thesis, disproof)
    if 'claim' not in original and isinstance(details, dict):
        original['claim'] = _text(details.get('thesis'), 160)
    authored = forecast.get('authored_at')
    if not forecast and verdict.get('thesis_inherited') is not True:
        authored = _positive(verdict.get('authored_at'))
    entry_observation = verdict.get('entry_observation') or {}
    entry_metrics = entry_observation.get('held_entry_context') or entry_observation.get('flow') or {}
    history = edge_history(journal, row['order_id'], row['filled_at'], include_latest=True)
    last = history['last_review_at']
    mark = _positive(row['mark_price_usd'])
    fact = dict(order_id=row['order_id'], network=row['network'], mint=row['mint'], pool=row['pool'],
                symbol=_text(verdict.get('symbol'), 48) or row['mint'], filled_at=_positive(row['filled_at']),
                entry_price_usd=_positive(row['entry_price_usd']), entry_mcap_usd=_entry_market(verdict)[1],
                mark_price_usd=mark, mark_at=_positive(row['mark_at']), original_thesis=original,
                invalidation=disproof or _text(verdict.get('invalidation'), 160) or _text(thesis.get('proves_wrong'), 160),
                target_price_usd=target_price, target_mcap_usd=target_mcap, stop_price_usd=stop,
                target_basis=_text(forecast.get('target_basis'), 160), horizon_min=horizon,
                forecast_at=authored, horizon_ends_at=authored + horizon * 60 if authored and horizon else None,
                last_review_at=last, review_due=last is None or now - last >= REVIEW_INTERVAL_S,
                has_forecast=has_targets, entry_metrics=entry_metrics)
    _comparison(fact, mark if fact['mark_at'] and 0 <= now - fact['mark_at'] <= 120 else None)
    for candidate in candidates:
        if _identity(row, candidate):
            attach_market(fact, candidate.get('market') or {}, now)
            break
    return fact


def prepare(journal, seat_factory, now, *, candidates=()):
    receipt = dict(state='unknown', held=None, due=None, sent=0, missing=0, due_missing=None, results=[])
    try:
        seat = seat_factory()
        if seat is None or paper.book_id(seat) != BOOK or paper.role_of(seat) != 'omo':
            return None, [], dict(receipt, reason='paper_identity_unavailable')
        ledger = paper.path_of(seat, 'ledger_db')
        if ledger is None:
            return None, [], dict(receipt, reason='ledger_config_unknown')
        with closing(paper.ro(ledger)) as conn:
            rows = _open_rows(conn, now)
    except (OSError, sqlite3.Error):
        return None, [], dict(receipt, reason='ledger_unreadable')
    try:
        journal.executescript(SCHEMA)
        plans = _plans(seat.db_path, rows, actor=seat.actor)
        facts = [_fact(journal, row, plans.get(row['order_id'], {}), candidates, now) for row in rows]
    except sqlite3.Error:
        return None, [], dict(receipt, held=len(rows), reason='position_entry_unreadable')
    due = sum(fact['review_due'] for fact in facts)
    return seat, facts, dict(receipt, state='known', held=len(facts), missing=len(facts), due=due, due_missing=due)


def parse(value, facts, *, diagnostics=None):
    ids = {row['order_id'] for row in facts}
    answers, seen, rejected = {}, {}, []
    rejected_count = 0

    def reject(index, order_id, reason):
        nonlocal rejected_count
        rejected_count += 1
        if len(rejected) < 64:
            rejected.append(dict(row=index, order_id=order_id[:128] if type(order_id) is str else None, reason=reason))

    if not isinstance(value, list):
        missing = value is None and not (diagnostics or {}).get('present')
        reject(None, None, 'missing_position_reviews' if missing else 'bad_position_reviews')
    for index, row in enumerate(value if isinstance(value, list) else ()):
        if type(row) is not dict:
            reject(index, None, 'bad_review_row')
            continue
        order_id = row.get('order_id')
        if type(order_id) is not str or not order_id:
            reject(index, order_id, 'bad_order_id')
            continue
        if order_id not in ids:
            reject(index, order_id, 'unknown_order_id')
            continue
        if order_id in seen:
            if answers.pop(order_id, None) is not None:
                reject(seen[order_id], order_id, 'duplicate_order_id')
            reject(index, order_id, 'duplicate_order_id')
            continue
        seen[order_id] = index
        try:
            # A JSON number such as 1e309 decodes to infinity without invoking parse_constant.
            json.dumps({key: field for key, field in row.items() if key != 'forecast'}, allow_nan=False)
        except ValueError:
            reject(index, order_id, 'non_finite_review')
            continue
        why, comparison, keep = (_text(row.get(key), 160) for key in ('reason', 'comparison', 'keep_reason'))
        call, edge, closer = row.get('call'), row.get('edge'), row.get('closer')
        checks = ((call in ('hold', 'sell'), 'bad_call'),
                  (edge in ('intact', 'weakened', 'lost'), 'bad_edge'),
                  (closer in ('target', 'stop', 'equal', 'unknown'), 'bad_closer'),
                  (why, 'missing_reason'), (comparison, 'missing_comparison'),
                  (edge != 'lost' or call != 'hold' or keep, 'missing_keep_reason'))
        if reason := next((code for valid, code in checks if not valid), None):
            reject(index, order_id, reason)
            continue
        answers[order_id] = dict(call=call, edge=edge, closer=closer, reason=why, comparison=comparison, keep_reason=keep,
                                 **({'forecast': row['forecast']} if 'forecast' in row else {}))
    if diagnostics is not None:
        diagnostics.update(rejected=rejected, rejected_count=rejected_count)
    return answers


def _current(seat, facts):
    with closing(paper.ro(paper.path_of(seat, 'ledger_db'))) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(f"""SELECT network_id AS network,mint,pool,filled_at FROM orders o
            WHERE o.book_id=? AND o.order_id=? AND o.state='open' AND {active_orders(conn)}""",
                           (BOOK, facts['order_id'])).fetchone()
    return row is not None and _identity(facts, dict(row)) and row['filled_at'] == facts['filled_at']


def _forecast(journal, facts, value, validate, now, cycle_id):
    if not isinstance(value, dict):
        return dict(state='invalid', reason='forecast_not_object')
    forecast = validate(value, entry_price=facts['entry_price_usd'], entry_mcap=facts['entry_mcap_usd'])
    if forecast.get('state') != 'valid':
        return dict(state='invalid', reason=forecast.get('reason'))
    previous = None
    if facts['has_forecast']:
        levels = ('target_price_usd', 'target_mcap_usd', 'stop_price_usd')
        if all(facts[key] == forecast[key] for key in levels) or (
                (facts['target_basis'] or '').casefold() == forecast['target_basis'].casefold()):
            return dict(state='unchanged')
        previous = {key: facts[key] for key in (*levels, 'target_basis', 'horizon_min')}
    with journal:
        changed = journal.execute("INSERT OR IGNORE INTO omo_held_forecasts VALUES(?,?,?,?,?,?,?,?)",
                                  (facts['order_id'], facts['filled_at'], facts['network'], facts['mint'], facts['pool'],
                                   cycle_id, now, json.dumps(dict(forecast=forecast, previous=previous), allow_nan=False))).rowcount
    if not changed:
        return dict(state='unchanged')
    return (dict(state='revised', value=forecast, previous=previous) if previous else dict(state='recorded', value=forecast))


def record(journal, seat, facts, answers, candidates, *, validate, clock, cycle_id, unavailable=None):
    verdicts, results = [], []
    due_missing = sum(row['review_due'] for row in facts)
    for row in facts:
        order_id = row['order_id']
        match = next((candidate for candidate in candidates if _identity(row, candidate, pool=False)), {})
        answer = (answers or {}).get(order_id)
        verdict = dict(order_id=order_id, symbol=match.get('symbol') or row['symbol'],
                       model_symbol=match.get('model_symbol') or row['symbol'], network=row['network'],
                       mint=row['mint'], pool=row['pool'])
        if answer is None:
            reason = (unavailable or 'model_omitted_position_review') if row['review_due'] else 'position_review_not_due'
            verdicts.append(dict(verdict, status='ungraded', reason=reason))
            continue
        reviewed_at = clock()
        verdicts.append(dict(verdict, status=answer['call'], reason=answer['reason'], edge=answer['edge'],
                             comparison=answer['comparison'], keep_reason=answer['keep_reason'],
                             closer=row['closer']))
        result = dict(order_id=order_id, call=answer['call'], edge=answer['edge'])
        try:
            denial = ('role_cannot_exit' if paper.role_of(seat) != 'omo' else
                      None if _current(seat, row) else 'position_changed')
        except (OSError, sqlite3.Error, TypeError, ValueError):
            denial = 'ledger_unreadable'
        if 'forecast' in answer:
            try:
                result['forecast'] = (dict(state='unavailable', reason=denial) if denial else
                                      _forecast(journal, row, answer['forecast'], validate, reviewed_at, cycle_id))
            except (OSError, sqlite3.Error, TypeError, ValueError):
                result['forecast'] = dict(state='unavailable', reason='forecast_write_unavailable')
        elif not row['has_forecast']:
            result['forecast'] = dict(state='missing', reason='forecast_missing')
        if answer['call'] == 'sell':
            try:
                expected = {key: row[key] for key in ('network', 'mint', 'pool', 'filled_at')}
                response = (dict(state='refused', reason=denial) if denial else
                            _object(paper.paper_exit(seat, order_id, answer['reason'], expected_position=expected)['content'][0]['text']))
                result['exit'] = {key: response[key] for key in ('state', 'reason', 'request_id') if key in response}
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError):
                result['exit'] = dict(state='unknown', reason='paper_exit_unavailable')
        if denial:
            result['review'] = dict(state='unavailable', reason=denial)
        else:
            acted = (result.get('exit') or {}).get('state') == 'queued'
            try:
                with journal:
                    journal.execute('''INSERT OR IGNORE INTO omo_held_edges VALUES(?,?,?,?,?,?,?,?)''',
                                    (order_id, row['filled_at'], cycle_id, reviewed_at, answer['edge'],
                                     answer['comparison'], answer['call'], clock() if acted else None))
                due_missing -= row['review_due']
            except sqlite3.Error:
                result['review'] = dict(state='unavailable', reason='edge_history_write_unavailable')
        results.append(result)
    return verdicts, dict(sent=0 if unavailable else len(facts), missing=len(facts) - len(results), due_missing=due_missing, results=results,
                          **({'reason': unavailable} if unavailable else {}))
