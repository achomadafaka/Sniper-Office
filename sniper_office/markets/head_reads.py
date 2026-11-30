"""Head's read-only tools over receipts already persisted by the Office."""

from contextlib import closing
from functools import wraps
import json
import math
import re
import sqlite3
import time

from .. import seat_db
from . import common as C, tools as T, video_provenance


DAY = 86400
PAGE = 24
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}')
STOCK_BEFORE_S = 30 * 60
STOCK_AFTER_S = 5 * 60


def _reader(path):
    conn = C.ro(path)
    conn.execute('PRAGMA busy_timeout=500')
    deadline = time.monotonic()+1
    conn.set_progress_handler(lambda: int(time.monotonic()>deadline),2000)
    return conn


def _is_head(tools):
    with closing(_reader(tools.db_path)) as office:
        row = office.execute('SELECT role,epoch_id,sealed,incarnation FROM office_v2_roster WHERE actor_id=?',
                             (tools.actor,)).fetchone()
        return row is not None and tuple(row) == ('head',tools.epoch,0,tools.incarnation)


def _head_read(fn):
    @wraps(fn)
    def read(tools, *args, **kwargs):
        try:
            if not _is_head(tools):
                return T.refused('head_role_required')
            path = tools.cfg.get('markets_ledger_db')
            if not path:
                return T.unknown('head_read_unavailable')
            with closing(_reader(path)) as ledger:
                ledger.execute('BEGIN')
                return fn(tools,ledger,T.now_of(tools),*args,**kwargs)
        except (OSError,sqlite3.Error):
            return T.unknown('head_read_unavailable')
    return read


def _valid_name(value):
    return isinstance(value,str) and NAME.fullmatch(value) is not None


def _number(value):
    return type(value) in (int,float) and abs(value) <= 1e100 and math.isfinite(value)


def _window(left,right,now):
    return _number(left) and _number(right) and _number(now) and 0 <= left < right <= now and right-left <= 31*DAY


def _page(limit,before_id,maximum):
    return (type(limit) is int and 1 <= limit <= maximum and
            (before_id is None or type(before_id) is int and 0 < before_id < 2**63))


def _decode(text):
    try:
        doc = json.loads(text)
        return doc if isinstance(doc,dict) else {}
    except (TypeError,ValueError,RecursionError):
        return {}


def _small(text):
    return ' '.join(text[:400].split())[:200] if isinstance(text,str) else None


def _stock_time(entry, quote_at, fetched_at):
    return dict(quote_at=quote_at, first_fetched_at=fetched_at,
                quote_age_s=entry - quote_at, fetch_age_s=entry - fetched_at,
                available_at_entry=fetched_at <= entry)


def _stock_entry_proof(pos, entry):
    proof = _decode(pos['proof_json'])
    price, quote_at, fetched_at = (proof.get(key) for key in ('last', 'quote_ts', 'fetched_at'))
    if (proof.get('model') != 'stock-last-v1' or proof.get('filled_at') != entry
            or not all(map(_number, (price, quote_at, fetched_at)))
            or price <= 0 or not 0 < quote_at <= fetched_at <= entry):
        return None
    return dict(price=price, source=_small(proof.get('source')), **_stock_time(entry, quote_at, fetched_at))


def _stock_price_match(feed, symbol, price, start, end, entry, minute_rows):
    row = feed.execute('''SELECT id,quote_ts,fetched_at,source FROM mk_stock_quotes
        WHERE symbol=? AND price=? AND fetched_at BETWEEN ? AND ?
        AND quote_ts>=? AND quote_ts<=fetched_at
        ORDER BY quote_ts,fetched_at,id LIMIT 1''', (symbol, price, start, end, start)).fetchone()
    item = dict(symbol=symbol, price=price)
    if row is not None:
        return dict(item, state='known', precision='exact_quote', quote_id=row['id'], source=_small(row['source']),
                    **_stock_time(entry, row['quote_ts'], row['fetched_at']))
    if minute_rows:
        row = feed.execute('''SELECT started_at,fetched_at,open,high,low,close FROM mk_stock_minutes
            WHERE symbol=? AND started_at>=? AND started_at+60<=? AND fetched_at>=started_at+60
            AND fetched_at<=? AND ? IN (open,high,low,close)
            ORDER BY started_at LIMIT 1''', (symbol, start, end, end, price)).fetchone()
        if row is not None:
            at, fetched = row['started_at'], row['fetched_at']
            return dict(item, state='partial', reason='exact_ohlc_minute_only', precision='completed_minute',
                        quote_at=None, quote_time_bounds=[at, at + 60],
                        quote_age_range_s=[entry - at - 60, entry - at],
                        first_fetched_at=fetched, fetch_age_s=entry - fetched, available_at_entry=fetched <= entry,
                        matched_ohlc_fields=[key for key in ('open', 'high', 'low', 'close') if row[key] == price],
                        source='yahoo:chart')
    return dict(item, state='unknown', reason='price_not_observed' if minute_rows else 'minute_store_unavailable',
                quote_at=None, first_fetched_at=None, available_at_entry=None)


@_head_read
def spy_entry_quote_audit(tools, ledger, now, pos_id, spy_prices=None, qqq_prices=None):
    groups = (('SPY', 3, spy_prices), ('QQQ', 2, qqq_prices))
    if (not _valid_name(pos_id) or not (spy_prices or qqq_prices) or any(
            values is not None and (not isinstance(values, list) or len(values) > cap or
                                    any(not _number(price) or price <= 0 for price in values))
            for _, cap, values in groups)):
        return T.refused('stock_audit_arguments_invalid')
    pos = ledger.execute('''SELECT lane,book_id,instrument,entry_at,entry_price,proof_json
                             FROM bk_positions WHERE pos_id=?''', (pos_id,)).fetchone()
    if pos is None or pos['lane'] != 'stocks':
        return T.unknown('stock_position_unknown')
    entry = pos['entry_at']
    if not _number(entry) or not _number(now) or not 0 < entry <= now:
        return T.unknown('stock_position_entry_unavailable')
    start, end = max(0, entry - STOCK_BEFORE_S), min(now, entry + STOCK_AFTER_S)
    path = tools.cfg.get('markets_db')
    if not path:
        return T.unknown('stock_quote_store_unavailable')
    try:
        with closing(_reader(path)) as feed:
            feed.execute('BEGIN')
            minutes = feed.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mk_stock_minutes'").fetchone()
            matches = [_stock_price_match(feed, symbol, price, start, end, entry, minutes)
                       for symbol, _, values in groups for price in dict.fromkeys(values or ())]
    except (OSError, sqlite3.Error):
        return T.unknown('stock_quote_store_unavailable')
    states = {item['state'] for item in matches}
    state = 'known' if states == {'known'} else 'unknown' if states == {'unknown'} else 'partial'
    reply = dict(state=state, pos_id=pos_id, book_id=pos['book_id'], instrument=pos['instrument'], entry_at=entry,
                 fill_price=pos['entry_price'], entry_quote=_stock_entry_proof(pos, entry),
                 window=dict(start=start, end=end), prices=matches)
    if state != 'known':
        reply['reason'] = 'prices_not_observed' if state == 'unknown' else 'stock_quotes_partial'
    return T.out(reply)


@_head_read
def book_orders(tools,ledger,now,book_id,start,end,limit=PAGE,before_id=None):
    if not _valid_name(book_id) or not _window(start,end,now):
        return T.refused('book_order_window_invalid',hint='Use an exact book ID and a past [start,end) UTC epoch range of at most 31 days.')
    if not _page(limit,before_id,PAGE):
        return T.refused('book_order_page_invalid')
    where = "FROM bk_events WHERE book_id=? AND at>=? AND at<? AND kind IN ('open','refused')"
    args = (book_id,start,end)
    counts = dict(ledger.execute('SELECT kind,count(*) '+where+' GROUP BY kind',args).fetchall())
    if not counts and ledger.execute('SELECT 1 FROM bk_books WHERE book_id=?',(book_id,)).fetchone() is None:
        return T.unknown('book_unknown')
    if before_id is not None:
        where += ' AND id<?'
        args += (before_id,)
    page = ledger.execute('SELECT id,pos_id,at,kind,detail_json '+where+' ORDER BY id DESC LIMIT ?',(*args,limit+1)).fetchall()
    rows = []
    for row in page[:limit]:
        doc = _decode(row['detail_json'])
        rows.append(dict(event_id=row['id'],pos_id=row['pos_id'],at=row['at'],
                         state='filled' if row['kind']=='open' else 'refused',
                         **{key:_small(doc.get(key)) for key in ('reason','role','strategy','instrument','side')}))
    filled,refused = counts.get('open',0),counts.get('refused',0)
    totals = dict(attempted=filled+refused,filled=filled,refused=refused,unfilled=refused)
    return T.out(dict(state='known',book_id=book_id,start=start,end=end,counts=totals,rows=rows,
                      coverage='persisted_ledger_receipts',earlier_tool_attempts='unavailable',
                      next_before_id=rows[-1]['event_id'] if len(page)>limit else None))


def _close_tick(path, position, proof):
    at, source = proof.get('quote_at'), proof.get('source')
    tick = dict(state='unavailable', at=at if _number(at) else None, source=_small(source))
    if not path or not _number(at) or not position['entry_at'] <= at <= position['exit_at'] or not tick['source']:
        return tick
    venue, _, symbol = position['instrument'].partition(':')
    try:
        with closing(_reader(path)) as feed:
            rows = feed.execute('SELECT id,mid,mark FROM mk_perp_ticks WHERE venue=? AND coin=? AND fetched_at=? AND source=? LIMIT 2',
                                (venue,symbol,at,source)).fetchall()
    except (OSError,sqlite3.Error):
        return tick
    if len(rows) != 1:
        return tick
    row = rows[0]
    field = 'mid' if row['mid'] else 'mark'
    if _number(row[field]) and row[field] > 0:
        tick.update(state='matched',field=field,value=row[field],row_id=row['id'])
    return tick


def _comparison(position, proof, confirmed):
    reason, side = position['exit_reason'],position['side']
    if side not in ('long','short'):
        return None
    if reason == 'stop_loss':
        threshold, value = position['sl_price'],position['exit_price']
    elif reason == 'take_profit':
        threshold, value = position['tp_price'],position['exit_price']
    elif reason == 'liquidated':
        threshold, value = position['exit_price'],proof.get('mark')
    else:
        return None
    if not confirmed or not (_number(threshold) and _number(value)):
        return None
    le = (side=='long') != (reason=='take_profit')
    return dict(operator='<=' if le else '>=',threshold=threshold,value=value)


@_head_read
def perp_exit_receipt(tools,ledger,now,pos_id):
    if not _valid_name(pos_id):
        return T.refused('position_id_invalid')
    if not pos_id.startswith('pos_'):
        pos_id='pos_'+pos_id
    pos = ledger.execute("SELECT * FROM bk_positions WHERE pos_id=? AND lane='perps' AND status='closed' AND exit_at<=?",
                         (pos_id,now)).fetchone()
    if pos is None:
        return T.unknown('closed_perp_position_unavailable')
    events = ledger.execute("SELECT id,detail_json FROM bk_events WHERE pos_id=? AND book_id=? AND at=? AND kind='close' LIMIT 2",
                            (pos_id,pos['book_id'],pos['exit_at'])).fetchall()
    event = _decode(events[0]['detail_json']) if len(events)==1 else {}
    confirmed = bool(event) and event.get('reason')==pos['exit_reason'] and event.get('price')==pos['exit_price']
    proof = event.get('proof') if confirmed and isinstance(event.get('proof'),dict) else {}
    entry = _decode(pos['proof_json'])
    signal = entry.get('rule_signal') if isinstance(entry.get('rule_signal'),dict) else None
    tick = _close_tick(tools.cfg.get('markets_db'),pos,proof)
    comparison = _comparison(pos,proof,confirmed)
    evaluated = comparison['value'] if comparison else pos['exit_price'] if confirmed and pos['exit_reason']!='liquidated' else None
    slip = evaluated!=tick['value'] if _number(evaluated) and tick['state']=='matched' else None
    version = _small(proof.get('rule_version'))
    return T.out(dict(state='known' if tick['state']=='matched' else 'partial',pos_id=pos_id,book_id=pos['book_id'],
                      instrument=pos['instrument'],side=pos['side'],exit_at=pos['exit_at'],reason=pos['exit_reason'],
                      close_event_id=events[0]['id'] if confirmed else None,exit_price=pos['exit_price'],
                      frozen_stop=pos['sl_price'],frozen_target=pos['tp_price'],entry_model=_small(entry.get('model')),
                      entry_atr=signal.get('atr') if signal else None,entry_signal=signal,tick=tick,comparison=comparison,
                      slippage_applied=slip,rule_id=pos['strategy_id'],rule_version=version,
                      null_fields_mean='unavailable_or_not_applicable'))


def _video_backtest(ledger,rule,identifier,now):
    if not _valid_name(identifier):
        return None,{}
    try:
        row = ledger.execute('SELECT at,report FROM bk_backtests WHERE id=? AND role=? AND at<=? LIMIT 2',
                             (identifier,rule['role'],now)).fetchall()
    except sqlite3.Error:
        return None,{}
    if len(row) != 1 or (doc := _decode(row[0]['report'])).get('rule_id') != rule['rule_id']:
        return None,{}
    return row[0]['at'],doc


@_head_read
def video_lab_status(tools,ledger,now,role,start,end,rule_id=None,limit=12,before_id=None):
    if not _valid_name(role) or not _window(start,end,now) or rule_id is not None and not _valid_name(rule_id):
        return T.refused('video_lab_window_invalid',hint='Use an exact role and a past [start,end) UTC epoch range of at most 31 days.')
    if not _page(limit,before_id,12):
        return T.refused('video_lab_page_invalid')
    where = 'role=? AND at>=? AND at<?'
    args = (role,start,end)
    if rule_id is not None:
        where += ' AND rule_id=?'
        args += (rule_id,)
    if before_id is not None:
        where += ' AND rowid<?'
        args += (before_id,)
    candidates = ledger.execute('SELECT rowid AS cursor,* FROM bk_video_rules WHERE '+where+' ORDER BY rowid DESC LIMIT ?',
                                (*args,limit+1)).fetchall()
    rows = []
    for rule in candidates[:limit]:
        metadata = video_provenance.metadata(rule['backtest_json'])
        linked = metadata.get('backtest_id')
        at, doc = _video_backtest(ledger,rule,linked,now)
        stats = doc.get('out_of_sample')
        stats = stats if isinstance(stats,dict) else {}
        coverage = doc.get('coverage')
        coverage = coverage if isinstance(coverage,dict) else {}
        rows.append(dict(rule_id=rule['rule_id'],created_at=rule['at'],status=rule['status'],reason=_small(metadata.get('reason')),
                         market=_small(rule['instrument']),source_timeframe=video_provenance.rule_timeframe(rule['backtest_json'],rule['rule_text']),
                         backtest_id=linked if _valid_name(linked) else None,backtest_at=at,
                         backtest_state='linked' if doc else 'unavailable',venue=doc.get('venue'),
                         tested_timeframe=doc.get('tested_timeframe') or doc.get('timeframe'),symbols=doc.get('symbols'),
                         holdout_trades=stats.get('n'),mean_net_return=stats.get('mean_return'),
                         coverage=dict(complete=doc.get('coverage_complete'), **{k:coverage.get(k) for k in
                                       ('start','end','bars_by_symbol','missing_symbols')}) if doc else None))
    return T.out(dict(state='known',role=role,start=start,end=end,rows=rows,
                      status_basis='current_status_for_rules_created_in_window',return_units='fraction_per_trade',
                      next_before_id=candidates[limit-1]['cursor'] if len(candidates)>limit else None))


def db_schema(tools,table=None):
    try:
        if not _is_head(tools):
            return T.refused('head_role_required')
        if not getattr(tools,'data_sources',None):
            return T.unknown('db_read_unavailable')
        tables = seat_db.load_spec(tools.data_sources)['tables']
    except (OSError,sqlite3.Error,ValueError,TypeError,AttributeError,RecursionError):
        return T.unknown('db_schema_unavailable')
    names = sorted(tables)
    if table is None:
        return T.out(dict(state='known',tables=names[:128],limited=len(names)>128,count=len(names)))
    if not isinstance(table,str) or not 1<=len(table)<=63 or table not in tables:
        return T.refused('db_schema_table_not_allowed',hint='Call db_schema() for the allowed names.',tables=names[:128])
    spec = tables[table]
    cut_column = spec['time_column'] if spec['time_column'] in spec['columns'] else None
    return T.out(dict(state='known',table=table,columns=spec['columns'],time_column=cut_column,
                      time_kind=spec['time_kind'] if cut_column is not None else None))


TOOLS = (
    ('spy_entry_quote_audit','Head: read recorded SPY and QQQ price observations for one stocks position. '
     'Ages are relative to entry. The search covers 30 minutes before entry through five minutes after, capped at now. '
     'An exact completed OHLC value can give a minute range when there is no exact quote.',
     dict(pos_id=T.S, spy_prices={'type':'array','items':T.N,'maxItems':3},
          qqq_prices={'type':'array','items':T.N,'maxItems':2}),
     ['pos_id'],spy_entry_quote_audit),
    ('book_orders','Head: read persisted paper order attempts for an exact book, over [start,end) UTC epoch seconds. Filled/refused counts and receipt rows; checks before the ledger are unavailable.',
     dict(book_id=T.S,start=T.N,end=T.N,limit={'type':'integer'},before_id={'type':'integer'}),
     ['book_id','start','end'],book_orders),
    ('perp_exit_receipt','Head: read one closed paper perp position, its frozen levels, saved entry signal and exact close tick where preserved. Null fields are unavailable or inapplicable.',
     dict(pos_id=T.S),['pos_id'],perp_exit_receipt),
    ('video_lab_status','Head: page through Video Lab rules created in [start,end) UTC epoch seconds by role and optional exact rule_id. Returns current status, the linked backtest, net holdout performance and coverage.',
     dict(role=T.S,start=T.N,end=T.N,rule_id=T.S,limit={'type':'integer'},before_id={'type':'integer'}),
     ['role','start','end'],video_lab_status),
    ('db_schema','Head: list the exact tables and columns allowed by your db_read projection. Omit table for all names, or pass one exact table name for its columns and timestamp format.',
     dict(table=T.S),[],db_schema),
)
