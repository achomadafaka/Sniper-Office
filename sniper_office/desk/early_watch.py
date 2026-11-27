"""Bounded Solana discovery rechecks for otherwise passing low-cap tickets."""
from datetime import datetime, timezone

from . import cluster_watch as CW
from . import feed as F
from . import gt_shared as GS

RECHECK_S = 30
MAX_AGE_S = 3600
MIN_AGE_S = 300
WINDOW_S = 300
MIN_CAP_USD = 10_000
MAX_CAP_USD = 50_000_000
MIN_BUYERS = 20
MIN_BUY_USD = 3000
MAX_TRADE_ROWS = 300
MAX_WATCH = 64
PER_CYCLE = 4
SCHEMA = """
CREATE TABLE IF NOT EXISTS early_watch (
    ticket_id TEXT PRIMARY KEY, mint TEXT NOT NULL, pool TEXT NOT NULL, created_at REAL NOT NULL,
    next_at REAL NOT NULL, first_cap_at REAL, first_cap_usd REAL
)
"""


def qualifies_initial(checks, cfg, now, created):
    cap = checks['mcap'].get('mcap_usd')
    top10 = checks['holders'].get('top10_pct')
    if not (F.finite(cap) and 0 < cap < 5000 and F.finite(created)
            and 0 <= now - created / 1000 < MAX_AGE_S and F.finite(top10) and top10 <= 50):
        return False
    return F.verdict(dict(checks, mcap=dict(status='pass')), cfg)[0] == 'PASS'


def flow(rows, mint, now, *, shared=()):
    """Compute from an exact, covered trade list; known shared buyers count together."""
    if not isinstance(rows, list) or len(rows) > MAX_TRADE_ROWS:
        return None
    covered = len(rows) < MAX_TRADE_ROWS
    buyers, ids = set(), set()
    buys = sells = 0
    buy_usd = sell_usd = 0.
    for row in rows:
        try:
            a = row['attributes']
            at = datetime.fromisoformat(a['block_timestamp'].replace('Z', '+00:00')).timestamp()
            rid = row['id']
            if not isinstance(rid, str) or not rid or rid in ids or at > now:
                return None
            ids.add(rid)
            if at < now - WINDOW_S:
                covered = True
                continue
            kind = a['kind']
            usd = F.num(a.get('volume_in_usd'))
            wallet = a.get('tx_from_address')
            asset = a.get('to_token_address') if kind == 'buy' else a.get('from_token_address')
            if (kind not in ('buy', 'sell') or asset != mint or usd is None or usd <= 0
                    or a.get('is_anomalous') or (kind == 'buy' and CW.RC._decode(wallet) is None)):
                return None
            if kind == 'buy':
                buys += 1
                buy_usd += usd
                buyers.add(wallet)
            else:
                sells += 1
                sell_usd += usd
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            return None
    if not covered:
        return None
    clustered = len(buyers.intersection(shared))
    distinct = len(buyers) - max(0, clustered - 1)
    return dict(qualified=distinct >= MIN_BUYERS and buys >= 2 * sells and buy_usd >= MIN_BUY_USD and buy_usd > sell_usd,
                buyers=len(buyers), adjusted_buyers=distinct, known_shared_buyers=clustered, buys=buys, sells=sells,
                buy_usd=buy_usd, sell_usd=sell_usd, net_buy_usd=buy_usd - sell_usd,
                funding_scope='known_shared_cluster_collapsed; other buyers not proven independent')


class EarlyWatch:
    def __init__(self, feed):
        self.feed, self.db = feed, feed.db
        self.path = CW.config_path(feed.cfg, feed.cfg['desk_db'])
        self.exit_depth = feed.cfg.get('early_watch_exit_depth_usd_min', 15_000.)
        self.bundle_ceiling = feed.cfg.get('early_watch_bundle_pct_max', 25.)
        self.db.execute(SCHEMA)

    def risk(self, mint, pool, now):
        seen = CW.report(self.path, mint, pool, now)
        bundled = seen.get('bundled_pct')
        hit = bool(seen.get('blacklist_hits') or seen.get('observed_drain_at')
                   or (F.finite(bundled) and bundled > self.bundle_ceiling))
        return seen, hit

    def add(self, ticket, created_at, now):
        if now - created_at >= MAX_AGE_S:
            return 'early_watch:expired'
        self.db.execute('DELETE FROM early_watch WHERE created_at<=?', (now - MAX_AGE_S,))
        if self.db.execute('SELECT count(*) FROM early_watch').fetchone()[0] >= MAX_WATCH:
            return 'early_watch:capacity'
        self.db.execute('INSERT OR IGNORE INTO early_watch VALUES(?,?,?,?,?,NULL,NULL)',
                        (ticket['ticket_id'], ticket['mint'], ticket['pool'], created_at, now + RECHECK_S))
        return None

    def drop(self, tid):
        self.db.execute('DELETE FROM early_watch WHERE ticket_id=?', (tid,))

    def cycle(self):
        now = self.feed.clock()
        self.db.execute('DELETE FROM early_watch WHERE created_at<=?', (now - MAX_AGE_S,))
        rows = self.db.execute("""SELECT ticket_id,mint,pool,created_at,first_cap_at,first_cap_usd FROM early_watch
                                  WHERE next_at<=? ORDER BY next_at,ticket_id LIMIT ?""", (now, PER_CYCLE)).fetchall()
        return sum(self._visit(*row) for row in rows)

    def _visit(self, tid, mint, pool, created_at, first_at, first_cap):
        now = self.feed.clock()
        self.db.execute('UPDATE early_watch SET next_at=? WHERE ticket_id=?', (now + RECHECK_S, tid))
        cluster, blocked = self.risk(mint, pool, now)
        if blocked:
            self.drop(tid)
            return 0
        doc, _ = self.feed.net.get('https://api.dexscreener.com/latest/dex/pairs/solana/' + pool)
        pairs = doc.get('pairs') if isinstance(doc, dict) else None
        pair = F.best_pair(dict(pairs=[p for p in pairs if isinstance(p, dict) and p.get('pairAddress') == pool]), mint) if isinstance(pairs, list) else None
        if pair is None:
            return 0
        at = self.feed.clock()
        age = at - created_at
        cap = F.num(pair.get('marketCap'))   # Circulating cap only. FDV cannot promote this watch.
        depth = F.num((pair.get('liquidity') or {}).get('usd'))
        if age >= MAX_AGE_S or (cap is not None and cap > MAX_CAP_USD) or depth == 0:
            self.drop(tid)
            return 0
        if cap is None or cap < MIN_CAP_USD:
            self.db.execute('UPDATE early_watch SET first_cap_at=NULL,first_cap_usd=NULL WHERE ticket_id=?', (tid,))
            return 0
        if first_at is None:
            self.db.execute('UPDATE early_watch SET first_cap_at=?,first_cap_usd=? WHERE ticket_id=?', (at, cap, tid))
            return 0
        if at - first_at < RECHECK_S or age < MIN_AGE_S or depth is None or depth < self.exit_depth:
            return 0
        url = 'https://api.geckoterminal.com/api/v2/networks/solana/pools/' + pool + '/trades'
        trades, _, _, _ = F.gecko_observation(self.feed.net, url, self.feed.clock, priority=GS.DISCOVERY,
                                              fresh_s=0, stale_s=0)
        flow_at = self.feed.clock()
        observed = flow(trades.get('data') if isinstance(trades, dict) else None, mint, flow_at,
                        shared=cluster.get('cluster_wallets', ()))
        if observed is None or not observed['qualified']:
            return 0
        witness = dict(ticket_id=tid, first_cap_at=first_at, first_cap_usd=first_cap,
                       second_cap_usd=cap, second_cap_at=at, flow_at=flow_at, flow=observed)
        ticket = self.feed.evaluate(mint, 'early_watch', dict(fetched_at=at, early_watch=witness),
                                    at, pair=pair, early=True)
        done_at = self.feed.clock()
        if done_at - created_at >= MAX_AGE_S or self.risk(mint, pool, done_at)[1]:
            self.drop(tid)
            return 0
        if ticket['verdict'] != 'PASS':
            if ticket['reason'].startswith('kill:') or ticket['reason'] in (
                    'unknown:sell_probe:no_route_buy', 'unknown:sell_probe:no_route_sell'):
                self.drop(tid)
            return 0
        if done_at - min(at, flow_at) > 120:
            return 0
        ticket.update(ticket_id=tid + ':promoted', reason='early_watch_confirmed',
                      ts=datetime.fromtimestamp(done_at, timezone.utc).isoformat())
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            written = self.feed.write(ticket)
            self.drop(tid)
        return int(written)
