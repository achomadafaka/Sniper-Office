"""Read-only BSC Four.Meme launch scanner for the Office paper desk."""
import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import logging
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from ..services import common
from .. import clock as K
from ..services.creator._abi import keccak
from ..services.creator import _proofs as proofs
from ..services.creator._proofs import _hex, _quantity
from ..services.creator.rpc import ResearchRpc
from ..services.creator.venue_watch import FOUR, FOUR_CREATED, decode_venue_log
from . import cluster_watch as CW, evm_sell, gt_shared as GS, market, rugrails
from .feed import open_db, public_presence

LOG = logging.getLogger(__name__)
ZERO = '0x' + '0' * 40
BURN = '0x' + '0' * 36 + 'dead'
TRANSFER = '0x' + keccak(text='Transfer(address,address,uint256)').hex()
METHODS = frozenset({'eth_chainId', 'eth_blockNumber', 'eth_getBlockByNumber', 'eth_getLogs', 'eth_call'})
HOSTS = frozenset({'bsc-dataseed.bnbchain.org', 'bsc-rpc.publicnode.com'})
SCAN_SPAN = 80
CONFIRMATIONS = 16
HOLDER_SPAN = 640
HOLDER_PAGE = 160
MAX_TRANSFERS = 5000
SCHEMA = '''
CREATE TABLE IF NOT EXISTS bsc_scan_cursor(id INTEGER PRIMARY KEY CHECK(id=1), next_block INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS bsc_launches(
    event_id TEXT PRIMARY KEY, mint TEXT NOT NULL UNIQUE, block INTEGER NOT NULL, raw TEXT NOT NULL,
    first_at REAL NOT NULL, next_at REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0
);
'''


def _addr(value):
    return _hex(value, 20)


def _finite(value):
    return type(value) in (float, int) and 0 <= value < float('inf')


def _topic_address(value):
    value = _hex(value, 32)
    if value[2:26] != '0' * 24:
        raise ValueError('transfer_address_invalid')
    return '0x' + value[-40:]


def _launch(raw):
    if not isinstance(raw, dict) or raw.get('address', '').lower() != FOUR or raw.get('topics') != [FOUR_CREATED]:
        raise ValueError('not_four_token_create')
    event = decode_venue_log(raw)
    if event['token'] == ZERO or event['creator'] == ZERO:
        raise ValueError('launch_address_invalid')
    return event


def _confirmed(rpc, event):
    height, index, _ = event['order']
    block = rpc('eth_getBlockByNumber', [hex(height), False])
    if (_quantity(block['number']) != height or _hex(block['hash'], 32) != event['block_hash']
            or not 0 <= index < len(block['transactions'])
            or _hex(block['transactions'][index], 32) != event['tx_hash']):
        raise ValueError('launch_block_identity_unknown')
    return _quantity(block['timestamp'])


def holder_snapshot(rpc, mint, pool, start, through, now, *, network='bsc', max_span=HOLDER_SPAN, page_blocks=HOLDER_PAGE):
    """Reconcile a bounded launch-to-cut Transfer replay to totalSupply at that block."""
    unknown = dict(holder_count=None, holder_count_at=now, top10_pct=None, pool_share_pct=None,
                   status='unknown', source=network + ':erc20_transfer_replay')
    if type(start) is not int or type(through) is not int or not 0 <= through - start < max_span:
        return dict(unknown, reason='holder_history_outside_bound')
    balance, ids = defaultdict(int), set()
    try:
        for lo in range(start, through + 1, page_blocks):
            hi = min(through, lo + page_blocks - 1)
            rows = rpc('eth_getLogs', [dict(address=mint, topics=[TRANSFER], fromBlock=hex(lo), toBlock=hex(hi))])
            if not isinstance(rows, list) or len(ids) + len(rows) > MAX_TRANSFERS:
                raise ValueError('holder_log_budget')
            for row in rows:
                topics = row['topics']
                height, index = _quantity(row['blockNumber']), _quantity(row['logIndex'])
                key = height, index
                if (_addr(row['address']) != mint or row.get('removed', False) is not False or
                        not lo <= height <= hi or key in ids or len(topics) != 3 or topics[0] != TRANSFER):
                    raise ValueError('holder_log_invalid')
                _hex(row['blockHash'], 32)
                _hex(row['transactionHash'], 32)
                ids.add(key)
                a, b = _topic_address(topics[1]), _topic_address(topics[2])
                n = int(_hex(row['data'], 32), 16)
                if a != ZERO:
                    balance[a] -= n
                if b != ZERO:
                    balance[b] += n
        total = int(_hex(rpc('eth_call', [dict(to=mint, data='0x18160ddd'), hex(through)]), 32), 16)
        # Supply reconciliation alone cannot detect a missing ordinary transfer.
        # Use only the complete standard, unpaginated log responses within the explicit cut.
        if total <= 0 or any(n < 0 for n in balance.values()) or sum(balance.values()) != total:
            raise ValueError('holder_supply_mismatch')
        pool_pct = 100 * balance.get(pool, 0) / total if pool is not None else None
        eligible = sorted(((n, a) for a, n in balance.items() if n > 0 and a not in (pool, BURN)), reverse=True)
        top = sum(n for n, _ in eligible[:10]) * 100 / total
        return dict(status='known', source=unknown['source'], reason='launch_to_block_supply_reconciled',
                    holder_count=len(eligible), holder_count_at=now, top10_pct=top, pool_share_pct=pool_pct,
                    top10_incl_pool_pct=top + pool_pct if pool_pct is not None else None,
                    wallets=[a for _, a in eligible[:10]],
                    from_block=start, through_block=through, supply_atomic=str(total))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        reason = str(exc) if type(exc) is ValueError and re.fullmatch(r'[a-z0-9_]{1,55}', str(exc)) else 'holder_evidence_invalid'
        return dict(unknown, reason=reason)


EVM_PAIR = re.compile(r'0x[0-9a-fA-F]{40}\Z')
LP_BURNED_MIN_PCT = 95.
# Vetted Uniswap-V2-style factories. A pool's own LP numbers are trusted only after the factory confirms the pool is its pair,
# because a fake "pair" contract can report any totalSupply and balances.
V2_FACTORIES = {'bsc': '0xca143ce32fe78f1f7019d7d551a6402fc5350c73'}   # PancakeSwap V2


def evm_lp_check(rpc, pool, at, *, network='bsc', mint=None):
    """(pool_origin, lp) checks for an EVM DEX pool. The deployer seeds a plain V2 pair and keeps its LP tokens unless they
    are burned, so every such pool is a creator pool and the LP passes only when the pool is a vetted factory's pair for the
    mint and >= 95% of its LP supply sits at the dead or zero address. Anything else (V3/V4 positions, an unvetted factory,
    an unreadable pool) is unproven, which the scalp creator-pool gate refuses.
    ponytail: burn-only proof at 'latest'; LP held by a third-party locker reads as unproven, add vetted lockers if they matter."""
    from .rugcheck import check
    origin = check('pass', 'creator_pool', f'{network}:dex_pair', at)
    src = f'{network}:pair_lp_supply'
    factory = V2_FACTORIES.get(network)
    if not isinstance(pool, str) or not EVM_PAIR.fullmatch(pool) or not isinstance(mint, str) or not EVM_PAIR.fullmatch(mint):
        return origin, check('unknown', 'lp_position_unprovable', src, at)
    if factory is None:
        return origin, check('unknown', 'lp_factory_not_vetted', src, at)
    word = lambda value: '0x' + _hex(value, 32)[-40:].lower()
    read = lambda to, data: rpc('eth_call', [dict(to=to, data=data), 'latest'])
    call = lambda data: int(_hex(read(pool, data), 32), 16)
    try:
        t0, t1 = word(read(pool, '0x0dfe1681')), word(read(pool, '0xd21220a7'))
        if (word(read(pool, '0xc45a0155')) != factory or mint.lower() not in (t0, t1)
                or word(read(factory, '0xe6a43905' + t0[2:].rjust(64, '0') + t1[2:].rjust(64, '0'))) != pool.lower()):
            return origin, check('unknown', 'lp_pool_not_factory_pair', src, at)
        total = call('0x18160ddd')
        burned = sum(call('0x70a08231' + a[2:].rjust(64, '0')) for a in (BURN, ZERO))
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        return origin, check('unknown', 'lp_supply_unreadable', src, at)
    if total <= 0 or burned > total:
        return origin, check('unknown', 'lp_supply_unreadable', src, at)
    pct = round(100. * burned / total, 4)
    burned_ok = pct >= LP_BURNED_MIN_PCT
    return origin, check('pass' if burned_ok else 'unknown', 'lp_burned' if burned_ok else 'lp_not_burned',
                         src, at, burned_pct=pct)


class PublicBsc:
    def __init__(self, env_file, *, clock=time.monotonic, sleep=time.sleep):
        values = common.env_values(env_file)
        self.providers = {}
        self.next = {}
        self.clock, self.sleep = clock, sleep
        for key in ('CREATOR_VENUE_RPC_URL', 'CREATOR_RESEARCH_RPC_URL'):
            url = values.get(key, '')
            u = urlsplit(url)
            if (u.scheme == 'https' and u.hostname in HOSTS and u.netloc == u.hostname
                    and u.path in ('', '/') and not u.query and not u.fragment):
                self.providers[u.hostname] = url
        if not self.providers:
            raise ValueError('public_bsc_rpc_unconfigured')
        self.ready = set()

    def __call__(self, method, params):
        if method not in METHODS:
            raise ValueError('read_method_refused')
        why = 'provider_backoff'
        for host, url in self.providers.items():
            now = self.clock()
            if self.next.get(host, 0) - now > 1:
                continue
            self.sleep(max(0, self.next.get(host, 0) - now))
            rpc = ResearchRpc(url, allowed=METHODS, limit=2)
            try:
                if host not in self.ready:
                    if _quantity(rpc('eth_chainId', [])) != 56:
                        raise ValueError('wrong_bsc_chain')
                    self.ready.add(host)
                    self.sleep(.5)
                return rpc(method, params)
            except (OSError, ValueError) as exc:
                why = str(exc)
                self.next[host] = self.clock() + (60 if why in ('provider_rejected', 'rate_limit', 'credits_exhausted', 'rpc_rejected') else 2)
            finally:
                self.next[host] = max(self.next.get(host, 0), self.clock() + .5)
                rpc.close()
        raise ValueError(why)


class Scanner:
    def __init__(self, db, watch_path, rpc, *, clock=time.time, pair_reader=market.read_pair, rails=None, metadata_net=None):
        self.db, self.watch_path, self.rpc = db, watch_path, rpc
        self.clock, self.pair_reader = clock, pair_reader
        self.metadata_net = metadata_net
        self.rails = dict(rugrails.RUG_DEFAULTS, **(rails or {}))
        self.db.executescript(SCHEMA)

    def ingest(self, raw, now):
        e = _launch(raw)
        self.db.execute('INSERT OR IGNORE INTO bsc_launches(event_id,mint,block,raw,first_at,next_at) VALUES(?,?,?,?,?,?)',
                        (e['event_id'], e['token'], e['order'][0], json.dumps(raw), now, now))

    def _ticket(self, raw, *, through=None, replay=False):
        event = _launch(raw)
        stamp = _confirmed(self.rpc, event)
        mint, creator = event['token'], event['creator']
        snap, fetched, why = self.pair_reader(mint=mint, chain='bsc')
        now = self.clock()
        pool = _addr(snap['pair']) if isinstance(snap, dict) else None
        if pool is None and not replay:
            return None
        liquidity = snap.get('liquidity_usd') if snap else None
        floor = self.rails.get('liquidity_usd_min')
        thin = _finite(liquidity) and floor is not None and liquidity < floor
        h = dict(status='unknown', holder_count=None, reason='price_or_liquidity_ineligible')
        if not thin and pool and not replay:
            h = holder_snapshot(self.rpc, mint, pool, event['order'][0], through, now)
            h['holder_count_at'] = self.clock()
        market_cut = dict(snap, fetched_at=fetched) if snap else None
        state = dict(creator=creator, wallets=h.get('wallets', []), holders=h.get('holder_count'),
                     holder_at=h.get('holder_count_at'), block=h.get('through_block'),
                     top10_pct=h.get('top10_pct'), top10_incl_pool_pct=h.get('top10_incl_pool_pct'))
        with closing(CW.connect(self.watch_path)) as watch:
            CW.record_bsc_identity(watch, mint, pool, state, self.clock())
            if state['holders'] is not None and pool:
                CW.record_evm_identity(watch, 'bsc', mint, pool, state, self.clock())
        stored = CW.entry_checks(self.watch_path, 'bsc', mint, pool, self.clock())
        checks = dict(holders=h, chart=dict(age_s=snap.get('pair_age_s') if snap else None),
                      flow=dict(buys_m5=((snap or {}).get('txns', {}).get('m5') or {}).get('buys'),
                                sells_m5=((snap or {}).get('txns', {}).get('m5') or {}).get('sells')), **stored)
        evidence = dict(network_id='bsc', mint=mint, pool=pool, market=market_cut, checks=checks,
                        discovery=dict(source='four.meme:TokenCreate', creator=creator, block=event['order'][0],
                                       block_hash=event['block_hash'], tx_hash=event['tx_hash'], log_index=event['order'][2],
                                       created_at=stamp, replay=replay),
                        links=dict(fomo=f'https://fomo.family/tokens/bsc/{mint}',
                                   dexscreener=f'https://dexscreener.com/bsc/{pool or mint}'))
        if stored['blacklist']['hits']:
            reason = 'blacklisted:' + stored['blacklist']['hits'][0]['kind']
        elif pool is None or not _finite((snap or {}).get('price_usd')) or snap['price_usd'] <= 0:
            reason = 'rug_check_unknown:market_data'
        elif thin:
            reason = 'rug_rail:liquidity_usd'
        elif replay:
            reason = 'replay_not_orderable'
        else:
            if self.metadata_net is not None:
                checks['sell_probe'] = evm_sell.probe(self.metadata_net, 'bsc', mint, pool, self.clock())
            checks['pool_origin'], checks['lp'] = evm_lp_check(self.rpc, pool, self.clock(), mint=mint)
            numbers = dict(rugrails.rug_numbers(evidence, market_cut, self.clock()), network='bsc')
            hit = rugrails.rug_refusal(self.rails, numbers)
            reason = hit[0] if hit else None
            if (checks.get('sell_probe') or {}).get('status') == 'kill':
                reason = 'kill:sell_probe:simulated_sell_blocked'
        if reason is None:
            market_cut.update(public_presence(market_cut, mint, 'bsc', net=self.metadata_net, gecko_priority=GS.DISCOVERY))
        tid = 'office:bsc:' + event['event_id']
        return (tid, 'bsc', mint, pool, 'SKIP' if reason else 'PASS', reason or 'four_meme_hard_filter_pass',
                datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(), json.dumps(dict(evidence=evidence, market_reason=why)))

    def _write(self, ticket):
        return self.db.execute("""INSERT OR IGNORE INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json)
                               VALUES(?,?,?,?,'hard_filter',?,?,?,?)""", ticket).rowcount

    def replay(self, logs, mint):
        mint = _addr(mint)
        matched = [raw for raw in logs if isinstance(raw, dict) and raw.get('address', '').lower() == FOUR
                   and raw.get('topics') == [FOUR_CREATED] and _launch(raw)['token'] == mint]
        if len(matched) != 1:
            raise ValueError('replay_requires_one_exact_creation')
        return self._write(self._ticket(matched[0], replay=True))

    def cycle(self):
        head = _quantity(self.rpc('eth_blockNumber', [])) - CONFIRMATIONS
        if head <= 0:
            raise ValueError('bsc_finality_cut_unknown')
        row = self.db.execute('SELECT next_block FROM bsc_scan_cursor WHERE id=1').fetchone()
        lo = row[0] if row else max(1, head - SCAN_SPAN + 1)
        now = self.clock()
        if lo <= head:
            hi = min(head, lo + SCAN_SPAN - 1)
            logs = self.rpc('eth_getLogs', [dict(address=FOUR, topics=[FOUR_CREATED], fromBlock=hex(lo), toBlock=hex(hi))])
            if not isinstance(logs, list) or len(logs) > MAX_TRANSFERS:
                raise ValueError('creation_log_budget')
            self.db.execute('BEGIN IMMEDIATE')
            with self.db:
                for raw in logs:
                    if not lo <= _launch(raw)['order'][0] <= hi:
                        raise ValueError('creation_outside_scan')
                    self.ingest(raw, now)
                self.db.execute('INSERT OR REPLACE INTO bsc_scan_cursor VALUES(1,?)', (hi + 1,))
        written = 0
        rows = self.db.execute("""SELECT event_id,raw,first_at FROM bsc_launches WHERE done=0 AND next_at<=?
                               ORDER BY block DESC LIMIT 2""", (now,)).fetchall()
        for event_id, raw, first in rows:
            raw = json.loads(raw)
            ticket = self._ticket(raw, through=head)
            if ticket is None and now - first >= 600:
                ticket = self._ticket(raw, replay=True)
            if ticket is None:
                self.db.execute('UPDATE bsc_launches SET next_at=? WHERE event_id=?', (now + 20,event_id))
            else:
                self.db.execute('BEGIN IMMEDIATE')
                with self.db:
                    written += self._write(ticket)
                    self.db.execute('UPDATE bsc_launches SET done=1 WHERE event_id=?', (event_id,))
        self.refresh_holders(head)
        return written

    def refresh_holders(self, head):
        now = self.clock()
        candidates = self.db.execute("""SELECT t.mint,t.pool,b.block,b.raw FROM desk_tickets t
            JOIN bsc_launches b ON b.mint=t.mint WHERE t.network_id='bsc' AND t.verdict='PASS' AND b.block>?
            ORDER BY b.block DESC LIMIT 12""", (head - HOLDER_SPAN,)).fetchall()
        with closing(CW.connect(self.watch_path)) as watch:
            due = []
            for mint, pool, block, raw in candidates:
                row = watch.execute('SELECT at FROM bsc_identity WHERE mint=? AND pool=?', (mint,pool)).fetchone()
                at = row[0] if row else 0
                if now - at >= 45:
                    due.append((at, mint, pool, block, raw))
            if due:
                _, mint, pool, start, raw = min(due)
                h = holder_snapshot(self.rpc, mint, pool, start, head, now)
                finished = self.clock()
                state = dict(creator=_launch(json.loads(raw))['creator'], wallets=h.get('wallets', []),
                             holders=h['holder_count'], holder_at=finished, top10_pct=h.get('top10_pct'),
                             top10_incl_pool_pct=h.get('top10_incl_pool_pct'))
                CW.record_bsc_identity(watch, mint, pool, state, finished)
                if state['holders'] is not None:
                    CW.record_evm_identity(watch, 'bsc', mint, pool, state, finished)


def corrected_clock(clock_file):
    def clock():
        at = K.corrected_now(clock_file, host_now=time.time())
        if at is None:
            raise ValueError('clock_unknown')
        return at
    return clock


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, required=True)
    p.add_argument('--once', action='store_true')
    p.add_argument('--replay-capture', type=Path)
    p.add_argument('--mint')
    args = p.parse_args()
    cfg = common.load_config(args.config)
    desk = Path(cfg['desk_db'])
    clock_file = cfg.get('clock_file') or str(desk.with_name('clock_offset.json'))
    proofs.CLOCK_FILE = clock_file
    clock = corrected_clock(clock_file)
    rpc = PublicBsc(cfg['bsc_creator_env_file'])
    with Path(str(desk) + '.bsc.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(open_db(desk)) as db:
            policy_path = cfg.get('bsc_book_policy')
            rails = common.load_config(policy_path)['policy']['rug_rails'] if policy_path else cfg.get('bsc_rug_rails')
            if rails is not None and not isinstance(rails, dict):
                raise ValueError('bsc_rug_policy_invalid')
            scanner = Scanner(db, CW.config_path(cfg, desk), rpc, clock=clock, rails=rails, metadata_net=market.net())
            if args.replay_capture:
                with args.replay_capture.open('rb') as fh:
                    raw = fh.read(5_000_001)
                if len(raw) > 5_000_000:
                    raise ValueError('capture_too_large')
                print(json.dumps(dict(written=scanner.replay(json.loads(raw)['logs'], args.mint))))
                return
            while True:
                try:
                    LOG.info('bsc_tickets_written=%d', scanner.cycle())
                except (OSError, sqlite3.Error, ValueError):
                    LOG.exception('bsc_scan_cycle_failed')
                    if args.once:
                        raise
                if args.once:
                    return
                time.sleep(15)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
