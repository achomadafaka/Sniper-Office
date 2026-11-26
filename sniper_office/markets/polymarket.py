"""Polymarket feed host process: public Gamma (markets) and CLOB (order books) read APIs, no keys. `python3 -m sniper_office.markets.polymarket --config pm.json [--once]`.
Each tick: the most traded open binary markets and the YES and NO book of each, plus every market and token an open paper position holds (read from the ledger) so marks and resolution never lapse.
A book is stored with its best bid, best ask and the size at each, our fetch time and source. A crossed, empty or mismatched book is not stored. Universe filters follow the source desk's catalog (volume, spread, days to end).
Fee: the market's own `feeSchedule` when Gamma sends one, else `pm_fee_rate` from the config (default 0.05), with `fee_source` saying which. The fee per share is rate * p * (1 - p)."""
import json
import time
import urllib.parse
from datetime import datetime, timezone

from . import common as C, router as R, sports as SP

GAMMA = 'https://gamma-api.polymarket.com/markets'
EVENTS = 'https://gamma-api.polymarket.com/events'
BOOKS = 'https://clob.polymarket.com/books'
XTRACKER = 'https://xtracker.polymarket.com/api/'
SPORTS_TAGS = ('nfl', 'soccer', 'nba')
DEFAULTS = dict(top_n=40, min_volume24h=2000.0, max_spread=0.06, min_days_to_end=0.125, pm_fee_rate=0.05, gap_s=0.35, retention_days=7, interval_s=60, pages=1,
                event_tags=SPORTS_TAGS, tag_pages=8, tag_top_n=120, sports_top_n=60, tag_min_volume24h=100.0, trackers=(), tracker_history_days=60, tracker_every_s=300)


def _end(text):
    try:
        return datetime.fromisoformat(str(text).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, list) else None


def parse_market(m, cfg, now):
    """A mk_pm_markets row (dict) for a binary Yes/No market with an order book, else None. Missing fields stay None."""
    if not isinstance(m, dict) or not m.get('conditionId') or not m.get('question'):
        return None
    tokens, outcomes, prices = _list(m.get('clobTokenIds')), _list(m.get('outcomes')), _list(m.get('outcomePrices'))
    if not tokens or len(tokens) != 2 or not outcomes or len(outcomes) != 2:
        return None
    labels = [str(o).strip() for o in outcomes]
    matchup = None
    if [o.lower() for o in labels] != ['yes', 'no']:
        # Team-labeled NFL and NBA moneylines use the first team as the YES slot.
        start = _end(m.get('gameStartTime'))
        if not (str(m.get('slug') or '').startswith(('nfl-', 'nba-')) and m.get('sportsMarketType') == 'moneyline'
                and start and all(SP.team_key(o) for o in labels) and SP.team_key(labels[0]) != SP.team_key(labels[1])):
            return None
        matchup = (start, *labels)
    sched = m.get('feeSchedule') if isinstance(m.get('feeSchedule'), dict) else {}
    rate, exp = C.num(sched.get('rate')), C.num(sched.get('exponent'))
    from_market = rate is not None
    closed = bool(m.get('closed'))
    p0 = C.num(prices[0]) if prices else None
    return dict(condition_id=m['conditionId'], question=str(m['question'])[:300], slug=m.get('slug'), end_ts=_end(m.get('endDate')), yes_token=str(tokens[0]), no_token=str(tokens[1]),
                fee_rate=rate if from_market else cfg['pm_fee_rate'], fee_exp=exp if from_market and exp is not None else 1.0, fee_source='gamma_feeSchedule' if from_market else 'config_default',
                volume24h=C.num(m.get('volume24hr')), liquidity=C.num(m.get('liquidityNum')), closed=1 if closed else 0,
                accepting=1 if m.get('acceptingOrders', m.get('active')) and m.get('enableOrderBook', True) and not closed else 0, resolved_yes=p0 if closed and p0 in (0.0, 1.0) else None,
                rules=str(m.get('description') or '')[:32768], matchup=matchup, bid=C.num(m.get('bestBid')), ask=C.num(m.get('bestAsk')))


def parse_book(doc, token):
    """(bid, bid_size, ask, ask_size) from a CLOB book of `token`, or None when the book is not usable (wrong token, empty side, crossed)."""
    if not isinstance(doc, dict) or str(doc.get('asset_id')) != str(token):
        return None
    def best(side, pick):
        rows = [(C.num(r.get('price')), C.num(r.get('size'))) for r in doc.get(side) or () if isinstance(r, dict)]
        rows = [r for r in rows if r[0] is not None and r[1] is not None and r[1] > 0 and 0 < r[0] < 1]
        return pick(rows) if rows else (None, None)
    bid, ask = best('bids', lambda r: max(r)), best('asks', lambda r: min(r))
    if bid[0] is None or ask[0] is None or bid[0] >= ask[0]:
        return None
    return bid[0], bid[1], ask[0], ask[1]


def _store_market(feed, row, now):
    cols = ('condition_id', 'question', 'slug', 'end_ts', 'yes_token', 'no_token', 'fee_rate', 'fee_exp', 'fee_source', 'volume24h', 'liquidity', 'closed', 'accepting', 'resolved_yes', 'rules')
    routes = R.classify(dict(source='pm', title=row['question']))['rooms']
    room = 'sports' if row['matchup'] or SP.WIN.fullmatch(row['question']) or SP.DRAW.fullmatch(row['question']) else max(routes, key=lambda r: routes[r]['score'])
    feed.execute('INSERT OR REPLACE INTO mk_pm_markets(%s,room,source,fetched_at) VALUES(%s)' % (','.join(cols), ','.join('?' * (len(cols) + 3))),
                 [row[c] for c in cols] + [room, 'gamma:markets', now])
    if row['matchup']:
        feed.execute('INSERT OR REPLACE INTO mk_pm_matchups VALUES(?,?,?,?)', (row['condition_id'], *row['matchup']))


def _tag_page(url, tag, offset, kind):
    """Size diagnostics stay in the feed's service journal."""
    try:
        raw = C.FETCH(url, None)
    except C.BodyTooLarge as exc:
        print(f'polymarket tag={tag} route={kind} offset={offset} bytes_read={exc.bytes_read} '
              f'content_length={exc.content_length} body_too_large', flush=True)
        raise
    print(f'polymarket tag={tag} route={kind} offset={offset} bytes={len(raw)}', flush=True)
    payload = json.loads(raw)
    if not isinstance(payload, list):
        raise ValueError('tag_page_not_list')
    return payload


def _tagged(cfg, now, feed, have):
    """Sports markets use flat pages. Rule-driven tags retain the bounded event route."""
    rows, sports, errors = {}, {}, []
    succeeded = set()
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for tag in cfg['event_tags']:
        is_sports = tag in SPORTS_TAGS
        selected = sports if is_sports else rows
        params = dict(closed='false', end_date_min=stamp,
                      order='endDate' if is_sports else 'volume24hr', ascending='true' if is_sports else 'false')
        if is_sports:
            try:
                tag_doc = C.get_json('https://gamma-api.polymarket.com/tags/slug/' + urllib.parse.quote(tag, safe=''))
                params['tag_id'] = int(tag_doc['id'])
            except Exception as exc:
                errors.append(f'{tag}:lookup:{type(exc).__name__}')
                continue
            if tag != 'soccer':
                params['sports_market_types'] = 'moneyline'
            endpoint, kind, limit = GAMMA, 'markets', 16
        else:
            params = dict(tag_slug=tag, **params)
            endpoint, kind, limit = EVENTS, 'events', 4
        for i in range(max(1, int(cfg['tag_pages']))):
            offset = limit*i
            try:
                page = _tag_page(endpoint + '?' + urllib.parse.urlencode(dict(params, limit=limit, offset=offset)), tag, offset, kind)
            except Exception as exc:
                errors.append(f'{tag}:{offset}:{type(exc).__name__}:{str(exc)[:50]}')
                break
            succeeded.add(tag)
            markets = page if is_sports else (m for event in page if isinstance(event, dict) for m in (event.get('markets') or ()))
            for m in markets:
                row = parse_market(m, cfg, now)
                if not row or row['condition_id'] in have or not row['accepting'] or not row['end_ts'] or row['end_ts'] <= now:
                    continue
                if is_sports:
                    if not (row['matchup'] or SP.WIN.fullmatch(row['question']) or SP.DRAW.fullmatch(row['question'])):
                        continue
                elif (row['volume24h'] or 0) < cfg['tag_min_volume24h'] or row['ask'] is None or not 0.03 <= row['ask'] <= 0.97:
                    continue
                selected[row['condition_id']] = row
            if len(page) < limit:
                break
    if cfg['event_tags']:
        detail = f'tags_ok={len(succeeded)}/{len(cfg["event_tags"])}'
        if errors:
            detail += ' partial=' + ','.join(errors)
        C.status(feed, 'polymarket_tags', bool(succeeded), detail, now)
    tagged = sorted(rows.values(), key=lambda r: -(r['volume24h'] or 0))[:int(cfg['tag_top_n'])]
    used = {r['condition_id'] for r in tagged}
    fixtures = sorted((r for cid, r in sports.items() if cid not in used), key=lambda r: r['end_ts'])
    return tagged + fixtures[:int(cfg['sports_top_n'])]


def _trackers(cfg, now, feed):
    """Post-count windows from Polymarket's own tracker (the resolution source of the post-count markets): running total, pace and hourly counts.
    Active windows refresh every tick; a closed window is stored once with its final count, for base rates."""
    for handle in cfg['trackers']:
        try:
            for t in C.get_json(XTRACKER + 'users/%s/trackings' % urllib.parse.quote(handle)).get('data') or ():
                end = _end(t.get('endDate')) or 0
                if not t.get('isActive') and (end < now - 86400 * cfg['tracker_history_days'] or feed.execute('SELECT 1 FROM mk_pm_trackers WHERE tracking_id=? AND active=0', (t['id'],)).fetchone()):
                    continue
                if t.get('isActive') and feed.execute('SELECT 1 FROM mk_pm_trackers WHERE tracking_id=? AND active=1 AND fetched_at>?', (t['id'], now - cfg['tracker_every_s'])).fetchone():
                    continue
                st = (C.get_json(XTRACKER + 'trackings/%s?includeStats=true' % urllib.parse.quote(t['id'])).get('data') or {}).get('stats') or {}
                hourly = [[d.get('date'), d.get('count')] for d in st.get('daily') or () if isinstance(d, dict)]
                feed.execute('INSERT OR REPLACE INTO mk_pm_trackers VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (t['id'], handle, str(t.get('title'))[:200], _end(t.get('startDate')), end, 1 if t.get('isActive') else 0,
                             C.num(st.get('total')), C.num(st.get('pace')), json.dumps(hourly), str(t.get('marketLink') or '')[:300], 'xtracker', now))
        except Exception as exc:
            C.status(feed, 'polymarket_trackers', False, '%s %s: %s' % (handle, type(exc).__name__, str(exc)[:100]), now)


def _held(cfg):
    """(condition ids, token ids) of open paper positions, from the ledger when the config names one."""
    if not cfg.get('ledger_db'):
        return [], []
    try:
        led = C.ro(cfg['ledger_db'])
        rows = led.execute("SELECT instrument,meta_json FROM bk_positions WHERE lane='polymarket' AND status='open'").fetchall()
        led.close()
    except Exception:
        return [], []
    return [json.loads(r[1] or '{}').get('condition_id') for r in rows if r[1]], [r[0] for r in rows]


def tick(cfg, now, sleep=time.sleep):
    cfg = {**DEFAULTS, **cfg}
    feed = C.connect(cfg['markets_db'], C.FEED_SCHEMA)
    markets, held_c, held_t = {}, *_held(cfg)
    try:
        pages = [C.get_json('%s?%s' % (GAMMA, urllib.parse.urlencode(dict(active='true', closed='false', order='volume24hr', ascending='false', limit=100, offset=100 * i))))
                 for i in range(max(1, int(cfg['pages'])))]
        for m in (m for page in pages if isinstance(page, list) for m in page):
            row = parse_market(m, cfg, now)
            if row and (row['volume24h'] or 0) >= cfg['min_volume24h'] and row['accepting'] and row['end_ts'] and (row['end_ts'] - now) / 86400 >= cfg['min_days_to_end'] \
                    and (row['ask'] is None or row['bid'] is None or row['ask'] - row['bid'] <= cfg['max_spread']):
                markets[row['condition_id']] = row
    except Exception as exc:
        C.status(feed, 'polymarket', False, 'gamma %s: %s' % (type(exc).__name__, str(exc)[:120]), now)
        raise
    ranked = list(markets.values())[:cfg['top_n']]
    ranked += _tagged(cfg, now, feed, {r['condition_id'] for r in ranked})
    _trackers(cfg, now, feed)
    held_c = [c for c in dict.fromkeys(held_c) if c]
    if held_c:        # held markets by condition id, open and closed (Gamma hides closed ones unless asked): their closed flag and resolution price
        for extra in ('', 'closed=true&'):
            try:
                page = C.get_json('%s?%s%s' % (GAMMA, extra, '&'.join('condition_ids=' + urllib.parse.quote(c) for c in held_c[:50])))
                for m in page if isinstance(page, list) else ():
                    row = parse_market(m, cfg, now)
                    if row:
                        ranked.append(row)
            except Exception as exc:
                C.status(feed, 'polymarket_held', False, '%s: %s' % (type(exc).__name__, str(exc)[:120]), now)
    n_books = n_bad = 0
    tokens = []
    for row in ranked:
        _store_market(feed, row, now)
        tokens += [(row['condition_id'], row['yes_token']), (row['condition_id'], row['no_token'])]
    tokens += [(None, t) for t in held_t if t not in {t2 for _, t2 in tokens}]
    books = {}
    for i in range(0, len(tokens), 100):         # one POST per 100 books: through the tunnel a single book read costs ~0.8 s, a batch of 100 ~1 s
        try:
            got = C.get_json(BOOKS, [dict(token_id=t) for _, t in tokens[i:i + 100]])
            books.update((str(b.get('asset_id')), b) for b in got if isinstance(b, dict))
        except Exception:
            pass
        sleep(cfg['gap_s'])
    for cid, token in tokens:
        q = parse_book(books.get(str(token)), token)
        if q is None:
            n_bad += 1
            continue
        feed.execute('INSERT INTO mk_pm_quotes(token_id,condition_id,bid,bid_size,ask,ask_size,source,fetched_at) VALUES(?,?,?,?,?,?,?,?)', (token, cid, *q, 'clob:book', now))
        n_books += 1
    feed.execute('DELETE FROM mk_pm_quotes WHERE fetched_at<?', (now - 86400 * cfg['retention_days'],))
    feed.execute('DELETE FROM mk_pm_matchups WHERE start_ts<?', (now - 86400 * cfg['retention_days'],))
    detail = 'markets=%d books_ok=%d books_unusable=%d held_markets=%d' % (len(ranked), n_books, n_bad, len(held_c))
    C.status(feed, 'polymarket', n_books > 0, detail, now)
    return detail


def main(argv=None):
    return C.main_loop('markets-polymarket', tick, argv, 60.0)


if __name__ == '__main__':
    raise SystemExit(main())
