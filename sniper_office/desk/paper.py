"""Paper-book tools for the desk plug-in. Read-only on the source project's ledger and desk files; every write goes to the seat's own office db (tables desk_*).

Nothing here can sign, fund or reach a live path. Missing config or data is state 'unknown' with a reason, never a default. The full sheet builder lives in the source project, so sheet_read
shows the stored hard-filter evidence (state partial). paper_order/paper_exit record a request (state queued, filled false); desk/filler.py (a host process) fills them in the Office ledger."""
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import uuid

from .. import clock as K
from ..seat_tools import MAX_OUTPUT, result
from ..store import write_transaction
from . import chains as CH, market as M, ticks as TK
from . import cluster_watch as CW, feed as F, fomo_reader as FR, omo as OMO, seals as SL
from .rugrails import RUG_DEFAULTS, rug_numbers, rug_refusal, valid_sell_override
from ..ledger_voids import active_orders

MAX_SHEET = 48000
RESULTS_MAX = 60
FEED_MAX = 50
INVEST_BOOK = 'omo-invest'
INVEST_ROLE = 'omo_investor'
ORDER_ROLES = ('judge', 'judge_gpt', 'copy_desk', 'scout', 'omo', 'scalp', INVEST_ROLE)
TPSL_ROLES = ('copy_desk',)   # these seats must state both a stop and a take-profit on every order
RESULTS_ROLES = ('head',) + ORDER_ROLES
BOOK_ROLES = ('head',) + ORDER_ROLES
SEAT_RAILS = ('sl_pct', 'tp_pct', 'trail_pct')
FEED_FACTS = dict(top10_pct=('holders', 'top10_pct'), creator_pct=('holders', 'creator_pct'), cluster_status=('cluster', 'status'), cluster_reason=('cluster', 'reason'),
                  dump_buyer_share=('dump_group', 'buyer_share'), sell_round_trip_loss_pct=('sell_probe', 'round_trip_loss_pct'))
FILTER_OPS = {'gt': lambda a, b: a > b, 'lt': lambda a, b: a < b, 'gte': lambda a, b: a >= b, 'lte': lambda a, b: a <= b, 'eq': lambda a, b: a == b, 'ne': lambda a, b: a != b}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS desk_feed_filters(seq INTEGER PRIMARY KEY AUTOINCREMENT,epoch_id TEXT NOT NULL,actor_id TEXT NOT NULL,at REAL NOT NULL,rules_json TEXT NOT NULL,reason TEXT NOT NULL,after_case TEXT);
CREATE TABLE IF NOT EXISTS desk_feed_hidden(epoch_id TEXT NOT NULL,actor_id TEXT NOT NULL,ticket_id TEXT NOT NULL,filter_seq INTEGER NOT NULL,rule_json TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(epoch_id,actor_id,ticket_id,filter_seq));
CREATE TABLE IF NOT EXISTS desk_candidates(epoch_id TEXT NOT NULL,network_id TEXT NOT NULL,mint TEXT NOT NULL,pool TEXT,actor_id TEXT NOT NULL,known_at REAL NOT NULL,corrected_known_at REAL,PRIMARY KEY(epoch_id,network_id,mint));
CREATE TABLE IF NOT EXISTS desk_halts(seq INTEGER PRIMARY KEY AUTOINCREMENT,epoch_id TEXT NOT NULL,action TEXT NOT NULL CHECK(action IN ('halt','resume')),actor_id TEXT NOT NULL,reason TEXT NOT NULL,at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS desk_results_reads(epoch_id TEXT NOT NULL,actor_id TEXT NOT NULL,sha256 TEXT NOT NULL,first_at REAL,last_at REAL,items_n INTEGER,reads INTEGER,PRIMARY KEY(epoch_id,actor_id,sha256));
CREATE TABLE IF NOT EXISTS desk_paper_requests(request_id TEXT PRIMARY KEY,kind TEXT NOT NULL CHECK(kind IN ('order','exit')),epoch_id TEXT NOT NULL,actor_id TEXT NOT NULL,incarnation INTEGER NOT NULL,at REAL NOT NULL,
  ticket_id TEXT,network_id TEXT,mint TEXT,pool TEXT,order_id TEXT,reason TEXT NOT NULL,detail_json TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS desk_paper_requests_coin ON desk_paper_requests(epoch_id,network_id,mint) WHERE kind='order';
CREATE UNIQUE INDEX IF NOT EXISTS desk_paper_requests_exit ON desk_paper_requests(epoch_id,order_id) WHERE kind='exit';
'''


def out(doc, error=False):
    return result(json.dumps(doc, default=str), error)


def unknown(reason, **more):
    return out(dict(state='unknown', reason=reason, **more), True)


def refused(reason, **more):
    return out(dict(state='refused', reason=reason, **more), True)


def path_of(tools, key):
    value = tools.cfg.get(key)
    return Path(value) if isinstance(value, str) and value else None


def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1.)


def own(tools):
    """The seat's office db, with the plug-in's own tables. Writes commit on exit."""
    conn = sqlite3.connect(tools.db_path, timeout=5)
    conn.executescript(SCHEMA)
    return conn


def role_of(tools):
    """The seat's role in this epoch now, or None for a missing, sealed, foreign-epoch or stale-incarnation seat."""
    with closing(sqlite3.connect(tools.db_path, timeout=5)) as conn:
        return _role_on(conn, tools)


def _role_on(conn, tools):
    row = conn.execute('SELECT role,epoch_id,sealed,incarnation FROM office_v2_roster WHERE actor_id=?', (tools.actor,)).fetchone()
    return None if row is None or row[1] != tools.epoch or row[2] or row[3] != tools.incarnation else row[0]


def book_id(tools):
    return tools.cfg.get('ledger_epoch') or tools.epoch


def policy_of(tools):
    """The book policy dict, or None when the file is not configured or not readable."""
    path = path_of(tools, 'book_policy')
    try:
        policy = json.loads(path.read_text())['policy'] if path else None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return policy if isinstance(policy, dict) else None


def ledger_paths(tools):
    listed = tools.cfg.get('results_ledgers')
    paths = [Path(p) for p in listed if isinstance(p, str) and p] if isinstance(listed, list) else []
    own_path = path_of(tools, 'ledger_db')
    return paths or ([own_path] if own_path else [])


def entry_halt(conn, epoch):
    row = conn.execute('SELECT action,actor_id,at,reason FROM desk_halts WHERE epoch_id=? ORDER BY seq DESC LIMIT 1', (epoch,)).fetchone()
    if row is None:
        return dict(state='never_set', entries_halted=False, epoch_id=epoch, receipt=None)
    return dict(state='halted' if row[0] == 'halt' else 'resumed', entries_halted=row[0] == 'halt', epoch_id=epoch, receipt=dict(action=row[0], actor_id=row[1], at=row[2], reason=row[3]))


def valid_rules(rules):
    if not isinstance(rules, list) or len(rules) > 20:
        return False
    return all(isinstance(r, dict) and set(r) == {'path', 'op', 'value'} and isinstance(r['path'], str) and 0 < len(r['path']) <= 80 and r['op'] in FILTER_OPS
               and (type(r['value']) in (str, bool) or type(r['value']) in (int, float) and math.isfinite(r['value'])) for r in rules)


def rule_hides(rule, checks):
    """Missing data never hides a ticket: an absent field, or one of another type, leaves it visible."""
    value = checks
    for part in rule['path'].split('.'):
        value = value.get(part) if isinstance(value, dict) else None
    if value is None or not (F.finite(value) and F.finite(rule['value']) or type(value) is type(rule['value']) and type(value) in (str, bool)):
        return False
    return FILTER_OPS[rule['op']](value, rule['value'])


def _stamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


def _stored_tickets(tools, now, limit, *, all_verdicts=False, before=None):
    """(Ticket rows in the window, feed stats, None) or (None, None, typed refusal). Freshness is the collector's, not the passes': the newest ticket of any verdict, or the newest coin it first
    saw (feed_seen), whichever is later. A collector older than feed_stale_s is unknown, not an empty feed; a live collector with no passing ticket is a known empty feed with its counts."""
    path = path_of(tools, 'desk_db')
    if path is None:
        return None, None, unknown('desk_config_unknown')
    stale = tools.cfg.get('feed_stale_s', 900)
    window = tools.cfg.get('feed_window_s', 3600)
    try:
        with closing(ro(path)) as conn:
            base = 'ticket_id,mint,pool,ts,substr(inputs_json,1,65536),network_id'
            if all_verdicts:
                cursor = ' AND id<?' if before is not None else ''
                args = (before, limit) if before is not None else (limit,)
                sql = f"SELECT {base},id,verdict,reason FROM desk_tickets WHERE stage='hard_filter'{cursor} ORDER BY id DESC LIMIT ?"
            else:
                sql = f"SELECT {base} FROM desk_tickets WHERE stage='hard_filter' AND verdict='PASS' ORDER BY id DESC LIMIT ?"
                args = (limit,)
            rows = conn.execute(sql, args).fetchall()
            recent = conn.execute("SELECT verdict,reason,ts FROM desk_tickets WHERE stage='hard_filter' ORDER BY id DESC LIMIT 2000").fetchall()
            try:
                seen = conn.execute('SELECT max(first_seen) FROM feed_seen').fetchone()[0]
            except sqlite3.Error:   # a source-project desk db has no feed_seen
                seen = None
    except (OSError, sqlite3.Error):
        return None, None, unknown('desk_unreadable')
    stamps = [s for s in (_stamp(r[2]) for r in recent) if s is not None]
    beat = max(stamps + ([float(seen)] if type(seen) in (int, float) and math.isfinite(seen) else []), default=None)
    if beat is None:
        return None, None, unknown('desk_has_no_dated_tickets')
    if now - beat > stale:
        return None, None, unknown('desk_stale', newest_age_s=round(now - beat), stale_after_s=stale)
    inside = [(v, why) for v, why, ts in recent if (_stamp(ts) or 0) >= now - window]
    skips = {}
    for v, why in inside:
        if v != 'PASS':
            skips[why] = skips.get(why, 0) + 1
    feed = dict(heartbeat_age_s=round(now - beat), window_s=window, pass_n=sum(v == 'PASS' for v, _ in inside), skip_n=sum(v != 'PASS' for v, _ in inside),
                top_skip_reasons=[dict(reason=k, n=n) for k, n in sorted(skips.items(), key=lambda kv: (-kv[1], kv[0]))[:5]])
    return [r for r in rows if (_stamp(r[3]) or 0) >= now - window], feed, None


def _checks(blob):
    try:
        return json.loads(blob)['evidence']['checks']
    except (ValueError, TypeError, KeyError):
        return {}


def _now(tools):
    if tools.cfg.get('role') == INVEST_ROLE and 'invest_replay_case' in tools.cfg:
        clock = tools.cfg.get('_invest_replay_clock')
        return clock() if callable(clock) else None
    return K.corrected_now(tools.cfg.get('clock_file') or '', host_now=tools.clock())


def _holder_count_fields(checks, now):
    holders = checks.get('holders') if isinstance(checks, dict) else None
    if not isinstance(holders, dict):
        return dict(holder_count=None, holder_count_at=None)
    seen_at = holders.get('holder_count_at')
    if type(seen_at) not in (int, float):
        seen_at = None
    fresh = now is not None and seen_at is not None and 0 <= now - seen_at <= HOLDER_COUNT_MAX_AGE_S
    return dict(holder_count=holders.get('holder_count') if fresh else None, holder_count_at=seen_at)


def ticket_status(verdict, reason):
    if verdict == 'PASS':
        return 'pass'
    if verdict == 'WATCH':
        return 'early_watch'
    return 'unverified' if reason.startswith(('unknown:', 'rug_check_unknown:')) else 'skip'


def feed_list(tools, include_hidden=False, before=None):
    role = role_of(tools)
    if role is None:
        return refused('seat_not_in_epoch')
    all_verdicts = role == 'omo'
    if before is not None and (not all_verdicts or type(before) is not int or not 1 <= before < 2**63):
        return refused('invalid_feed_cursor')
    now = _now(tools)
    if now is None:
        return unknown('clock_unknown')
    rows, feed, bad = _stored_tickets(tools, now, 200, all_verdicts=all_verdicts, before=before)
    if bad:
        return bad
    with closing(own(tools)) as conn, conn:
        row = conn.execute('SELECT seq,rules_json FROM desk_feed_filters WHERE epoch_id=? AND actor_id=? ORDER BY seq DESC LIMIT 1', (tools.epoch, tools.actor)).fetchone()
        rules = json.loads(row[1]) if row else []
        items, hidden = [], 0
        for ticket_id, mint, pool, ts, blob, network_id, *prefilter in rows[:FEED_MAX * 2]:
            checks = _checks(blob)
            checks = checks if isinstance(checks, dict) else {}
            item = dict(ticket_id=ticket_id, network_id=network_id or 'solana', mint=mint, pool=pool, known_at=_stamp(ts), age_s=round(now - (_stamp(ts) or now)),
                        facts={k: checks.get(a, {}).get(b) if isinstance(checks.get(a), dict) else None for k, (a, b) in FEED_FACTS.items()},
                        **_holder_count_fields(checks, now))
            if all_verdicts:
                rid, verdict, reason = prefilter
                mcap = checks.get('mcap')
                item['facts']['mcap_usd'] = mcap.get('mcap_usd') if isinstance(mcap, dict) else None
                item.update(row_id=rid, verdict=verdict, prefilter_reason=reason,
                            status=ticket_status(verdict, reason))
            rule = next((r for r in rules if rule_hides(r, checks)), None)
            if rule is not None:
                hidden += 1
                conn.execute('INSERT OR IGNORE INTO desk_feed_hidden VALUES(?,?,?,?,?,?)', (tools.epoch, tools.actor, ticket_id, row[0], json.dumps(rule), now))
            if rule is None:
                items.append(item)
            elif include_hidden is True or all_verdicts:
                items.append(dict(item, hidden_by=rule))
    doc = dict(state='partial' if rows else 'known', feed='stored_hard_filter_all' if all_verdicts else 'stored_hard_filter_pass',
               items=items[:FEED_MAX], hidden_count=hidden, collector=feed,
               note='Newest scanner observations. Unverified means a data gap; order admission is checked separately.' if all_verdicts else
               'stored hard-filter passes from the desk db, newest first; collector is the feed heartbeat and the counts in the window, so an empty list from a live feed is known, not unknown; the near-pass feed, run-up, closes and followed-wallet facts are not built here')
    if all_verdicts:
        doc['next_before'] = None
    dropped = 0
    while doc['items'] and len(json.dumps(doc, default=str)) > MAX_OUTPUT - (80 if all_verdicts else 0):
        doc['items'].pop()
        dropped += 1
    if all_verdicts and doc['items'] and len(rows) > len(doc['items']):
        doc['next_before'] = doc['items'][-1]['row_id']
    if dropped:
        doc['dropped'] = dropped
    return out(doc)


def feed_filter_set(tools, rules, reason, after_case=None):
    if role_of(tools) is None:
        return refused('seat_not_in_epoch')
    if type(reason) is not str or not reason.strip():
        return refused('reason_required')
    if not valid_rules(rules):
        return refused('rules_invalid', hint='up to 20 of {path,op,value}; op gt lt gte lte eq ne; path is dotted under the ticket checks, e.g. holders.top10_pct')
    with closing(own(tools)) as conn, conn:
        conn.execute('INSERT INTO desk_feed_filters(epoch_id,actor_id,at,rules_json,reason,after_case) VALUES(?,?,?,?,?,?)',
                     (tools.epoch, tools.actor, tools.clock(), json.dumps(rules), reason[:500], None if after_case is None else str(after_case)[:128]))
    return out(dict(state='known', rules=rules))


CORE = (('run_up_pct', 'h1'), ('volume_usd', 'h1'), ('liquidity_usd', None), ('reserves', 'quote'), ('reserves', 'base'), ('pair_created_at_ms', None), ('fdv_usd', None))


def _sheet(tools, evidence, row):
    """The sheet parts built here, decision-time facts (the ticket) kept apart from the live re-read (now_read, with its own fetch time). known only when the core is complete: decision-time
    run-up/volume/reserves/liquidity/age/fdv, the live re-read, and 60 s trade coverage. cluster and dump_group are not collected here and never block it."""
    dec = evidence.get('market') if isinstance(evidence.get('market'), dict) else None
    missing = []
    if dec is None:
        missing.append(dict(part='decision_time_market', reason='ticket_predates_market_snapshot'))
    else:
        for k, sub in CORE:
            v = dec.get(k)
            v = v.get(sub) if sub and isinstance(v, dict) else v
            if v is None and not (k == 'fdv_usd' and dec.get('market_cap_usd') is not None):
                missing.append(dict(part='decision_time_%s%s' % (k, '.' + sub if sub else ''), reason='provider_did_not_send'))
    sheet = dict(decision_time=dec and dict(dec, pair_age_s_at_ticket=None if dec.get('pair_created_at_ms') is None else round((_stamp(row[4]) or 0) - dec['pair_created_at_ms'] / 1000.)),
                 cluster=(evidence.get('checks') or {}).get('cluster') or dict(status='unknown', reason='not_collected_here'),
                 dump_group=(evidence.get('checks') or {}).get('dump_group') or dict(status='unknown', reason='not_collected_here'))
    if tools.cfg.get('sheet_live', True) is False:
        missing += [dict(part='now_read', reason='sheet_live_off'), dict(part='trades_60s', reason='sheet_live_off')]
        return dict(state='partial', reason='sheet_incomplete', missing=missing, sheet=sheet)
    now = _now(tools) or tools.clock()
    chain = row[6] if len(row) > 6 and row[6] else 'solana'
    snap, at, why = M.read_pair(mint=row[0], pool=row[1], chain=chain)
    if snap is None:
        sheet['now_read'] = dict(state='unknown', reason=why, source='dexscreener:pairs', fetched_at=at)
        missing.append(dict(part='now_read', reason=why))
    else:
        d0 = (dec or {}).get('price_usd')
        sheet['now_read'] = dict(state='known', source='dexscreener:pairs', fetched_at=at, age_vs_ticket_s=round(at - (_stamp(row[4]) or at)), snapshot=snap,
                                 price_change_since_ticket_pct=round((snap['price_usd'] / d0 - 1.) * 100., 4) if d0 and snap['price_usd'] else None, note='provider claim, not a fill price')
    trades = M.trades_window(row[1] or (snap or {}).get('pair'), now, chain=chain) if (row[1] or snap) else dict(state='unknown', reason='pool_unknown')
    sheet['trades_60s'] = trades
    if tools.cfg.get('ticks_db'):   # the 1 s recorder's last two minutes, when this seat reads them (extra: never blocks `known`)
        sheet['ticks_120s'] = TK.summary(tools.cfg['ticks_db'], chain, row[0], now - 120., now)
    if trades['state'] != 'known':
        missing.append(dict(part='trades_60s', reason=trades['reason']))
    if missing:
        return dict(state='partial', reason='sheet_incomplete', missing=missing, sheet=sheet)
    return dict(state='known', missing=[], sheet=sheet)


def sheet_read(tools, ticket_id):
    if not isinstance(ticket_id, str) or not ticket_id or len(ticket_id) > 256:
        raise ValueError('bad_arguments')
    if role_of(tools) is None:
        return refused('seat_not_in_epoch')
    path = path_of(tools, 'desk_db')
    if path is None:
        return unknown('desk_config_unknown')
    try:
        with closing(ro(path)) as conn:
            row = conn.execute("SELECT mint,pool,verdict,reason,ts,substr(inputs_json,1,65536),network_id FROM desk_tickets WHERE ticket_id=? AND stage='hard_filter' ORDER BY id DESC LIMIT 1", (ticket_id,)).fetchone()
    except (OSError, sqlite3.Error):
        return unknown('desk_unreadable')
    if row is None:
        return refused('ticket_unknown')
    try:
        evidence = json.loads(row[5]).get('evidence')
    except (ValueError, AttributeError):
        evidence = None
    if not isinstance(evidence, dict):
        return unknown('ticket_evidence_unreadable', ticket_id=ticket_id)
    holder_fields = _holder_count_fields(evidence.get('checks'), _now(tools))
    doc = dict(ticket_id=ticket_id, network_id=row[6] or 'solana', mint=row[0], pool=row[1], hard_filter=dict(verdict=row[2], reason=row[3], at=row[4]), **holder_fields, **_sheet(tools, evidence, row))
    doc['evidence'] = evidence
    text = json.dumps(doc, default=str, separators=(',', ':'))
    if len(text) > MAX_SHEET:
        doc.pop('evidence')   # the sheet parts are the bounded ones; the full stored evidence is what overflows
        text = json.dumps(dict(doc, evidence_omitted='too_large'), default=str, separators=(',', ':'))
        if len(text) > MAX_SHEET:
            text = json.dumps(dict(state='partial', reason='sheet_too_large', sheet_bytes=len(text), **holder_fields))
    return result(text, False)


def book_policy_read(tools):
    """Any seat in the epoch: the coin desk book policy this seat's orders are filled under, read-only. The frozen per-order exit values come from the
    fill engine's own resolution (filler.pol_of with no seat rails), so they are what a fill would record; 'defaulted' names the values the file does not state."""
    from .filler import pol_of
    if role_of(tools) is None:
        return refused('seat_not_in_epoch')
    path = path_of(tools, 'book_policy')
    if path is None:
        return unknown('book_policy_unconfigured')
    try:
        raw = path.read_bytes()
        doc = json.loads(raw)
        policy = doc['policy']
    except (OSError, ValueError, KeyError, TypeError):
        return unknown('book_policy_unreadable')
    if not isinstance(policy, dict):
        return unknown('book_policy_unreadable')
    book = book_id(tools)
    frozen = pol_of(policy, {}, book_id=book)
    return out(dict(state='known', label=doc.get('label'), evaluation=doc.get('evaluation'), note=doc.get('note'),
                    version=hashlib.sha256(raw).hexdigest()[:16], book_id=book,
                    exits=dict(max_hold_s=frozen['max_hold_s'], catastrophe_pct=frozen['catastrophe_pct'], sl_pct=frozen['sl_pct'], tp_pct=frozen['tp_pct'], trail_pct=frozen['trail_pct'],
                               entry_timeout_s=frozen['entry_timeout_s'], mark_max_age_s=frozen['mark_max_age_s'],
                               unpriced_writeoff_s=frozen['unpriced_writeoff_s']),
                    seat_rail_bounds=policy.get('rail_bounds'), sizing=dict(clip_usd=frozen['clip_usd'], max_concurrent=frozen['max_concurrent'], daily_loss_usd=frozen['daily_loss_usd']),
                    costs=dict(fill_model_version=frozen['fill_model_version'], slippage_bps=frozen['slippage_bps'], fee_bps=frozen['fee_bps'], max_impact_bps=frozen['max_impact_bps']),
                    rug_rails=dict(RUG_DEFAULTS, **policy['rug_rails']) if isinstance(policy.get('rug_rails'), dict) else None, defaulted=frozen['defaulted'],
                    note_exits='frozen into each order at fill (orders.policy_json); sl_pct/tp_pct/trail_pct you pass on paper_order replace the defaults inside seat_rail_bounds'))


def results_view(tools):
    role = role_of(tools)
    if role is None:
        return refused('seat_not_in_epoch')
    if role not in RESULTS_ROLES:
        return refused('role_cannot_view_results')
    paths = ledger_paths(tools)
    if not paths:
        return unknown('ledger_config_unknown')
    rows, current, by_ledger = [], path_of(tools, 'ledger_db'), {}
    try:
        for path in paths:
            label = 'current' if current and Path(path).resolve() == Path(current).resolve() else 'archive:' + Path(path).stem   # epoch ids are reused across resets: the file says which era a row is from
            with closing(ro(path)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute('BEGIN')
                active = active_orders(conn, '')
                got = [dict(r, ledger=label) for r in conn.execute("SELECT order_id,epoch_id,mint,state,reason,exit_reason,requested_at,filled_at,closed_at,spend_usd,exit_usd,costs_usd,exit_fill_kind FROM orders "
                                                                   f"WHERE state IN ('closed','censored') AND {active} ORDER BY requested_at DESC LIMIT ?", (RESULTS_MAX + 1,))]
                by_ledger[label] = by_ledger.get(label, 0) + conn.execute(
                    f"SELECT COUNT(*) FROM orders WHERE state IN ('closed','censored') AND {active}").fetchone()[0]
                rows += got
    except (OSError, sqlite3.Error):
        return unknown('ledger_unreadable')   # never an empty list: that reads as no results
    rows.sort(key=lambda r: r['requested_at'], reverse=True)
    items = [dict(r, net_usd=r['exit_usd'] - r['spend_usd'] - (r['costs_usd'] or 0.) if r['state'] == 'closed' and r['exit_usd'] is not None and r['spend_usd'] is not None else None) for r in rows[:RESULTS_MAX]]
    at = tools.clock()
    digest = hashlib.sha256(json.dumps(items, sort_keys=True, default=str).encode()).hexdigest()
    with closing(own(tools)) as conn, conn:   # what was shown, counted per distinct result set, before the seat sees it
        conn.execute('INSERT INTO desk_results_reads VALUES(?,?,?,?,?,?,1) ON CONFLICT(epoch_id,actor_id,sha256) DO UPDATE SET last_at=excluded.last_at,reads=reads+1', (tools.epoch, tools.actor, digest, at, at, len(items)))
    return out(dict(state='known', results_asof=at, truncated=len(rows) > RESULTS_MAX, items=items, results_sha256=digest, current_closed_n=by_ledger.get('current'), by_ledger=by_ledger,
                    note='modelled paper fills; no landing proof; small samples do not show skill; exit_fill_kind estimated_terminal is priced on an estimate, upper-biased, not outcome evidence'))


def book_view(tools):
    role = role_of(tools)
    if role is None:
        return refused('seat_not_in_epoch')
    if role not in BOOK_ROLES:
        return refused('role_cannot_view_book')
    ledger = path_of(tools, 'ledger_db')
    if ledger is None:
        return unknown('ledger_config_unknown')
    now = _now(tools)
    if now is None:
        return unknown('clock_unknown')
    policy = policy_of(tools) or {}
    cap, daily_loss, book = policy.get('max_concurrent'), policy.get('daily_loss_usd'), book_id(tools)
    try:
        with closing(ro(ledger)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            active = active_orders(conn)
            rows = conn.execute("SELECT order_id,mint,pool,state,filled_at,spend_usd,costs_usd FROM orders WHERE book_id=? AND state IN ('pending','open') ORDER BY requested_at,order_id LIMIT 100", (book,)).fetchall()
            positions = []
            valued = 'value_usd' in {c[1] for c in conn.execute('PRAGMA table_info(marks)')}   # the Office ledger prices marks in USD; the source project's ledger does not
            for r in rows:
                mark = conn.execute('SELECT at,lamports%s FROM marks WHERE order_id=? AND at<=? ORDER BY at DESC LIMIT 1' % (',value_usd,price_usd' if valued else ''), (r['order_id'], now)).fetchone()
                positions.append(dict(r, mark_at=mark['at'] if mark else None, mark_age_s=now - mark['at'] if mark else None, mark_lamports=mark['lamports'] if mark else None,
                                      mark_price_usd=mark['price_usd'] if mark and valued else None, mark_value_usd=mark['value_usd'] if mark and valued else None))
            initial = conn.execute('SELECT COALESCE(SUM(usd),0) FROM capital_flows WHERE book_id=? AND kind=\'initial\'', (book,)).fetchone()[0] if 'kind' in {c[1] for c in conn.execute('PRAGMA table_info(capital_flows)')} else None
            realized_all = conn.execute("SELECT COALESCE(SUM(c.usd),0) FROM cashflows c JOIN orders o USING(order_id) "
                                        f"WHERE o.book_id=? AND o.state='closed' AND {active}", (book,)).fetchone()[0]
            cash = conn.execute('SELECT COALESCE(SUM(usd),0) FROM capital_flows WHERE book_id=? AND at<=?', (book, now)).fetchone()[0] \
                + conn.execute('SELECT COALESCE(SUM(c.usd),0) FROM cashflows c JOIN orders o USING(order_id) '
                               f'WHERE o.book_id=? AND c.at<=? AND {active}', (book, now)).fetchone()[0]
            realized = conn.execute("SELECT COALESCE(SUM(c.usd),0) FROM cashflows c JOIN orders o USING(order_id) "
                                    f"WHERE o.book_id=? AND o.state='closed' AND o.closed_at>=? AND {active}",
                                    (book, now - now % 86400)).fetchone()[0]
    except (OSError, sqlite3.Error):
        return unknown('ledger_unreadable')
    # An open position is valued at its newest mark's modelled net exit value (after exit slippage and fee). No fresh priced mark => that position is unpriced and equity is unknown.
    max_age = (policy.get('mark_max_age_s') if isinstance(policy.get('mark_max_age_s'), (int, float)) else 120.)
    unpriced = [p for p in positions if p['mark_value_usd'] is None or p['mark_age_s'] is None or p['mark_age_s'] > max_age]
    if not positions:
        equity = dict(state='known', usd=cash, cash_usd=cash, unpriced_count=0)
    elif unpriced:
        equity = dict(state='unknown', reason='position_unpriced', usd=None, cash_usd=cash, unpriced_count=len(unpriced))
    else:
        equity = dict(state='known', usd=cash + sum(p['mark_value_usd'] for p in positions), cash_usd=cash, unpriced_count=0, valuation='modelled_net_exit_value')
    with closing(own(tools)) as conn:
        halt = entry_halt(conn, tools.epoch)
    for p in positions:   # unrealized = modelled net exit value at the newest FRESH mark minus what the entry cost (spend + entry fee); None when unpriced
        p['unrealized_usd'] = None if p in unpriced or p['spend_usd'] is None else p['mark_value_usd'] - p['spend_usd'] - (p['costs_usd'] or 0.)
    unreal = [p['unrealized_usd'] for p in positions]
    pnl = dict(realized_usd=realized_all, unrealized_usd=sum(unreal) if None not in unreal else None, unpriced_count=unreal.count(None), initial_usd=initial)
    pnl['total_usd'] = None if pnl['unrealized_usd'] is None else realized_all + pnl['unrealized_usd']
    doc = dict(book_id=book, as_of=now, pnl=pnl, positions=positions, positions_over_cap=cap is not None and len(positions) > cap, equity=equity, daily_realized_usd=realized,
               daily_loss_usd=daily_loss, daily_loss_halted=realized <= -daily_loss if isinstance(daily_loss, (int, float)) else None, entry_halt=halt)
    if daily_loss is None:
        doc['policy_state'] = 'unknown'
    doc['equity_snapshot_id'] = hashlib.sha256(json.dumps(dict(doc, entry_halt=None), sort_keys=True, default=str).encode()).hexdigest()
    text = json.dumps(doc, default=str)
    return result(text if len(text) <= MAX_OUTPUT else json.dumps(dict(state='unknown', reason='view_too_large')), 'equity' not in doc)


def candidate_register(tools, network_id, mint, pool=None):
    if role_of(tools) is None:
        return refused('seat_not_in_epoch')
    if any(type(v) is not str or not v.strip() or len(v) > 256 for v in (network_id, mint)) or (pool is not None and (type(pool) is not str or not pool or len(pool) > 256)):
        return refused('candidate_invalid')
    host = tools.clock()
    with closing(own(tools)) as conn, conn:
        conn.execute('INSERT OR IGNORE INTO desk_candidates VALUES(?,?,?,?,?,?,?)', (tools.epoch, network_id, mint, pool, tools.actor, host, _now(tools)))
        row = conn.execute('SELECT known_at,actor_id,corrected_known_at FROM desk_candidates WHERE epoch_id=? AND network_id=? AND mint=?', (tools.epoch, network_id, mint)).fetchone()
    return out(dict(state='registered', known_at=row[0], first_actor=row[1], corrected_known_at=row[2], clock_state='known' if row[2] is not None else 'unknown'))


def book_halt(tools, action, reason):
    role = role_of(tools)
    if role != 'head' or action not in ('halt', 'resume') or type(reason) is not str or not reason.strip():
        return refused('halt_not_allowed')
    with closing(own(tools)) as conn, conn:
        conn.execute('INSERT INTO desk_halts(epoch_id,action,actor_id,reason,at) VALUES(?,?,?,?,?)', (tools.epoch, action, tools.actor, reason[:500], tools.clock()))
    return out(dict(state=action))


REVIEWS = 'CREATE TABLE IF NOT EXISTS order_reviews(order_id TEXT PRIMARY KEY,role TEXT NOT NULL,cause TEXT NOT NULL,change TEXT NOT NULL,at REAL NOT NULL)'


def unreviewed_losses(conn, book):
    """Closed orders of the book with a net loss (exit_usd - spend_usd - costs_usd < 0) and no order_reviews row. A ledger with no order_reviews table yet has no reviews."""
    has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_reviews'").fetchone()
    sql = ("SELECT o.order_id,o.mint,o.spend_usd,o.exit_usd,o.costs_usd,o.exit_reason,o.closed_at FROM orders o WHERE o.book_id=? AND o.state='closed' AND o.spend_usd IS NOT NULL AND o.exit_usd IS NOT NULL "
           f"AND {active_orders(conn)} AND o.exit_usd-o.spend_usd-IFNULL(o.costs_usd,0)<0"
           + (' AND NOT EXISTS(SELECT 1 FROM order_reviews r WHERE r.order_id=o.order_id)' if has else '') + ' ORDER BY o.closed_at LIMIT 10')
    return [dict(zip(('order_id', 'mint', 'spend_usd', 'exit_usd', 'costs_usd', 'exit_reason', 'closed_at'), r), net_usd=r[3] - r[2] - (r[4] or 0.0)) for r in conn.execute(sql, (book,))]


def order_review(tools, order_id, cause, change, *, expected_closed_at=None):
    """The review that lifts review_pending: what went wrong and what the seat will do differently, on one closed order of its own book. Written to the ledger's order_reviews table (created here when missing)."""
    role = role_of(tools)
    if role not in ORDER_ROLES or (expected_closed_at is not None and role != 'omo'):
        return refused('role_cannot_review')
    if type(order_id) is not str or not order_id or len(order_id) > 128 or any(type(v) is not str or not v.strip() or len(v) > 600 for v in (cause, change)):
        return refused('cause_and_change_required', rule='order_id, cause (what went wrong) and change (what you will do differently): non-empty, at most 600 characters')
    ledger = path_of(tools, 'ledger_db')
    if ledger is None:
        return unknown('ledger_config_unknown')
    try:
        with closing(sqlite3.connect(ledger, timeout=5)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if role_of(tools) != role:
                return refused('role_cannot_review')
            conn.execute(REVIEWS)
            row = conn.execute(f'SELECT o.state,o.closed_at,{active_orders(conn)} FROM orders o WHERE o.order_id=? AND o.book_id=?',
                               (order_id, book_id(tools))).fetchone()
            if row is None:
                return refused('order_not_in_this_book')
            if row[0] != 'closed':
                return refused('order_not_closed')
            if not row[2]:
                return refused('order_voided')
            if expected_closed_at is not None and row[1] != expected_closed_at:
                return refused('order_close_changed')
            known = conn.execute('INSERT INTO order_reviews VALUES(?,?,?,?,?) ON CONFLICT(order_id) DO NOTHING',
                                 (order_id, role, cause.strip(), change.strip(), tools.clock())).rowcount == 0
    except (OSError, sqlite3.Error):
        return unknown('ledger_unreadable')
    return out(dict(state='known' if known else 'recorded', order_id=order_id, note='already reviewed; the first review stands' if known else None))


def _rail_refusal(policy, rails):
    for name, value in rails.items():
        bound = (policy.get('rail_bounds') or {}).get(name) if name in SEAT_RAILS else None
        if not isinstance(bound, list) or len(bound) != 2 or type(value) not in (int, float) or not bound[0] <= value <= bound[1]:
            return 'rail_out_of_bounds:' + str(name)[:32]
    return None


class SealUnavailable(Exception):
    pass


class RetryLedgerUnavailable(Exception):
    pass


class ExitSeatChanged(Exception):
    pass


class InvestAuthorizationRefusal(RuntimeError):
    pass


class InvestAuthorizationUnavailable(RuntimeError):
    pass


def omo_active(policy, now):
    """The omo protocol is a property of the BOOK (book_policy omo: {since, seal}), never of a request: from `since` on, every order of the book is sealed before it is queued."""
    o = (policy or {}).get('omo')
    return isinstance(o, dict) and o.get('seal') is True and type(o.get('since')) in (int, float) and now >= o['since']


def _request(tools, kind, request_id, at, fields, detail):
    return dict(request_id=request_id, kind=kind, epoch_id=tools.epoch, actor_id=tools.actor, at=at, ticket_id=fields.get('ticket_id'), network_id=fields.get('network_id'),
                mint=fields.get('mint'), pool=fields.get('pool'), order_id=fields.get('order_id'), reason=fields['reason'], detail_json=detail)


def _censored_omo_request(tools, previous, fields, ticket_at, now, collation):
    old_id, old_ticket, actor, book = previous
    if actor != tools.actor or book not in ('omo-1', INVEST_BOOK) or old_ticket == fields['ticket_id'] or now is None:
        return False
    ledger = path_of(tools, 'ledger_db')
    if ledger is None:
        raise RetryLedgerUnavailable
    try:
        with closing(ro(ledger)) as conn:
            ended = conn.execute(f"""SELECT at FROM request_outcomes WHERE request_id=? AND kind='order'
                                     AND outcome='censored' AND NOT EXISTS(
                                         SELECT 1 FROM orders WHERE order_id=? OR (book_id=? AND mint=?{collation})
                                     )""", (old_id, old_id, book, fields['mint'])).fetchone()
    except (OSError, sqlite3.Error) as exc:
        raise RetryLedgerUnavailable from exc
    return bool(ended and F.finite(ended[0]) and 0 <= ended[0] < ticket_at <= now)


def _coin_slot_schema(conn):
    """One active order request per coin per SEAT, not per epoch: every seat shares the epoch, so an epoch-wide slot let
    one book's order on a coin lock every other book out of it for good. A superseded request frees its slot."""
    if not any(row[1] == 'superseded_by' for row in conn.execute('PRAGMA table_info(desk_paper_requests)')):
        conn.execute('ALTER TABLE desk_paper_requests ADD COLUMN superseded_by TEXT')
    index = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='desk_paper_requests_coin'").fetchone()
    if not index or 'actor_id' not in (index[0] or ''):
        conn.execute('DROP INDEX IF EXISTS desk_paper_requests_coin')
        conn.execute("""CREATE UNIQUE INDEX desk_paper_requests_coin ON desk_paper_requests(epoch_id,actor_id,network_id,mint)
                        WHERE kind='order' AND superseded_by IS NULL""")


def _other_seat_holds(conn, tools, fields):
    collation = ' COLLATE NOCASE' if isinstance(fields.get('mint'), str) and CH.EVM_ADDRESS.fullmatch(fields['mint']) else ''
    return conn.execute(f"""SELECT 1 FROM desk_paper_requests WHERE kind='order' AND epoch_id=? AND actor_id<>?
                            AND network_id IS ? AND mint=?{collation} LIMIT 1""",
                        (tools.epoch, tools.actor, fields.get('network_id'), fields.get('mint'))).fetchone() is not None


def _release_spent(conn, tools, fields, request_id):
    """Re-entry after a closed position: supersede this seat's earlier request for the coin once the filler has
    recorded its outcome. A request still waiting for the filler keeps its slot, so a new one stays a duplicate."""
    collation = ' COLLATE NOCASE' if isinstance(fields.get('mint'), str) and CH.EVM_ADDRESS.fullmatch(fields['mint']) else ''
    rows = [r[0] for r in conn.execute(f"""SELECT request_id FROM desk_paper_requests WHERE kind='order' AND epoch_id=?
                                            AND actor_id=? AND network_id IS ? AND mint=?{collation} AND superseded_by IS NULL""",
                                        (tools.epoch, tools.actor, fields.get('network_id'), fields.get('mint')))]
    ledger = path_of(tools, 'ledger_db')
    if not rows or ledger is None:
        return
    try:
        with closing(ro(ledger)) as lc:
            # Re-checked inside this transaction: a request filled since the caller's ledger read must not lose its slot.
            if lc.execute(f"SELECT 1 FROM orders WHERE book_id=? AND mint=?{collation} AND state<>'closed' LIMIT 1",
                          (book_id(tools), fields.get('mint'))).fetchone():
                return
            spent = {r[0] for r in lc.execute('SELECT request_id FROM request_outcomes WHERE request_id IN (%s)' % ','.join('?' * len(rows)), rows)}
    except (OSError, sqlite3.Error) as exc:
        raise RetryLedgerUnavailable from exc
    for old in rows:
        if old in spent:
            conn.execute('UPDATE desk_paper_requests SET superseded_by=? WHERE request_id=?', (request_id, old))


def _retry_request(conn, tools, fields, ticket_at, request_id, now):
    """Release the original coin slot only as part of the fresh request's transaction."""
    migrated = any(row[1] == 'superseded_by' for row in conn.execute('PRAGMA table_info(desk_paper_requests)'))
    collation = ' COLLATE NOCASE' if isinstance(fields.get('mint'), str) and CH.EVM_ADDRESS.fullmatch(fields['mint']) else ''
    active = ' AND superseded_by IS NULL' if migrated else ''
    rows = conn.execute(f"""SELECT request_id,ticket_id,actor_id,
                                   json_extract(CASE WHEN json_valid(detail_json) THEN detail_json END, '$.book_id')
                            FROM desk_paper_requests
                            WHERE kind='order' AND epoch_id=? AND actor_id=? AND network_id IS ?
                            AND mint=?{collation}{active} LIMIT 2""",
                        (tools.epoch, tools.actor, fields.get('network_id'), fields.get('mint'))).fetchall()
    if not rows:
        return None
    if (ticket_at is None or len(rows) != 1 or _role_on(conn, tools) not in ('omo', INVEST_ROLE)
            or not _censored_omo_request(tools, rows[0], fields, ticket_at, now, collation)):
        raise sqlite3.IntegrityError('active_coin_request_duplicate')
    if not migrated:
        conn.execute('ALTER TABLE desk_paper_requests ADD COLUMN superseded_by TEXT')
        conn.execute('DROP INDEX desk_paper_requests_coin')
        conn.execute("""CREATE UNIQUE INDEX desk_paper_requests_coin
                        ON desk_paper_requests(epoch_id,network_id,mint)
                        WHERE kind='order' AND superseded_by IS NULL""")
    old_id = rows[0][0]
    conn.execute('UPDATE desk_paper_requests SET superseded_by=? WHERE request_id=?', (request_id, old_id))
    return old_id


def _invest_auth_schema(conn):
    safe_json = 'CASE WHEN json_valid(detail_json) THEN detail_json END'
    auth = f"json_extract({safe_json}, '$.invest_auth_id')"
    book = f"json_extract({safe_json}, '$.book_id')"
    conn.execute(f'''CREATE UNIQUE INDEX IF NOT EXISTS desk_paper_requests_invest_auth
        ON desk_paper_requests({auth}) WHERE {auth} IS NOT NULL''')
    old = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='desk_paper_requests_exit'").fetchone()
    if old and 'invest_auth_id' not in old[0]:
        conn.execute('DROP INDEX desk_paper_requests_exit')
    # A proven-refused Investor sell may be retried with a new thesis and decision.
    conn.execute(f'''CREATE UNIQUE INDEX IF NOT EXISTS desk_paper_requests_exit
        ON desk_paper_requests(epoch_id,order_id) WHERE kind='exit'
        AND ({auth} IS NULL OR {book} IS NOT 'omo-invest')''')


@contextmanager
def _decision_lock(tools, *, active):
    if not active:
        yield None
        return
    path = path_of(tools, 'omo_pipeline_db')
    try:
        if path is None or path.samefile(tools.db_path):
            raise InvestAuthorizationUnavailable('invest_authorization_unavailable')
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=2.)) as journal:
            # Office commits inside this lock. Reconcile acquires the same lock before reading Office.
            with write_transaction(journal):
                yield journal
    except sqlite3.IntegrityError:
        raise  # the Office queue's uniqueness violations retain their duplicate semantics
    except (OSError, sqlite3.DatabaseError) as exc:
        raise InvestAuthorizationUnavailable('invest_authorization_unavailable') from exc


def _check_invest_request(conn, journal, tools, kind, detail, fields, decision_id):
    from ..services import invest_auth as IA

    if _role_on(conn, tools) != INVEST_ROLE:
        raise InvestAuthorizationRefusal('invest_role_changed')
    position = detail.get('expected_position') if kind == 'exit' else None
    if ((kind == 'exit' and (not isinstance(position, dict) or any(fields.get(key) is not None for key in ('network_id', 'mint', 'pool'))))
            or (kind == 'order' and 'expected_position' in detail)):
        raise InvestAuthorizationRefusal('invest_authorization_mismatch')
    scope = position if isinstance(position, dict) else dict(network=fields.get('network_id'),
                                                             mint=fields.get('mint'), pool=fields.get('pool'))
    now = _now(tools)
    if now is None:
        raise InvestAuthorizationUnavailable('clock_unavailable')
    refusal = IA.check(journal, decision_id, kind=kind, actor_id=tools.actor, epoch_id=tools.epoch,
                       incarnation=tools.incarnation, book_id=INVEST_BOOK, network=scope.get('network'),
                       mint=scope.get('mint'), pool=scope.get('pool'), ticket_id=fields.get('ticket_id'),
                       order_id=fields.get('order_id'), position=position, now=now)
    if refusal:
        raise InvestAuthorizationRefusal(refusal)
    entry = IA.get(journal, decision_id)
    if entry is None:
        raise InvestAuthorizationRefusal('invest_authorization_unknown')
    detail.update(invest_auth_id=decision_id, book_id=INVEST_BOOK)
    _invest_auth_schema(conn)
    return entry['decision']


def _queued(tools, kind, seal=None, retry_ticket_at=None, reentry=False, *, invest_auth=None, **fields):
    """Publish one request. An uncommitted sealed order remains invisible until its seal is stored."""
    request_id, at = uuid.uuid4().hex, tools.clock()
    detail = json.loads(json.dumps(fields.get('detail') or {}, default=str))   # the exact JSON form the row will hold, so the seal covers what is stored
    book = book_id(tools)
    investor = book == INVEST_BOOK
    if (investor and not (isinstance(invest_auth, str) and invest_auth)) or (invest_auth is not None and not investor):
        raise InvestAuthorizationRefusal('invest_authorization_required')
    detail.pop('invest_auth_id', None)
    if kind == 'order':
        detail['book_id'] = book   # the host's book for this seat, inside the seal: a proof view filters on it, not on the epoch
        if isinstance(getattr(tools, 'host_detail', None), dict):   # set only by host_order (the omo pipeline), never by a seat's tool call
            detail['pipeline'] = tools.host_detail
    with _decision_lock(tools, active=investor) as journal, closing(own(tools)) as conn, conn:
        bound_exit = kind == 'exit' and 'expected_position' in detail
        decision = None
        if seal is not None or bound_exit or investor:
            conn.execute('BEGIN IMMEDIATE')
        if investor:
            decision = _check_invest_request(conn, journal, tools, kind, detail, fields, invest_auth)
        elif bound_exit and _role_on(conn, tools) != 'omo':
            raise ExitSeatChanged
        if kind == 'order' and (reentry or _other_seat_holds(conn, tools, fields)):   # lazy: the schema changes only when a slot must be freed
            _coin_slot_schema(conn)
            if reentry:
                _release_spent(conn, tools, fields, request_id)
        if seal is not None:
            corrected = K.corrected_now(tools.cfg.get('clock_file') or '', host_now=at) if retry_ticket_at is not None else None
            if old_id := _retry_request(conn, tools, fields, retry_ticket_at, request_id, corrected):
                detail['retry_of'] = old_id
        if decision is not None:
            from .investor import queue_thesis_refusal

            now = _now(tools)
            if now is None:
                raise InvestAuthorizationUnavailable('clock_unavailable')
            if not decision['created_at'] <= now < decision['expires_at']:
                raise InvestAuthorizationRefusal('invest_authorization_expired')
            if refusal := queue_thesis_refusal(journal, decision, now, tools):
                raise InvestAuthorizationRefusal(refusal)
        conn.execute("""INSERT INTO desk_paper_requests
                        (request_id,kind,epoch_id,actor_id,incarnation,at,ticket_id,network_id,mint,pool,order_id,reason,detail_json)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (request_id, kind, tools.epoch, tools.actor, tools.incarnation, at, fields.get('ticket_id'), fields.get('network_id'), fields.get('mint'), fields.get('pool'),
                      fields.get('order_id'), fields['reason'], json.dumps(detail)))
        if seal is not None:
            try:
                seal_path = SL.config_path(tools.cfg, path_of(tools, 'desk_db') or '.')
                same_store = seal_path.resolve() == Path(tools.db_path).resolve()
                detail['seal'] = SL.persist(seal_path, _request(tools, kind, request_id, at, fields, detail), *seal,
                                            connection=conn if same_store else None)
            except (OSError, sqlite3.Error, ValueError) as exc:
                raise SealUnavailable(str(exc)[:80])
            conn.execute('UPDATE desk_paper_requests SET detail_json=? WHERE request_id=?',
                         (json.dumps(detail), request_id))
    return request_id


def _seal_refusal(tools, why, more, gate_results, inputs, **fields):
    """An omo book's pre-queue refusal, sealed as verdict refused with the rules and numbers it saw; nothing is queued. A store failure does not change the answer: it is already a no."""
    try:
        SL.persist(SL.config_path(tools.cfg, path_of(tools, 'desk_db') or '.'), _request(tools, 'order', uuid.uuid4().hex, tools.clock(), fields, dict(json.loads(json.dumps(fields.get('detail') or {}, default=str)), book_id=book_id(tools))),
                   gate_results, inputs, verdict='refused', outcome_reason=why)
        return refused(why, **more, sealed=True)
    except (OSError, sqlite3.Error, ValueError):
        return refused(why, **more, sealed=False, seal_store='unavailable')


def omo_inputs(market, now):
    """The omo entry gate's inputs from one market snapshot (the ticket's, or the live re-read): provider claims at fetched_at. A missing snapshot leaves every input unknown;
    a snapshot without an info block lists no public links (known empty)."""
    m = market if isinstance(market, dict) else None
    if m is None:
        return {}
    g = lambda d, k: d.get(k) if isinstance(d, dict) else None
    h1 = g(m.get('txns'), 'h1')
    created = m.get('pair_created_at_ms')
    links = m.get('listed_links') or []
    unknown_presence = m.get('presence_state') == 'unknown'   # a provider failure is unknown, not a known empty list
    return dict(liquidity_usd=m.get('liquidity_usd'), vol1h_usd=g(m.get('volume_usd'), 'h1'), buys1h=g(h1, 'buys'), sells1h=g(h1, 'sells'), chg1h_pct=g(m.get('run_up_pct'), 'h1'),
                age_h=(now - created / 1000.) / 3600. if type(created) in (int, float) else None,
                socials=None if unknown_presence else [x['url'] for x in links if isinstance(x, dict) and x.get('kind') == 'social' and x.get('url')],
                has_site=None if unknown_presence else any(isinstance(x, dict) and x.get('kind') == 'website' for x in links))


def _omo_book_rules(tools, mint, policy):
    """omo's cash_available and already_held against the live paper ledger: cash is the book's capital plus every cashflow of its orders (the filler's own sum),
    the ticket is the book's clip. An unreadable ledger reads as no cash (fails)."""
    from .filler import book_cash
    clip = (policy or {}).get('clip_usd') if type((policy or {}).get('clip_usd')) in (int, float) else 25.
    cash, held = None, None
    ledger = path_of(tools, 'ledger_db')
    if ledger is not None:
        try:
            with closing(ro(ledger)) as conn:
                book = book_id(tools)
                cash = book_cash(conn, book)
                collation = ' COLLATE NOCASE' if isinstance(mint, str) and CH.EVM_ADDRESS.fullmatch(mint) else ''
                held = conn.execute(f"SELECT 1 FROM orders WHERE book_id=? AND mint=?{collation} AND state IN ('pending','open') LIMIT 1", (book, mint)).fetchone() is not None
        except (OSError, sqlite3.Error):
            pass
    return [{'id': 'cash_available', 'pass': cash is not None and cash >= clip, 'detail': 'unknown' if cash is None else 'cash %.2f, ticket %.2f' % (cash, clip)},
            {'id': 'already_held', 'pass': held is False, 'detail': 'unknown' if held is None else ('size already on' if held else 'no size on')}]


HOLDER_COUNT_MAX_AGE_S = 90.
OMO_ZERO = dict(liquidity_usd=0., vol1h_usd=0., buys1h=0., sells1h=0., chg1h_pct=0., age_h=0., socials=[], has_site=False)   # the original pipeline's `?? 0` defaults


def _rug_gate(tools, rails, inputs_json, chain, mint, pool, advisory=(), *, allow_sell_probe_unknown=False):
    """Hard rug rails on an entry (book policy rug_rails). Returns (refusal or None, numbers seen, pool to record).
    A J7 copy ticket carries no checks: its holder and market evidence is collected now (cluster_watch.j7_order_evidence) and its pool is the one resolved there.
    Other tickets: the ticket's numbers, a holder count fetched now when the holders rail is on and the ticket has none, and the market part re-read live when older than sheet_max_age_s.
    Every entry also takes the cluster watcher's stored blacklist hits and bundle share (local reads); a stored hit is never overridden by the ticket."""
    try:
        evidence = json.loads(inputs_json or '{}').get('evidence')
    except (ValueError, AttributeError):
        evidence = None
    if not isinstance(evidence, dict):
        return ('rug_check_unknown:ticket_evidence', {}), None, pool
    r = dict(RUG_DEFAULTS, **rails)
    now = _now(tools) or tools.clock()
    store = CW.config_path(tools.cfg, path_of(tools, 'desk_db') or '.')
    snap = None
    if pool:   # a stored hit on a known pool refuses before any network read, so a provider outage cannot hide it
        early = CW.entry_checks(store, chain or 'solana', mint, pool, now)['blacklist']['hits']
        if early:
            kinds = [str(h.get('kind'))[:32] for h in early]
            return ('blacklisted:' + kinds[0], dict(kinds=kinds)), None, pool
    if 'signal' in evidence and not (evidence.get('checks') or {}).get('holders'):   # a J7 copy ticket
        fresh, why = CW.j7_order_evidence(mint, pool, store, now)
        if fresh is None:
            return ('rug_check_unknown:j7_evidence', dict(why=why)), None, pool
        evidence, pool = dict(evidence, **fresh), fresh['pool']
    else:
        market = evidence.get('market') if isinstance(evidence.get('market'), dict) else {}
        at = market.get('fetched_at')
        if type(at) not in (int, float) or now - at > r['sheet_max_age_s']:
            snap, _, why = M.read_pair(mint=mint, pool=pool, chain=chain or 'solana')
            if snap is None:
                return ('rug_check_unknown:market_data', dict(why=why)), None, pool
            snap = dict(snap, **F.public_presence(snap, mint, chain or 'solana', net=M.net()))   # the same presence reading the fresh sheet shows (DexScreener links, else one bounded token-info read)
        holders = dict((evidence.get('checks') or {}).get('holders') or {})
        seen_at = holders.get('holder_count_at')
        if not (type(seen_at) in (int, float) and 0 <= now - seen_at <= HOLDER_COUNT_MAX_AGE_S):
            holders['holder_count'] = None   # a count is usable only while fresh (observed within 90 s)
        net = chain or 'solana'
        if r.get('holders_min') is not None and holders['holder_count'] is None:
            if net != 'solana':   # the network watcher's local cache (EVM chains, bsc included), held to the same 90 s; a chain it does not count stays unknown
                count, why = CW.evm_count_for_order(net, mint, pool, store, now)
            else:
                program = ((evidence.get('checks') or {}).get('token_safety') or {}).get('owner_program')
                count, why = CW.count_for_order(mint, program, store)
            holders.update(holder_count=count, holder_count_reason=why, holder_count_at=now if count is not None else None)
        evidence = dict(evidence, checks=dict(evidence.get('checks') or {}, holders=holders))
    stored = CW.entry_checks(store, chain or 'solana', mint, pool, now)
    checks = dict(evidence.get('checks') or {})
    hits = [*((checks.get('blacklist') or {}).get('hits') or []), *stored['blacklist']['hits']]
    checks['blacklist'] = dict(hits=hits)
    if stored['bundle']['bundled_pct'] is not None:
        checks['bundle'] = stored['bundle']
    n = rug_numbers(dict(evidence, checks=checks), snap, now)
    n['network'] = chain or 'solana'   # carried to the filler's re-check with the rest of the order-time numbers
    n['omo'] = omo_inputs(snap if snap is not None else evidence.get('market'), now)
    notes = []
    hit = rug_refusal(rails, n, advisory, notes, allow_sell_probe_unknown=allow_sell_probe_unknown)
    if n['round_trip_loss_pct'] == float('inf'):
        n['round_trip_loss_pct'] = None   # sell_probe_status preserves a kill in a JSON-compatible seal
    if notes:
        n['would_block'] = notes   # advisory rails of this book: evaluated, recorded, not refusing
    return hit, dict(n, at=now), pool


NOT_FILLED = 'recorded as a paper request only: there is no fill, position or result until the desk filler process (python3 -m sniper_office.desk.filler) picks it up; it may never fill if the price is unknown'


def _ticket_operator_override(inputs_json):
    try:
        return json.loads(inputs_json).get('evidence', {}).get('operator_override')
    except (AttributeError, TypeError, ValueError):
        return None


def _scalp_origin_lp_refusal(inputs_json):
    """Assess the LP proof recorded on the exact scanner ticket."""
    try:
        checks = json.loads(inputs_json).get('evidence', {}).get('checks', {})
    except (AttributeError, TypeError, ValueError):
        return None
    if not isinstance(checks, dict):
        return None
    origin = checks.get('pool_origin')
    if not isinstance(origin, dict) or origin.get('reason') != 'creator_pool':
        return None
    lp = checks.get('lp')
    lp = lp if isinstance(lp, dict) else {}
    status, reason = lp.get('status'), lp.get('reason')
    if status == 'pass':
        return None
    return dict(pool_origin='creator_pool', lp_status=status if status in ('kill', 'unknown') else 'unknown',
                lp_reason=reason[:120] if isinstance(reason, str) else None)


def paper_order(tools, ticket_id, reason, thesis=None, disproof=None, exit_plan=None, sl_pct=None, tp_pct=None, trail_pct=None, max_entry_price_usd=None):
    return _paper_order(tools, ticket_id, reason, thesis, disproof, exit_plan, sl_pct, tp_pct, trail_pct,
                        max_entry_price_usd, invest_auth=None)


def _paper_order(tools, ticket_id, reason, thesis=None, disproof=None, exit_plan=None, sl_pct=None, tp_pct=None,
                 trail_pct=None, max_entry_price_usd=None, *, invest_auth):
    if not isinstance(ticket_id, str) or not ticket_id or len(ticket_id) > 256:
        raise ValueError('bad_arguments')
    if type(reason) is not str or not reason.strip() or len(reason) > 160:
        return refused('reason_invalid')
    plan = dict(thesis=thesis, disproof=disproof, exit_plan=exit_plan)
    if not all(isinstance(v, str) and v.strip() and len(v) <= 400 for v in plan.values()):
        return refused('plan_required', hint='thesis, disproof and exit_plan: each one non-empty line, at most 400 characters')
    if max_entry_price_usd is not None and (type(max_entry_price_usd) not in (int, float) or not 0 < max_entry_price_usd < 1e9):
        return refused('max_entry_price_invalid')
    role = role_of(tools)
    if role == INVEST_ROLE and invest_auth is None:
        return refused('use_invest_buy')
    if invest_auth is not None and (role != INVEST_ROLE or book_id(tools) != INVEST_BOOK):
        return refused('invest_authorization_required')
    if role not in ORDER_ROLES:
        return refused('role_cannot_order')
    if role in TPSL_ROLES and (sl_pct is None or tp_pct is None):
        return refused('tp_sl_required', hint='this seat must set both sl_pct and tp_pct on every order; the order is a market entry that exits at them')
    rails = {k: v for k, v in (('sl_pct', sl_pct), ('tp_pct', tp_pct), ('trail_pct', trail_pct)) if v is not None}
    if rails:
        policy = policy_of(tools)
        if policy is None:
            return unknown('book_policy_unknown')
        bad = _rail_refusal(policy, rails)
        if bad:
            return refused(bad)
    with closing(own(tools)) as conn:
        if entry_halt(conn, tools.epoch)['entries_halted']:
            return refused('book_halted')
    if tools.cfg.get('review_gate', True) and path_of(tools, 'ledger_db') is not None:
        try:
            with closing(ro(path_of(tools, 'ledger_db'))) as conn:
                owed = unreviewed_losses(conn, book_id(tools))
        except (OSError, sqlite3.Error):
            return unknown('ledger_unreadable')
        if owed:
            return refused('review_pending', unreviewed=owed, next='call order_review for each order_id: cause (what went wrong) and change (what you will do differently); then order again')
    path = path_of(tools, 'desk_db')
    if path is None:
        return unknown('desk_config_unknown')
    try:
        j7 = path_of(tools, 'j7_db')   # a seat with both dbs (scout) also orders J7 copy tickets
        for db in (path, j7) if j7 is not None and j7 != path else (path,):
            with closing(ro(db)) as conn:
                ticket = conn.execute("SELECT network_id,mint,pool,substr(inputs_json,1,65536),ts FROM desk_tickets WHERE ticket_id=? AND stage='hard_filter' AND verdict='PASS' ORDER BY id DESC LIMIT 1", (ticket_id,)).fetchone()
            if ticket is not None:
                break
    except (OSError, sqlite3.Error):
        return unknown('desk_unreadable')
    if ticket is None:
        return refused('ticket_unknown')
    network_id, mint, pool, inputs_json, ticket_ts = ticket
    from .candidate_tickets import OPERATOR_TICKET_PREFIX
    override = tools.operator_override if isinstance(tools, _HostSeat) else None
    ticket_override = _ticket_operator_override(inputs_json)
    if (ticket_id.startswith(OPERATOR_TICKET_PREFIX) or ticket_override is not None or override is not None) and (
            override != ticket_override or not valid_sell_override(override, book=book_id(tools), network=network_id, mint=mint, pool=pool)):
        return refused('operator_override_ticket_mismatch')
    order_detail = dict(plan=plan, rails=rails, max_entry_price_usd=max_entry_price_usd)
    if override is not None:
        order_detail['operator_override'] = override
    if book_id(tools) == 'scalp-1' and (lp_refusal := _scalp_origin_lp_refusal(inputs_json)):
        return refused('scalp_gate:creator_pool_lp_unproven', **lp_refusal)
    policy = policy_of(tools) if path_of(tools, 'book_policy') else None
    rug, rug_seen = (policy or {}).get('rug_rails'), None
    if path_of(tools, 'book_policy') and policy is None:
        return unknown('book_policy_unknown')
    sealed = omo_active(policy, _now(tools) or tools.clock())
    pipeline = isinstance(getattr(tools, 'host_detail', None), dict)
    if pipeline:   # a pipeline order needs the whole protocol in this same policy read: rug rails, the omo gate and an active seal
        o = (policy or {}).get('omo')
        if not (isinstance(rug, dict) and sealed and isinstance(o, dict) and o.get('gate') is True):
            return refused('pipeline_requires_omo_protocol', rug_rails=isinstance(rug, dict), seal=sealed, gate=isinstance(o, dict) and o.get('gate') is True)
    gate_results = []
    if isinstance(rug, dict):   # hard rails, configured per book (book_policy.json rug_rails); absent means this book has none
        advisory = policy.get('rug_rails_advisory') if isinstance(policy.get('rug_rails_advisory'), list) else ()
        hit, rug_seen, pool = _rug_gate(tools, rug, inputs_json, network_id, mint, pool, advisory,
                                        allow_sell_probe_unknown=override is not None)
        gate_results.append({'id': 'rug_rails', 'pass': hit is None, 'detail': hit[0] if hit else 'pass'})
        gate_results += [{'id': 'operator_override' if w['reason'].startswith('operator_override:') else 'rug_advisory',
                          'pass': True, 'detail': w['reason']} for w in (rug_seen or {}).get('would_block') or []]
        if hit:
            if sealed:
                return _seal_refusal(tools, hit[0], hit[1], gate_results, dict(rug=rug_seen, detail=hit[1]), ticket_id=ticket_id, network_id=network_id, mint=mint, pool=pool, reason=reason,
                                     detail=order_detail)
            return refused(hit[0], **hit[1])
        o = (policy or {}).get('omo')
        if isinstance(o, dict) and o.get('gate') is True and type(o.get('since')) in (int, float) and (_now(tools) or tools.clock()) >= o['since']:   # omo's fixed entry rules, after the rug rails
            reader = FR.reader_for_config(tools.cfg) if not pipeline else None
            if reader is not None:   # Legacy seat evidence only. Entry rules do not use it.
                heat, heat_at, heat_why = reader.score_for_order(mint, _now(tools) or tools.clock(), network=network_id or 'solana')
                rug_seen = dict(rug_seen or {}, fomo=dict(score=heat, fetched_at=heat_at, reason=heat_why, formula='office-crowdheat'))
            inputs = dict((rug_seen or {}).get('omo') or {})
            defaulted = []
            if pipeline:   # the omo pipeline follows the original: a missing input reads as 0 (no links as none), recorded as defaulted:<field>
                for k, zero in OMO_ZERO.items():
                    if inputs.get(k) is None:
                        inputs[k] = zero
                        defaulted.append(k)
            rules = OMO.entry_rules(inputs) + _omo_book_rules(tools, mint, policy)
            gate_results += [{'id': 'omo_input', 'pass': True, 'detail': 'defaulted:' + k} for k in defaulted]
            gate_results += [dict(r, rule='omo') for r in rules]
            failed = next((r for r in rules if not r['pass']), None)
            if failed:
                why, more = 'omo_gate:' + failed['id'], dict(rules=rules)
                if sealed:
                    return _seal_refusal(tools, why, more, gate_results, dict(rug=rug_seen), ticket_id=ticket_id, network_id=network_id, mint=mint, pool=pool, reason=reason,
                                         detail=order_detail)
                return refused(why, **more)
    ledger = path_of(tools, 'ledger_db')
    reentry = False
    if ledger is not None:   # one entry per coin per book, unless the book allows re-entry after a cooldown; an unreadable ledger is unknown
        try:
            with closing(ro(ledger)) as conn:
                collation = ' COLLATE NOCASE' if pipeline and isinstance(mint, str) and CH.EVM_ADDRESS.fullmatch(mint) else ''
                prior = conn.execute(f'SELECT order_id,state,closed_at FROM orders WHERE book_id=? AND mint=?{collation} ORDER BY requested_at DESC',
                                     (book_id(tools), mint)).fetchall()
        except (OSError, sqlite3.Error):
            return unknown('ledger_unreadable')
        if prior:
            cooldown = (policy or {}).get('reentry_cooldown_s')
            now = _now(tools) or tools.clock()
            if not (F.finite(cooldown) and cooldown >= 0 and all(r[1] == 'closed' and F.finite(r[2]) for r in prior)):
                return out(dict(state='duplicate', reason='coin_already_ordered', order_id=prior[0][0]), False)
            if now - max(r[2] for r in prior) < cooldown:
                return out(dict(state='duplicate', reason='reentry_cooldown', order_id=prior[0][0],
                                retry_after_s=round(cooldown - (now - max(r[2] for r in prior)))), False)
            reentry = True
    try:
        retry_eligible = pipeline and isinstance(tools, _HostSeat) and book_id(tools) == 'omo-1'
        retry_eligible = retry_eligible or (invest_auth is not None and book_id(tools) == INVEST_BOOK)
        retry_ticket_at = _stamp(ticket_ts) if sealed and retry_eligible else None
        request_id = _queued(tools, 'order', seal=(gate_results, dict(rug=rug_seen)) if sealed else None,
                             retry_ticket_at=retry_ticket_at, reentry=reentry, invest_auth=invest_auth,
                             ticket_id=ticket_id, network_id=network_id, mint=mint, pool=pool, reason=reason,
                             detail=dict(order_detail, rug=rug_seen,
                                         **({'omo_exit': OMO.exit_profile(policy)} if isinstance((policy or {}).get('omo'), dict) else {})))
    except SealUnavailable as exc:
        return unknown('seal_store_unavailable', why=str(exc))
    except RetryLedgerUnavailable:
        return unknown('ledger_unreadable')
    except InvestAuthorizationRefusal as exc:
        return refused(str(exc))
    except InvestAuthorizationUnavailable as exc:
        return unknown(str(exc))
    except sqlite3.IntegrityError:
        return out(dict(state='duplicate', reason='coin_already_requested'), False)
    return out(dict(state='queued', request_id=request_id, order_id=None, filled=False, note=NOT_FILLED,
                    **({'operator_override': override} if override is not None else {})))


def paper_exit(tools, order_id, reason, *, expected_position=None):
    return _paper_exit(tools, order_id, reason, invest_auth=None, expected_position=expected_position)


def _paper_exit(tools, order_id, reason, *, invest_auth, expected_position):
    if type(order_id) is not str or not order_id or len(order_id) > 128 or type(reason) is not str or not reason.strip() or len(reason) > 160:
        return refused('exit_request_invalid')
    role = role_of(tools)
    if role == INVEST_ROLE and invest_auth is None:
        return refused('use_invest_sell')
    investor = role == INVEST_ROLE and book_id(tools) == INVEST_BOOK
    if invest_auth is not None and not investor:
        return refused('invest_authorization_required')
    if role not in ORDER_ROLES:
        return refused('role_cannot_exit')
    if investor and not isinstance(expected_position, dict):
        return refused('invest_position_required')
    if not investor and expected_position is not None and (not isinstance(tools, _HostSeat) or role != 'omo' or book_id(tools) != 'omo-1'):
        return refused('role_cannot_exit')
    ledger = path_of(tools, 'ledger_db')
    known = None
    try:
        if ledger is not None:
            with closing(ro(ledger)) as conn:
                known = conn.execute('SELECT state,exit_requested_at FROM orders WHERE order_id=? AND book_id=?', (order_id, book_id(tools))).fetchone()
        with closing(own(tools)) as conn:
            queued = conn.execute("SELECT 1 FROM desk_paper_requests WHERE kind='order' AND epoch_id=? AND request_id=? AND actor_id=?", (tools.epoch, order_id, tools.actor)).fetchone()
    except (OSError, sqlite3.Error):
        return unknown('ledger_unreadable')
    if investor and (known is None or known[0] != 'open'):
        return refused('position_not_open')
    if known is None and not queued:
        return refused('order_not_in_this_book') if ledger is not None else unknown('ledger_config_unknown')
    if known is not None and (known[0] not in ('pending', 'open')):
        return refused('not_open')
    if known is not None and known[1] is not None:
        return refused('exit_already_requested')
    try:
        detail = {'expected_position': expected_position} if expected_position is not None else {}
        request_id = _queued(tools, 'exit', invest_auth=invest_auth, order_id=order_id, reason=reason, detail=detail)
    except ExitSeatChanged:
        return refused('role_cannot_exit')
    except InvestAuthorizationRefusal as exc:
        return refused(str(exc))
    except InvestAuthorizationUnavailable as exc:
        return unknown(str(exc))
    except sqlite3.IntegrityError:
        return refused('exit_already_requested')
    return out(dict(state='queued', request_id=request_id, order_id=order_id, filled=False, note=NOT_FILLED))


class _HostSeat:
    """The omo pipeline's stand-in for a seat's tools: the omo seat's config and roster row, the host clock. host_detail rides into the sealed request."""
    def __init__(self, cfg, actor, epoch, incarnation, clock, host_detail, operator_override=None):
        self.cfg, self.actor, self.epoch, self.incarnation, self.clock, self.db_path, self.host_detail = cfg, actor, epoch, incarnation, clock, cfg['office_db'], host_detail
        self.operator_override = operator_override


def host_order(cfg, actor, ticket_id, verdict, cycle_id, *, clock=None, operator_override=None):
    """The omo pipeline's one order path (host side): paper_order for the omo seat's roster row, so every rail, the omo gate, the seal and the
    queue are the seat path's own. The model's verdict supplies the plan text only; its fomo number is recorded as commentary (pipeline.model_fomo) and never gates.
    Returns paper_order's result dict."""
    import time as _time
    if not isinstance(cycle_id, str) or not cycle_id or len(cycle_id) > 128 or not isinstance(verdict, dict):
        raise ValueError('bad_arguments')
    with closing(sqlite3.connect(cfg['office_db'], timeout=5)) as conn:
        row = conn.execute('SELECT role,epoch_id,sealed,incarnation FROM office_v2_roster WHERE actor_id=?', (actor,)).fetchone()
    if row is None or row[0] != 'omo' or row[2]:
        return dict(state='refused', reason='pipeline_seat_not_omo')
    fomo = verdict.get('fomo')
    seat = _HostSeat(cfg, actor, row[1], row[3], clock or _time.time,
                     dict(cycle_id=cycle_id, model=str(verdict.get('model') or '')[:64] or None, model_fomo=fomo if type(fomo) in (int, float) else None),
                     operator_override=operator_override)
    line = lambda k, d: (str(verdict.get(k) or '').strip().replace('\n', ' ') or d)[:400]
    reason = operator_override.get('reason', '') if isinstance(operator_override, dict) else ('omo pipeline ' + cycle_id)[:160]
    doc = paper_order(seat, ticket_id, reason, thesis=line('thesis', 'omo verdict buying'), disproof=line('invalidation', 'omo invalidation not stated'),
                      exit_plan='omo exit profile (frozen at order); Office catastrophe backstop and max hold')
    return json.loads(doc['content'][0]['text'])
