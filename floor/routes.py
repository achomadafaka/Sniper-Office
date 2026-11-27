"""The floor's server side, loaded by `ui.py` from the floor folder (trusted code, like rooms.json and sources.json): every markets room in one read, the J7 copy lane's live view, services (guard
file, systemd units, creator collector), token names, and the two token-gated writes. Everything is read only except `halt_book` and `say` (the markets plug-in's own functions on a read-write connection)
and the names cache table (this process's own file). `databases()` names the project databases `sources.json` may query; `routes()` returns the extra GET and POST routes."""
import json
from contextlib import closing, nullcontext
from pathlib import Path
import re
import ipaddress
import sqlite3
import statistics
import subprocess
import time

from sniper_office import views as V

DEFAULT_DBS = dict(j7='j7.db', markets='markets.db', markets_ledger='markets_ledger.db', wallet='wallet_network.db', narrative='narrative.db', x='x.db')


# ---- the floor's newer rooms: markets plug-in, J7 copy lane, services, token names (read only; the one write is the names cache)

def _unknown(reason):
    return dict(state='unknown', reason=reason)


def markets(markets_db, ledger_db, *, now, cfg=None, internal=False, epoch=None):
    """Every markets room payload in one read (sniper_office.markets.api, read-only connections): {state, as_of, rooms: {room: payload or {state: unknown, reason}}}. A missing database or table is unknown, never an empty success."""
    from sniper_office.markets import api as MA, books as MB, common as MC
    from sniper_office.markets.meme_leads import story_leads
    from sniper_office.markets import floor_board as FB
    from sniper_office.services.replay_reports import recent
    def open_ro(path):
        if not (path and Path(path).is_file()):
            return None, 'markets_db_missing'
        try:
            return MC.ro(path), None
        except sqlite3.Error:
            return None, 'markets_db_unreadable'
    (feed, feed_bad), (led, led_bad) = open_ro(markets_db), open_ro(ledger_db)
    boundary = MA.ledger_boundary(ledger_db) if ledger_db else None   # the active ledger's epoch start and archive, read apart from the feed
    if feed is None and led is None:
        return dict(state='unknown', reason=feed_bad, as_of=now, rooms={}, ledger_boundary=boundary)
    pol = MB.policy(cfg)
    rooms = {}
    try:   # each room is gated on the databases it reads, and a failed room says why instead of looking empty
        for name, needs, call in (('newsroom', 'fl', lambda: MA.newsroom(feed, led, now, pol)), ('situation', 'f', lambda: MA.situation(feed, now)), ('strategies', 'l', lambda: dict(MA.ST.results(led), backtests=recent(led, epoch))),
                                  ('paper_labs', 'fl', lambda: MA.paper_labs(feed, led, now, pol)), ('sports', 'f', lambda: MA.sports(feed, now, internal=internal)), ('explorer', 'fl', lambda: MA.explorer(feed, led, now)),
                                  ('memes', 'f', lambda: MA.meme_candidates(feed, now)), ('meme_story_leads', 'f', lambda: story_leads(feed, now)), ('coach', 'l', lambda: MA.coach(led)), ('lab', 'l', lambda: MA.video_lab(led)), ('control', 'fl', lambda: MA.control(feed, led, now, pol)), ('board', 'fl', lambda: FB.board(feed, led, now))):
            missing = ('f' in needs and feed is None and feed_bad) or ('l' in needs and led is None and led_bad)
            if missing:
                rooms[name] = _unknown(missing)
                continue
            try:
                rooms[name] = call()
            except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
                rooms[name] = _unknown('%s:%s' % (type(exc).__name__, str(exc)[:80]))
    finally:
        for c in (feed, led):
            c and c.close()
    return dict(state='known', as_of=now, rooms=rooms, ledger_boundary=boundary)


def halt_book(ledger_db, book_id, halted, reason, *, now):
    """The token-gated write: stop or resume new entries in one markets book (the plug-in's own book_halt on a read-write connection)."""
    from sniper_office.markets import api as MA, common as MC
    if not ledger_db or not Path(ledger_db).is_file():
        return dict(state='refused', reason='ledger_missing')
    led = MC.connect(ledger_db, MC.LEDGER_SCHEMA)
    try:
        return MA.book_halt(led, book_id, bool(halted), 'operator', now, str(reason or '')[:200])
    finally:
        led.close()


def say(ledger_db, office_db, to_role, text, *, now):
    from sniper_office.markets import api as MA, common as MC
    if not ledger_db or not Path(ledger_db).is_file():
        return dict(state='refused', reason='ledger_missing')
    led = MC.connect(ledger_db, MC.LEDGER_SCHEMA)
    try:
        return MA.operator_notes.queue(led, office_db, to_role, text, now)
    finally:
        led.close()


LIVE_WINDOW_S = 900
LIVE_COINS = 14
LIVE_ROWS = 4000


def _median(values):
    return statistics.median_high(values) if values else None


def live(office_db, j7_db, ledgers=(), *, now, since=None):
    """The copy lane's live view, polled about once a second: the J7 book rows and open positions (desk_live_pnl, one row per order and a book row with order_id ''), the signals of the last hour, and
    the 1 s ticks of every coin shown, newer than `since` (default the last 15 minutes). tp/sl come from the order's frozen policy and are on the net exit value, so the lines are drawn from the entry price as an approximation.
    A missing table is unknown for that part, never zero."""
    full = not (V._finite(since) and since > now - 3600)
    since = now - LIVE_WINDOW_S if full else since
    out = dict(as_of=now, since=since, books=None, positions=None, signals=None, ticks={}, resolution=None, state='unknown')
    try:
        with V._ro(office_db) as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute('SELECT * FROM desk_live_pnl ORDER BY book_id,order_id LIMIT 200').fetchall()] if _has(conn, 'desk_live_pnl') else None
    except sqlite3.Error:
        rows = None
    if rows is not None:
        for r in rows:
            r.pop('state', None) if r.get('order_id') == '' else None
        out['books'] = [r for r in rows if r['order_id'] == '']
        out['positions'] = [r for r in rows if r['order_id'] != '']
        orders = {}
        for path in ledgers:
            try:
                with V._ro(path) as conn:
                    for o in conn.execute('SELECT order_id,entry_price_usd,filled_at,qty,spend_usd,policy_json FROM orders WHERE state=\'open\''):
                        orders[o[0]] = o
            except sqlite3.Error:
                continue
        for p in out['positions']:
            o = orders.get(p['order_id'])
            if o:
                try:
                    pol = json.loads(o[5] or '{}')
                except ValueError:
                    pol = {}
                p.update(entry_price_usd=o[1], filled_at=o[2], sl_pct=pol.get('sl_pct'), tp_pct=pol.get('tp_pct'), trail_pct=pol.get('trail_pct'))
    coins = []
    for p in out['positions'] or []:
        if p.get('chain') and p.get('mint'):
            coins.append((p['chain'], p['mint']))
    try:
        with V._ro(j7_db) as conn:
            conn.row_factory = sqlite3.Row
            sig = [dict(r) for r in conn.execute("SELECT signal_id,kind,trader_id,handle,chain,network_id,token,symbol,side,usd,price_usd,mcap_usd,recv_at,trade_at,ticket_id,outcome_json FROM j7_signals WHERE recv_at>? ORDER BY recv_at DESC LIMIT 60", (now - 3600,)).fetchall()] if _has(conn, 'j7_signals') else None
            out['signals'] = sig
            for s in sig or []:
                if s['side'] == 'buy' and (s['chain'], s['token']) not in coins:
                    coins.append((s['chain'], s['token']))
            coins = coins[:LIVE_COINS]
            have_ticks = _has(conn, 'ticks')
            budget = LIVE_ROWS
            first_signal = {}
            for s in sig or []:
                first_signal[(s['chain'], s['token'])] = min(s['recv_at'], first_signal.get((s['chain'], s['token']), s['recv_at']))
            for chain, token in coins if have_ticks else ():
                # a full read reaches back to a coin's earliest signal this hour (the recorder watches a coin only for a while after it), so its chart has the price since the signal
                start = min(since, first_signal.get((chain, token), since) - 60) if full else since
                rs = conn.execute('SELECT at,price_usd,changed FROM ticks WHERE chain=? AND token=? AND at>? ORDER BY at DESC LIMIT ?', (chain, token, start, min(budget, 1200))).fetchall()[::-1]
                budget -= len(rs)
                out['ticks'][chain + ':' + token] = [[r[0], r[1], r[2]] for r in rs]
            if have_ticks:
                gaps, moves = [], []
                for chain, token in coins[:3]:
                    rs = conn.execute('SELECT at,changed FROM ticks WHERE chain=? AND token=? AND at>? ORDER BY at', (chain, token, now - 300)).fetchall()
                    gaps += [b[0] - a[0] for a, b in zip(rs, rs[1:])]
                    ch = [r[0] for r in rs if r[1]]
                    moves += [b - a for a, b in zip(ch, ch[1:])]
                out['resolution'] = dict(poll_gap_median_s=_median(gaps), price_gap_median_s=_median(moves), coins=len(coins[:3]), window_s=300)
            out['ticks_last_at'] = conn.execute('SELECT max(at) FROM ticks').fetchone()[0] if have_ticks else None
    except sqlite3.Error:
        pass
    for s in out['signals'] or []:
        s['outcome'] = None
        try:
            s['outcome'] = json.loads(s.pop('outcome_json') or 'null')
        except ValueError:
            pass
    out['state'] = 'known' if out['books'] is not None or out['signals'] is not None else 'unknown'
    return out


def _has(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


GUARD_MAX_AGE_S = 60


def guard_state(path, *, now):
    """The host watchdog's guard file as the launcher reads it: ready, paused with the reason, or stale/unreadable (which the launcher treats as not ready)."""
    if not path:
        return _unknown('no_guard_file_given')
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return dict(state='unreadable', reason='guard_file_missing_or_malformed')
    if not isinstance(doc, dict):
        return dict(state='unreadable', reason='guard_file_malformed')
    at = doc.get('at')
    age = now - at if V._finite(at) else None
    fresh = age is not None and -5 <= age <= GUARD_MAX_AGE_S
    return dict(state=doc.get('state') if fresh and doc.get('state') in ('ready', 'paused') else 'stale', reason=V._title(str(doc.get('reason') or ''), 120) or None, at=at if V._finite(at) else None, age_s=age,
                latched=doc.get('latched') is True, policy=V._title(str(doc.get('guard_policy_version') or ''), 40) or None)


OMO_UNIT = 'office-omo-pipeline'
SEAT_ROLES = ('head', 'scout', 'omo', 'pm_trader', 'perps_trader', 'stocks_trader', 'newsdesk',
              'researcher', 'coach', 'judge', 'judge_gpt', 'explorer', 'forensics', 'narrative', 'copy_desk')
UNITS = ('office-j7-listener', 'office-j7-ticks', 'office-paper-filler', 'office-desk-feed', 'office-bsc-feed',
         'office-network-feed', 'office-story-watch', 'office-cluster-watch', 'office-narrative', 'office-xcap',
         'office-host-watchdog', 'office-creator-collect', 'office-creator-venue', 'office-scalp', OMO_UNIT,
         'office-crew-host', 'office-crew-bridge', 'office-markets-intel-hl', 'office-ui', 'office-clock'
         ) + tuple('office-markets-feed@' + name for name in
                   ('polymarket', 'perps', 'stocks', 'news', 'sports', 'books', 'rules', 'gemini_sports')
                   ) + tuple('office-seat@' + role for role in SEAT_ROLES)
TIMED = ('office-clock',)          # oneshot units run by a timer of the same name: judged by the timer, never by the service being inactive
CLOCK_MAX_AGE_S = 600


def _unit_timestamp(raw):
    if isinstance(raw, str) and re.fullmatch(r'@[0-9]+', raw):
        return int(raw[1:]) or None
    return None


def unit_states(runner=None, *, units=UNITS):
    """Read systemd user-unit state and transition times for configured floor units."""
    run = runner or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=3).stdout)
    out = {}
    names = [u + '.service' for u in units] + [u + '.timer' for u in units if u in TIMED]
    props = ('Id,ActiveState,SubState,LoadState,UnitFileState,Type,ActiveEnterTimestamp,'
             'InactiveEnterTimestamp,StateChangeTimestamp')
    try:
        text = run(['systemctl', '--user', '--timestamp=unix', 'show', '-p', props, '--', *names])
    except (OSError, subprocess.SubprocessError):
        return None
    for block in text.split('\n\n'):
        f = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        ident = f.get('Id', '')
        if ident.endswith(('.service', '.timer')) and f.get('LoadState') != 'not-found':
            out[ident.rsplit('.', 1)[0] + ('.timer' if ident.endswith('.timer') else '')] = dict(
                active=f.get('ActiveState'), sub=f.get('SubState'), enabled=f.get('UnitFileState'),
                type=f.get('Type'), activated_at=_unit_timestamp(f.get('ActiveEnterTimestamp')),
                inactive_at=_unit_timestamp(f.get('InactiveEnterTimestamp')),
                changed_at=_unit_timestamp(f.get('StateChangeTimestamp')))
    return out


def _runtime_unit(row):
    row = row or {}
    active = row.get('active')
    if active == 'inactive':
        return dict(state='stopped', since=row.get('inactive_at') or row.get('changed_at'))
    if active in ('failed', 'deactivating'):
        return dict(state='stopped', since=row.get('changed_at'))
    if row.get('enabled') in ('disabled', 'masked', 'masked-runtime'):
        return dict(state='stopped', since=None)
    if active in ('active', 'reloading'):
        return dict(state='running', since=row.get('activated_at'))
    return dict(state='unknown', since=None)


def _omo_last_stop():
    """The journal retains this manager event after systemd unloads a stopped unit."""
    try:
        raw = subprocess.run(
            ['journalctl', '--user', '--no-pager', '-n', '1', '-o', 'json', '--output-fields=USER_UNIT',
             'USER_UNIT=' + OMO_UNIT + '.service', 'MESSAGE_ID=9d1aaa27d60140bd96365438aad20286'],
            capture_output=True, text=True, timeout=2, check=True,
        ).stdout
        return int(json.loads(raw)['__REALTIME_TIMESTAMP']) / 1_000_000
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


def _omo_limits(cfg):
    path = cfg.get('omo_pipeline_config') or Path(cfg['office_db']).parent.parent / 'config/omo_pipeline.json'
    try:
        doc = json.loads(Path(path).read_text())
        interval = doc.get('interval_s')
        ceiling = doc.get('model_seat', {}).get('ceiling_s')
    except (OSError, ValueError, AttributeError):
        interval = ceiling = None
    interval = interval if type(interval) is int and 0 <= interval <= 3600 else 300
    ceiling = ceiling if type(ceiling) is int and 10 <= ceiling <= 3600 else 900
    return max(600, 2 * interval), ceiling + 60


def _cycle_activity(cycle):
    return next((cycle[key] for key in ('completed_at', 'thinking_at', 'at') if V._finite(cycle.get(key))), None)


def _omo_pipeline_view(unit, latest, now, idle_limit, runtime_limit):
    live = _runtime_unit(unit)
    since = live['since']
    last = _cycle_activity(latest or {})
    state = live['state']
    if state == 'stopped':
        if since is None and unit.get('active') == 'inactive':
            since = _omo_last_stop()
        state = 'halted'
    if state == 'running' and latest is not None:
        base = max((at for at in (last, since) if at is not None), default=None)
        running_cycle = latest.get('state') == 'running' and base == last
        limit = runtime_limit if running_cycle else idle_limit
        if base is not None and now - base > limit:
            return dict(state='stale', since=base + limit, age_s=now - base, last_cycle_at=last)
    return dict(state=state, since=since, age_s=max(0, now - since) if since is not None else None, last_cycle_at=last)


def _omo_cycle_view(cycle, unit, now, runtime_limit):
    state = cycle.get('state')
    reason = V._title(cycle.get('reason'), 160) or None
    timing = cycle.get('model_timing')
    ended = timing.get('ended_by') if isinstance(timing, dict) else None
    if state == 'running':
        at = _cycle_activity(cycle)
        live = _runtime_unit(unit)
        if live['state'] == 'stopped':
            state, reason = 'interrupted', 'pipeline_halted'
        elif at is not None and now - at > runtime_limit:
            state, reason = 'interrupted', 'cycle_exceeded_runtime'
        elif at is not None and live['since'] is not None and at < live['since']:
            state, reason = 'interrupted', 'service_restarted'
        elif live['state'] == 'unknown':
            reason = 'pipeline_state_unknown'
    elif state == 'aborted':
        state = 'interrupted'
    elif state != 'completed':
        timeout = reason in ('model_timeout', 'model_stall', 'model_ceiling') or ended in ('stall', 'ceiling')
        state = 'timed_out' if timeout else 'failed'
    return dict(cycle, outcome=dict(state=state, reason=reason, ended_by=ended))


def judge_units(states, clock_age):
    """What the Control room lists: only units that are enabled, each with ok true or false and a note. A timed oneshot is judged by its timer (and, for the clock, the age of the clock file); a disabled unit is not listed, only counted."""
    if states is None:
        return None, None
    shown, hidden = {}, 0
    for name, v in sorted(states.items()):
        if name.endswith('.timer'):
            continue
        timer = states.get(name + '.timer')
        if v['type'] == 'oneshot' and timer:
            ok = timer['active'] == 'active' and (name != 'office-clock' or (clock_age is not None and 0 <= clock_age < CLOCK_MAX_AGE_S))
            shown[name] = dict(active='timer ' + str(timer['active']), sub=timer['sub'], ok=ok, note=None if name != 'office-clock' else ('clock file %s s old' % round(clock_age)) if clock_age is not None else 'clock file unreadable')
        elif v['enabled'] in ('enabled', 'enabled-runtime'):
            shown[name] = dict(active=v['active'], sub=v['sub'], ok=v['active'] == 'active', note=None)
        else:
            hidden += 1
    return shown, hidden


def creator_state(directory):
    """The BSC creator collector's checkpoint.json: status, calls, launches seen (token and transaction ids only). Unknown when there is none."""
    if not directory:
        return _unknown('no_creator_dir_given')
    doc = None
    for name in ('collect/checkpoint.json', 'checkpoint.json'):      # the collector's state_dir is a subfolder of the creator dir in the deployed layout
        try:
            raw = Path(directory, name).read_text()
            doc = json.loads(raw) if len(raw) < 2_000_000 else None
            break
        except (OSError, ValueError):
            continue
    else:
        return _unknown('no_checkpoint')
    if not isinstance(doc, dict):
        return _unknown('checkpoint_malformed')
    launches = [dict(token=str(x.get('token'))[:66], tx_hash=str(x.get('tx_hash'))[:80]) for x in doc.get('launches') or [] if isinstance(x, dict)][:20]
    return dict(state='known', status=doc.get('status'), reason=doc.get('reason'), calls=doc.get('calls'), last_error=V._title(str(doc.get('last_error') or ''), 120) or None, started_at=doc.get('started_at_utc'), launches=launches,
                chain='bsc', venue_discoveries=len(list(Path(directory, 'venue').glob('discovery-*.json'))[:5000]))


def services(office_db, j7_db, *, now, guard_file=None, creator_dir=None, runner=None, clock_file=None):
    """Control room extras: guard state, unit states, J7 listener liveness (newest signal; the listener keeps no status table), the tick recorder's newest tick, the crew bridge cursor, the creator collector."""
    try:
        clock_at = json.loads(Path(clock_file).read_text()).get('at') if clock_file else None
    except (OSError, ValueError, AttributeError):
        clock_at = None
    states = unit_states(runner=runner)
    units, hidden = judge_units(states, now - clock_at if V._finite(clock_at) else None)
    runtime = {name: _runtime_unit((states or {}).get(name + '.timer' if name in TIMED else name)) for name in UNITS}
    out = dict(as_of=now, guard=guard_state(guard_file, now=now), units=units, units_not_enabled=hidden,
               runtime_units=runtime, creator=creator_state(creator_dir), j7=_unknown('j7_db_unreadable'),
               ticks=_unknown('no_ticks_table'), crew=_unknown('no_crew_cursor'))
    try:
        with V._ro(j7_db) as conn:
            if _has(conn, 'j7_signals'):
                n, last, last1h = conn.execute('SELECT count(*),max(recv_at),sum(recv_at>?) FROM j7_signals', (now - 3600,)).fetchone()
                out['j7'] = dict(state='known', signals_total=n, signals_1h=last1h or 0, last_recv_at=last, note='the listener keeps no status table: liveness is the newest stored signal')
            if _has(conn, 'ticks'):
                last = conn.execute('SELECT at FROM ticks ORDER BY id DESC LIMIT 1').fetchone()
                n60 = conn.execute('SELECT count(DISTINCT chain||token) FROM ticks WHERE at>?', (now - 60,)).fetchone()[0]
                out['ticks'] = dict(state='known', last_at=last[0] if last else None, coins_60s=n60)
    except sqlite3.Error:
        pass
    try:
        with V._ro(office_db) as conn:
            if _has(conn, 'crew_bridge_cursor'):
                out['crew'] = dict(state='known', cursors={r[0]: r[1] for r in conn.execute('SELECT name,value FROM crew_bridge_cursor LIMIT 10')})
    except sqlite3.Error:
        pass
    return out


NAME_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]')
CHAIN_RE = re.compile(r'[a-z0-9][a-z0-9-]{1,23}')
MINT_RE = re.compile(r'[A-Za-z0-9]{20,66}')
NAMES_DDL = 'CREATE TABLE IF NOT EXISTS token_names(chain TEXT NOT NULL, token TEXT NOT NULL, name TEXT, symbol TEXT, source TEXT NOT NULL, fetched_at REAL NOT NULL, PRIMARY KEY(chain, token))'
NAMES_RETRY_S = 900.
NAMES_GAP_S = 1.2
NAMES_URL = 'https://api.dexscreener.com/tokens/v1/%s/%s'


def clean_name(text, n=40):
    """Provider text is untrusted: control and bidi characters out, whitespace folded, length capped."""
    return ' '.join(NAME_CHARS.sub('', text).split())[:n] if isinstance(text, str) else None


def parse_ids(raw):
    """'chain:mint,chain:mint' -> [(chain, mint)], at most 60, malformed ones dropped."""
    out = []
    for part in (raw or '').split(',')[:60]:
        chain, _, mint = part.partition(':')
        if CHAIN_RE.fullmatch(chain) and MINT_RE.fullmatch(mint) and (chain, mint) not in out:
            out.append((chain, mint))
    return out


def _dexscreener(fetch, chain, token):
    """(name, symbol) from DexScreener's token endpoint, or None. https only, one host, no redirects (markets.common.http)."""
    doc = json.loads(fetch(NAMES_URL % (chain, token)))
    for pair in doc if isinstance(doc, list) else []:
        base = pair.get('baseToken') if isinstance(pair, dict) else None
        if isinstance(base, dict) and str(base.get('address', '')).lower() == token.lower() and clean_name(base.get('name')):
            return clean_name(base.get('name')), clean_name(base.get('symbol'), 16)
    return None


class TokenNames:
    """Token names for the page. Local data first (J7 signal symbols, the narrative launch table, ledger tickers), then a host-side cache table filled one DexScreener lookup at a time (at most one per NAMES_GAP_S,
    a miss is retried after NAMES_RETRY_S), never on a request thread. Names are provider text: cleaned and capped here, rendered as text by the page. Seats never read this."""

    def __init__(self, cache_db, local, fetch=None, start=True):
        import queue
        import threading
        self.cache_db, self.local, self.queue, self.pending = cache_db, local, queue.Queue(maxsize=200), set()
        self.lock = threading.Lock()
        self.fetch = fetch or (lambda url: __import__('sniper_office.markets.common', fromlist=['http']).http(url, allow={'api.dexscreener.com'}, timeout=8.))
        if cache_db:
            with sqlite3.connect(cache_db, timeout=5) as c:
                c.execute(NAMES_DDL)
        if start and cache_db:
            threading.Thread(target=self._worker, daemon=True).start()

    def _cached(self, ids):
        if not self.cache_db:
            return {}
        with sqlite3.connect('file:%s?mode=ro' % self.cache_db, uri=True, timeout=2) as c:
            return {(r[0], r[1]): r[2:] for r in c.execute('SELECT chain,token,name,symbol,fetched_at FROM token_names WHERE chain||\':\'||token IN (%s)' % ','.join('?' * len(ids)), [a + ':' + b for a, b in ids])} if ids else {}

    def lookup(self, ids, now):
        """{'chain:mint': {name, symbol, source}} for what is known; unknown coins are queued for the worker and come back on a later call."""
        got = self.local(ids) if self.local else {}
        cached = self._cached(ids)
        out = {}
        for key in ids:
            local, c = got.get(key, {}), cached.get(key)
            name, symbol = (c[0] if c else None), (c[1] if c else None) or local.get('symbol')
            name = name or local.get('name')
            if name or symbol:
                out[key[0] + ':' + key[1]] = dict(name=name, symbol=symbol, source='dexscreener' if c and c[0] else 'local')
            if not name and not (c and now - c[2] < NAMES_RETRY_S) and self.cache_db:
                with self.lock:
                    if key not in self.pending:
                        try:
                            self.queue.put_nowait(key);self.pending.add(key)
                        except Exception:
                            pass
        return out

    def step(self, key, now):
        """One lookup, recorded either way (a miss is a row with no name, so it is not retried before NAMES_RETRY_S)."""
        try:
            found = _dexscreener(self.fetch, *key)
        except (OSError, ValueError, KeyError):
            found = None
        with sqlite3.connect(self.cache_db, timeout=5) as c:
            c.execute('INSERT OR REPLACE INTO token_names VALUES(?,?,?,?,?,?)', (key[0], key[1], found[0] if found else None, found[1] if found else None, 'dexscreener', now))
        with self.lock:
            self.pending.discard(key)

    def _worker(self):
        while True:
            key = self.queue.get()
            self.step(key, time.time())
            time.sleep(NAMES_GAP_S)


def local_names(j7_db, narrative_db):
    """A `local` reader for TokenNames: symbols from J7 signals, names and symbols from the narrative launch table. Read only; an unreadable file contributes nothing."""
    def read(ids):
        out = {}
        for path, sql, cols in ((j7_db, 'SELECT chain,token,symbol FROM j7_signals WHERE chain=? AND token=? AND symbol IS NOT NULL AND symbol!=\'\' ORDER BY recv_at DESC LIMIT 1', 'cs'),
                                (narrative_db, 'SELECT network_id,mint,name,symbol FROM launches WHERE network_id=? AND mint=?', 'cns')):
            if not path:
                continue
            try:
                with V._ro(path) as conn:
                    for chain, token in ids:
                        r = conn.execute(sql, (chain, token)).fetchone()
                        if r:
                            d = out.setdefault((chain, token), {})
                            if cols == 'cs':
                                d['symbol'] = d.get('symbol') or clean_name(r[2], 16)
                            else:
                                d['name'], d['symbol'] = d.get('name') or clean_name(r[2]), d.get('symbol') or clean_name(r[3], 16)
            except sqlite3.Error:
                continue
        return out
    return read


def databases(cfg):
    """Every project database name -> path: the flags given (`--db NAME=PATH`, `--markets-db`, ...), else the conventional file beside the office store."""
    here = Path(cfg['office_db']).resolve().parent
    given = cfg.get('databases') or {}
    return {**{k: given.get(k) or str(here / v) for k, v in DEFAULT_DBS.items()}, **{k: v for k, v in given.items() if k not in DEFAULT_DBS}}


def _since(query):
    raw = query.get('since', [''])[0]
    return float(raw) if raw else None


TOOL_REQUEST_DISPOSITIONS = Path(__file__).resolve().parent.parent / 'config' / 'tool_request_dispositions.json'
TOOL_REQUEST_LIMIT = 500


def tool_requests(office_db, *, now):
    """Recent seat requests joined to the Toolsmith's explicit dispositions by event ID."""
    dispositions = 'known'
    try:
        manifest = json.loads(TOOL_REQUEST_DISPOSITIONS.read_text())
    except FileNotFoundError:
        manifest, dispositions = {}, 'unavailable'
    except (OSError, UnicodeError):
        return dict(_unknown('dispositions_unavailable'), as_of=now)
    except ValueError:
        return dict(_unknown('dispositions_invalid'), as_of=now)
    if not isinstance(manifest, dict):
        return dict(_unknown('dispositions_invalid'), as_of=now)
    for event_id, item in manifest.items():
        if not isinstance(item, dict):
            return dict(_unknown('dispositions_invalid:' + event_id[:100]), as_of=now)
        state, reason, tool = (item.get(field) for field in ('state', 'reason', 'tool_name'))
        if (state not in ('building', 'shipped', 'refused') or not isinstance(reason, str)
                or (state == 'refused' and not reason.strip())
                or (tool is not None and (not isinstance(tool, str) or not tool.strip()))
                or (state == 'shipped' and tool is None)):
            return dict(_unknown('dispositions_invalid:' + event_id[:100]), as_of=now)
    try:
        with V._ro(office_db) as conn:
            events = conn.execute(
                '''SELECT e.event_id,r.role,e.corrected_at,e.text,e.refs_json
                   FROM office_v2_events e LEFT JOIN office_v2_roster r ON r.actor_id=e.actor_id
                   WHERE e.kind='request' AND e.corrected_at BETWEEN 0 AND ?
                   ORDER BY e.seq DESC LIMIT ?''',
                (now, TOOL_REQUEST_LIMIT + 1),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return dict(_unknown('requests_unavailable'), as_of=now)
    items = []
    for event_id, role, at, text, refs_json in events[:TOOL_REQUEST_LIMIT]:
        refs = V._refs(refs_json)
        disposition = manifest.get(event_id, {})
        items.append(dict(id=event_id, role=role, at=at, text=V._title(text, 2000), kind=V._title(refs.get('kind'), 64),
                          why=V._title(refs.get('why'), 500), state=disposition.get('state', 'new'),
                          reason=V._title(disposition.get('reason'), 500), tool_name=V._title(disposition.get('tool_name'), 100) or None))
    return dict(state='known', as_of=now, dispositions=dispositions, limited=len(events) > TOOL_REQUEST_LIMIT, items=items)



def routes(cfg, dbs):
    """(gets, posts): gets maps a path to fn(query, now) -> doc; posts maps a path to (exact body keys, fn(body, now) -> doc). A ValueError from a function is a 400 to the caller."""
    ledgers = cfg.get('ledgers') or ()
    names = TokenNames(cfg.get('names_db'), local_names(dbs['j7'], dbs['narrative']), start=cfg.get('names_lookup', True)) if cfg.get('names_db') else None

    def halt(body, now):
        if not isinstance(body['book_id'], str) or type(body['halted']) is not bool or not isinstance(body['reason'], str):
            raise ValueError('halt_body')
        return halt_book(dbs['markets_ledger'], body['book_id'], body['halted'], body['reason'], now=now)

    def note(body, now):
        if not isinstance(body['to_role'], str) or not isinstance(body['text'], str):
            raise ValueError('say_body')
        return say(dbs['markets_ledger'], cfg['office_db'], body['to_role'], body['text'], now=now)

    bind_host = cfg.get('host')
    try:
        internal = ipaddress.ip_address(bind_host).is_loopback
    except ValueError:
        internal = bind_host == 'localhost'
    from sniper_office.services.replay_reports import active_epoch
    from sniper_office.desk import proof, seals

    seal_store = dbs.get('seals') or seals.config_path(cfg, ledgers[0] if ledgers else cfg['office_db'])

    def omo_book_read(query, now):
        from sniper_office.services import omo_book
        if not internal:
            return omo_book.unknown(now, 'operator_view_only')
        limit = int(query.get('limit', ['20'])[0])
        return omo_book.read(ledgers[0] if ledgers else None, now, limit)

    def omo_misses_read(query, now):
        from sniper_office.services import omo_misses
        empty = dict(book_id='omo-1', misses=[], next_before_id=None)
        if not internal:
            return dict(state='unknown', reason='operator_view_only', **empty)
        try:
            limit = query.get('limit', ['20'])
            before = query.get('before_id', [None])
            if len(limit) != 1 or len(before) != 1:
                raise ValueError
            limit = int(limit[0])
            before = int(before[0]) if before[0] is not None else None
            if not 1 <= limit <= 50 or (before is not None and not 0 < before < 2**63):
                raise ValueError
        except (ValueError, TypeError, IndexError):
            return dict(state='unknown', reason='paging_invalid', **empty)
        path = dbs.get('omo_pipeline') or cfg.get('omo_pipeline_db') or str(Path(cfg['office_db']).with_name('omo_pipeline.db'))
        try:
            return omo_misses.recent(path, limit=limit, before_id=before)
        except (OSError, sqlite3.Error, ValueError) as exc:
            return dict(state='unknown', reason='pipeline_unreadable:' + type(exc).__name__, **empty)

    def decision_proof(query, now):
        if not internal:
            return dict(state='unknown', reason='operator_view_only', rows=[], next_before=None)
        before = query.get('before', [None])[0]
        limit = query.get('limit', ['20'])[0]
        book = query.get('book_id', ['omo-1'])[0]
        return proof.page(seal_store, cfg['office_db'], ledgers,
                          before=int(before) if before is not None else None, limit=int(limit),
                          book_id=None if book == 'all' else book)

    def omo_cycles_read(query, now):
        """The omo pipeline's newest cycles (sniper_office.services.omo_pipeline.recent), paged by before_id. book_id omo-1 is always named, so the
        floor keeps the book after the Hermes seat retires; an absent or failing pipeline reads unknown."""
        empty = dict(book_id='omo-1', cycles=[], next_before_id=None)
        try:
            limit = int(query['limit'][0]) if 'limit' in query else 10
            before = query.get('before_id')
            if not 1 <= limit <= 50 or (before and (len(before) != 1 or not before[0].isdigit())):
                raise ValueError
            before = int(before[0]) if before else None
        except (ValueError, TypeError, IndexError):
            return dict(state='unknown', reason='paging_invalid', **empty)
        unit = (unit_states(units=(OMO_UNIT,)) or {}).get(OMO_UNIT, {})
        idle_limit, runtime_limit = _omo_limits(cfg)
        try:
            from sniper_office.services import omo_pipeline as OP
        except ImportError:
            return dict(state='unknown', reason='pipeline_not_installed', **empty,
                        pipeline=_omo_pipeline_view(unit, None, now, idle_limit, runtime_limit))
        path = dbs.get('omo_pipeline') or cfg.get('omo_pipeline_db') or str(Path(cfg['office_db']).with_name('omo_pipeline.db'))
        try:
            doc = OP.recent(path, limit=limit, before_id=before)
            cycles = doc['cycles']
            if not isinstance(cycles, list) or any(not isinstance(row, dict) or type(row.get('id')) is not int for row in cycles):
                raise ValueError('invalid_cycle_row')
            current = OP.recent(path, limit=1) if before is not None else doc
            last_rows = current.get('cycles') or []
            latest = (last_rows[0] if last_rows else {}) if current.get('state') == 'known' else None
            if latest is not None and not isinstance(latest, dict):
                latest = None
        except Exception as exc:     # the floor's read must not fail over the pipeline store
            return dict(state='unknown', reason='pipeline_unreadable:' + type(exc).__name__, **empty,
                        pipeline=_omo_pipeline_view(unit, None, now, idle_limit, runtime_limit))
        doc['pipeline'] = _omo_pipeline_view(unit, latest, now, idle_limit, runtime_limit)
        doc['today'] = omo_day_totals(OP, path, now)
        if before is None and doc.get('state') == 'known':
            doc['latest_completed'], doc['latest_completed_normal'] = omo_latest_completed(OP, path, doc)
        doc['cycles'] = [_omo_cycle_view(row, unit, now, runtime_limit) for row in cycles]
        return doc

    def omo_latest_completed(OP, path, page):
        latest = None
        try:
            for index in range(21):
                if index:
                    page = OP.recent(path, limit=50, before_id=page['next_before_id'])
                if page.get('state') != 'known':
                    break
                for cycle in page.get('cycles') or []:
                    if cycle.get('state') != 'completed':
                        continue
                    latest = latest or cycle
                    triggers = cycle.get('triggers') or []
                    if not triggers or triggers[0].get('kind') != 'stalk':
                        return latest, cycle
                if page.get('next_before_id') is None:
                    break
        except Exception:
            pass
        return latest, None

    def omo_day_totals(OP, path, now):
        """This UTC day's cycles, queued orders and model cost, paged through recent() so the badge does not stop at the page cap. Cost is partial
        when a completed cycle has no recorded cost; the day is partial when the 20-page bound cut it."""
        day = now - now % 86400
        cycles = queued = 0
        cost, missing, before, pages = 0.0, False, None, 0
        try:
            while pages < 20:
                page = OP.recent(path, limit=50, before_id=before)
                pages += 1
                if page.get('state') != 'known':
                    return dict(state='unknown', reason=page.get('reason'), day_start=day)
                rows = page.get('cycles') or []
                for c in rows:
                    if (c.get('at') or 0) < day:
                        return dict(state='known', day_start=day, cycles=cycles, orders_queued=queued, cost_usd=round(cost, 6), cost_state='partial' if missing else 'known')
                    cycles += 1
                    queued += sum(1 for o in c.get('orders') or [] if o.get('state') == 'queued')
                    if isinstance(c.get('cost_usd'), (int, float)):
                        cost += c['cost_usd']
                    elif c.get('state') == 'completed':
                        missing = True
                before = page.get('next_before_id')
                if before is None:
                    break
            cut = before is not None
        except Exception as exc:
            return dict(state='unknown', reason='pipeline_unreadable:' + type(exc).__name__, day_start=day)
        return dict(state='partial' if cut else 'known', day_start=day, cycles=cycles, orders_queued=queued, cost_usd=round(cost, 6), cost_state='partial' if missing else 'known')

    def position_series_read(query, now):
        """One open or closed position's chart series: pos_<id> is a lane position (markets ledger), any other id a paper order (the paper ledgers). Read-only."""
        ids = query.get('pos_id') or []
        if len(ids) != 1 or not isinstance(ids[0], str) or not re.fullmatch(r'[A-Za-z0-9_]{1,80}', ids[0]):
            return dict(state='unknown', reason='pos_id_invalid')
        pid = ids[0]
        try:
            tf = int(query['tf'][0]) if 'tf' in query else 300
            before = int(query['before_s'][0]) if 'before_s' in query else None
        except (ValueError, TypeError, IndexError):
            return dict(state='unknown', reason='tf_invalid')
        if not pid.startswith('pos_'):
            from sniper_office.desk import position_series as DPS
            return DPS.coin(ledgers, pid, now=now, tf=tf)
        from sniper_office.markets import books as MB, common as MC, position_series as PS
        led_path, feed_path = dbs.get('markets_ledger'), dbs.get('markets')
        if not (led_path and Path(led_path).is_file()):
            return dict(state='unknown', reason='markets_ledger_missing')
        if not (feed_path and Path(feed_path).is_file()):
            return dict(state='unknown', reason='markets_db_missing')
        with closing(MC.ro(led_path)) as led, closing(MC.ro(feed_path)) as feed:
            return PS.lane(feed, led, pid, now=now, pol=MB.policy(), tf=tf, before_s=before)     # the same default policy the markets read values with

    def decisions_read(query, now):
        """Coin-desk decisions by ticket and the J7 copy stream joined to them (sniper_office.desk.decisions), read-only."""
        from sniper_office.desk import decisions as DC
        if query.get('pos_id'):     # one lane position's receipt: the rule signal that fired it, its rails and its close
            from sniper_office.markets import common as MC, floor_board as FB
            path = dbs.get('markets_ledger')
            if not (path and Path(path).is_file()):
                return dict(state='unknown', reason='markets_ledger_missing')
            feed_path = dbs.get('markets')
            with closing(MC.ro(path)) as led, (closing(MC.ro(feed_path)) if feed_path and Path(feed_path).is_file() else nullcontext()) as feed:
                return FB.receipt(led, query['pos_id'][0], feed=feed)
        try:
            with closing(sqlite3.connect(Path(cfg['office_db']).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
                roles = dict(conn.execute('SELECT actor_id,role FROM office_v2_roster'))
        except sqlite3.Error:
            roles = {}
        from sniper_office.services import story_windows as SW
        doc = DC.page(office_db=cfg['office_db'], ledgers=ledgers, seals_path=str(seal_store), j7_db=dbs.get('j7'), now=now, roles=roles,
                      desk_db=dbs.get('desk') or str(Path(cfg['office_db']).with_name('desk.db')))
        doc['stories'] = SW.windows(dbs.get('narrative'), now=now)
        return doc

    gets = {'/api/office/tool-requests': lambda q, now: tool_requests(cfg['office_db'], now=now),
            '/api/office/proof': decision_proof,
            '/api/office/decisions': decisions_read,
            '/api/office/position_series': position_series_read,
            '/api/office/omo-cycles': omo_cycles_read,
            '/api/office/omo-book': omo_book_read,
            '/api/office/omo-misses': omo_misses_read,
            '/api/office/markets': lambda q, now: markets(dbs['markets'], dbs['markets_ledger'], now=now, internal=internal,
                                                        epoch=active_epoch(cfg['office_db'])),
            '/api/office/live': lambda q, now: live(cfg['office_db'], dbs['j7'], ledgers, now=now, since=_since(q)),
            '/api/office/services': lambda q, now: services(cfg['office_db'], dbs['j7'], now=now, guard_file=cfg.get('guard_file'), creator_dir=cfg.get('creator_dir'), clock_file=cfg.get('clock_file')),
            '/api/office/token-names': lambda q, now: dict(names=names.lookup(parse_ids(q.get('ids', [''])[0]), now) if names else {}, lookup=names is not None)}
    return gets, {'/api/markets/halt': ({'book_id', 'halted', 'reason'}, halt), '/api/markets/say': ({'to_role', 'text'}, note)}


def newsroom_extra(doc):
    """The newsroom read's floor additions (ui.apply_newsroom_extra): omo's fomo heat and shortlist card, from the workspace text already in the doc. No network."""
    from sniper_office.desk import omo_card
    omo_card.decorate(doc)
