"""Internal, read-only Gemini Predictions moneyline catalog. No account or order API."""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import json
import re
import time
from urllib.parse import urlencode

from . import common as C

EVENTS = 'https://api.gemini.com/v1/prediction-markets/events'
LEAGUES = {'EPL': 'soccer/eng.1', 'LALIGA': 'soccer/esp.1', 'UCL': 'soccer/uefa.champions',
           'NFL': 'football/nfl', 'NBA': 'basketball/nba'}
TICKER = re.compile(r'(?:GEMI-)?([A-Z]+)-(\d{10})-([A-Z0-9]{2,5})-([A-Z0-9]{2,5})-M')
GAP_S = 10
MAX_AGE_S = 120
MAX_PAIR_SKEW_S = 30
FEE_START = '2026-03-18'
FEE_RATE = Decimal('0.07')
DEFAULTS = dict(sports=['soccer', 'american_football', 'basketball'], page_size=50, football_page_size=8, max_pages=12, interval_s=20)


def fee(ask):
    """One contract at the published taker rate, rounded up to a whole cent."""
    p = Decimal(str(round(ask, 8)))
    return float((FEE_RATE * p * (1-p)).quantize(Decimal('.01'), rounding=ROUND_CEILING))


def _quote(contract, event_id, label):
    symbol = 'GEMI-' + event_id.removeprefix('GEMI-') + '-' + label
    if contract.get('instrumentSymbol') != symbol or contract.get('marketState') != 'open' or contract.get('status') != 'active':
        return None
    prices = contract.get('prices') or {}
    bid, ask = C.num(prices.get('bestBid')), C.num(prices.get('bestAsk'))
    no_ask = C.num((prices.get('buy') or {}).get('no'))
    if bid is None or ask is None or not 0 < bid <= ask < 1:
        return None
    # The explicit complementary quote must agree with the published YES bid.
    if no_ask is not None and (not 0 < no_ask < 1 or abs(no_ask + bid - 1) > 1e-8):
        no_ask = None
    return dict(symbol=symbol, name=contract.get('label') or label, bid=bid, ask=ask, no_ask=no_ask,
                fee_known=str(contract.get('createdAt') or '')[:10] >= FEE_START,
                rules_url=contract.get('termsAndConditionsUrl'))


def _event(row, fetched_at):
    ticker = row.get('ticker') or ''
    match = TICKER.fullmatch(ticker)
    if not match or row.get('status') != 'active':
        return None
    league, stamp, away, home = match.groups()
    if league not in LEAGUES or away == home:
        return None
    league = LEAGUES[league]
    soccer = league.startswith('soccer/')
    meta = row.get('sportsMarket') or {}
    if meta.get('type') != 'moneyline' or meta.get('subject') != 'contest' or (
        (meta.get('scope') or {}).get('type') != ('regulation' if soccer else 'full_contest')
    ):
        return None
    try:
        start = datetime.strptime(stamp, '%y%m%d%H%M').replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    if start <= fetched_at:
        return None
    codes = {away: 'away', home: 'home'}
    if soccer:
        codes['D'] = 'draw'
    teams, quotes = {}, {}
    for c in row.get('contracts') or ():
        if not isinstance(c, dict) or (code := c.get('ticker')) not in codes:
            continue
        side = codes[code]
        teams[side] = c.get('label') or code
        if q := _quote(c, ticker, code):
            quotes[side] = q
    if not {'home', 'away'} <= teams.keys():
        return None
    return dict(game_id=ticker, league=league, start_ts=start, home=teams['home'], away=teams['away'],
                home_code=home, away_code=away, quotes=quotes, fetched_at=fetched_at)


def tick(cfg, now, *, sleep=time.sleep, clock=time.monotonic):
    cfg = {**DEFAULTS, **cfg}
    if float(cfg['interval_s']) < GAP_S:
        raise ValueError('gemini_poll_gap_under_10_seconds')
    started = clock()
    first, count, errors = True, 0, []
    with closing(C.connect(cfg['markets_db'], C.FEED_SCHEMA)) as feed:
        for sport in cfg['sports']:
            stored = set()
            limit = min(int(cfg['page_size']), int(cfg['football_page_size'])) if sport == 'american_football' else int(cfg['page_size'])
            for page in range(int(cfg['max_pages'])):
                if not first:
                    sleep(GAP_S)
                first = False
                offset = page * limit
                url = EVENTS + '?' + urlencode(dict(status='active', category='Sports', sport=sport,
                                                    sports_market_type='moneyline', sports_market_subject='contest',
                                                    sports_market_scope='regulation' if sport == 'soccer' else 'full_contest',
                                                    limit=limit, offset=offset))
                try:
                    doc = C.get_json(url)
                    rows = doc['data']
                    if not isinstance(rows, list):
                        raise ValueError('data_not_list')
                except Exception as exc:
                    errors.append(f'{sport}:{offset}:{type(exc).__name__}:{str(exc)[:60]}')
                    break
                fetched_at = now + clock() - started
                with C.txn(feed):
                    for row in rows:
                        if isinstance(row, dict) and (event := _event(row, fetched_at)):
                            stored.add(event['game_id'])
                            feed.execute('INSERT OR REPLACE INTO mk_gemini_sports VALUES(?,?,?,?)',
                                         (event['game_id'], sport, fetched_at, json.dumps(event)))
                total = (doc.get('pagination') or {}).get('total')
                if len(rows) < limit or (isinstance(total, int) and offset + limit >= total):
                    with C.txn(feed):
                        for (ticker,) in feed.execute('SELECT ticker FROM mk_gemini_sports WHERE sport=?', (sport,)).fetchall():
                            if ticker not in stored:
                                feed.execute('DELETE FROM mk_gemini_sports WHERE ticker=?', (ticker,))
                    break
            else:
                errors.append(sport + ' page_limit')
            count += len(stored)
        feed.execute('DELETE FROM mk_gemini_sports WHERE fetched_at<?', (now - 3600,))
        detail = 'games=%d%s' % (count, ' partial=' + ','.join(errors) if errors else '')
        C.status(feed, 'gemini_sports', not errors, detail, now + clock() - started)
    return detail


def games(feed, now):
    if not feed.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mk_gemini_sports'").fetchone():
        return []
    events = (json.loads(r[0]) for r in feed.execute('SELECT payload FROM mk_gemini_sports WHERE fetched_at BETWEEN ? AND ?', (now-MAX_AGE_S, now)))
    return [g for g in events if g['start_ts'] > now]


def reference(event):
    """Normalize a complete, sufficiently tight outcome set. Never fill a missing leg."""
    quotes = event['quotes']
    expected = {'home', 'away', 'draw'} if event['league'].startswith('soccer/') else {'home', 'away'}
    if quotes.keys() != expected or any(q['ask']-q['bid'] > .06 + 1e-8 for q in quotes.values()):
        return None
    mids = {side: (q['bid']+q['ask'])/2 for side, q in quotes.items()}
    total = sum(mids.values())
    return {side: p/total for side, p in mids.items()} if .95 <= total <= 1.05 else None


def main(argv=None):
    return C.main_loop('markets-gemini-sports', tick, argv, DEFAULTS['interval_s'])


if __name__ == '__main__':
    raise SystemExit(main())
