"""Public GeckoTerminal discovery and exact-pair paper tickets for configured networks."""
import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
from json import dumps
import logging
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from ..services import common
from ..services.creator import _proofs
from ..services.creator._proofs import _Response, _quantity
from ..services.creator.rpc import ResearchRpc
from . import chains, cluster_watch as CW, evm_sell, feed, gt_shared as GS, market, rugrails
from .bsc_feed import HOLDER_SPAN, corrected_clock, evm_lp_check, holder_snapshot

LOG = logging.getLogger(__name__)
EVM_ADDRESS = chains.EVM_ADDRESS
EVM_POOL = re.compile(r'0x(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z')
READS = frozenset({'eth_chainId', 'eth_blockNumber', 'eth_getCode', 'eth_getLogs', 'eth_call'})
RECHECK_S = 45
MAX_POOL_AGE_S = 86400
NETWORK_GAP_S = 30
ELYSIUM_REPLAY_MAX = 144000  # About eight hours at the observed 0.2 s block time.
ATTEMPTS = """CREATE TABLE IF NOT EXISTS network_feed_attempts(
    network TEXT NOT NULL, pool TEXT NOT NULL, at REAL NOT NULL, passed INTEGER NOT NULL,
    PRIMARY KEY(network,pool)
)"""


@dataclass(frozen=True)
class Network:
    id: str
    gecko: str
    chain_id: int | None = None
    rpc_url: str | None = None
    replay_blocks: int = HOLDER_SPAN
    confirmations: int = 12

    def __post_init__(self):
        if not chains.valid_chain(self.id) or not chains.valid_chain(self.gecko) or self.id == 'solana':
            raise ValueError('invalid_network_feed_id')
        if self.rpc_url:
            url = urlsplit(self.rpc_url)
            if (url.scheme != 'https' or not url.hostname or url.netloc != url.hostname
                    or url.path not in ('', '/') or url.query or url.fragment
                    or type(self.chain_id) is not int or self.chain_id <= 0):
                raise ValueError('public_keyless_rpc_required')
        cap = ELYSIUM_REPLAY_MAX if self.id == 'elysium' and self.chain_id == 99901 else 3200
        if not 1 <= self.replay_blocks <= cap or not 1 <= self.confirmations <= 256:
            raise ValueError('invalid_replay_bounds')


def candidates(spec, rows, now):
    """An exact Gecko base token and pool in the configured namespace."""
    found = {}
    for row in rows:
        try:
            attrs = row['attributes']
            pool = attrs['address']
            token_id = row['relationships']['base_token']['data']['id']
            prefix = spec.gecko + '_'
            if not isinstance(token_id, str) or not token_id.startswith(prefix):
                continue
            mint = token_id[len(prefix):]
            if spec.chain_id is not None:
                if not EVM_ADDRESS.fullmatch(mint) or not EVM_POOL.fullmatch(pool):
                    continue
                mint, pool = mint.lower(), pool.lower()
            elif not chains.valid_address(mint) or not chains.valid_address(pool):
                continue
            created = market._ts(attrs.get('pool_created_at'))
            if created is not None and 0 <= now - created <= MAX_POOL_AGE_S:
                found.setdefault(pool, (mint, created, feed.num(attrs.get('reserve_in_usd')) or 0.))
        except (TypeError, KeyError, AttributeError):
            continue
    return found


def _rpc_post(url, *, json, timeout, allow_redirects=False):
    # Some public RPCs reject the default Python client identification.
    request = Request(url, data=dumps(json).encode(), method='POST',
                      headers={'User-Agent': 'sniper-office-desk/1', 'Content-Type': 'application/json',
                               'Accept': 'application/json'})
    try:
        with feed._OPENER.open(request, timeout=min(3, timeout)) as response:
            body = response.read(feed.MAX_BODY + 1)
            if len(body) > feed.MAX_BODY:
                raise ValueError('holder_response_too_large')
            return _Response(response.status, body)
    except HTTPError as exc:
        with exc:
            return _Response(exc.code, exc.read(65536))


def read_holders(spec, mint, pool, now):
    source = spec.id + ':erc20_transfer_replay'
    if not spec.rpc_url:
        return dict(status='unknown', reason='holder_counter_not_configured', source=source)
    deadline = time.monotonic() + 18

    def pace():
        time.sleep(.45)
        if time.monotonic() >= deadline:
            raise ValueError('holder_time_budget')

    with closing(ResearchRpc(spec.rpc_url, allowed=READS, post=_rpc_post, limit=24)) as rpc:
        rpc.pace = pace
        try:
            if _quantity(rpc('eth_chainId', [])) != spec.chain_id:
                raise ValueError('wrong_rpc_chain')
            through = _quantity(rpc('eth_blockNumber', [])) - spec.confirmations
            start = max(1, through - spec.replay_blocks + 1)
            if through < start or rpc('eth_getCode', [mint, hex(start - 1)]) != '0x':
                raise ValueError('holder_history_outside_bound')
            # A 32-byte pool ID has no independent ERC-20 balance.
            account = pool if EVM_ADDRESS.fullmatch(pool) else None
            # Elysium supports wide exact-address log ranges. holder_snapshot
            # still enforces MAX_TRANSFERS before consuming any logs.
            page_blocks = max(640, spec.replay_blocks) if spec.id == 'elysium' and spec.chain_id == 99901 else 640
            return holder_snapshot(rpc, mint, account, start, through, now,
                                   network=spec.id, max_span=spec.replay_blocks, page_blocks=page_blocks)
        except (ValueError, OSError):
            return dict(status='unknown', reason='holder_rpc_or_history_unavailable', source=source)


def read_lp(spec, pool, now, mint):
    """(pool_origin, lp) for an EVM pool through the network's keyless RPC; unproven when no RPC is configured."""
    if not spec.rpc_url or spec.chain_id is None:
        return evm_lp_check(None, None, now, network=spec.id)
    with closing(ResearchRpc(spec.rpc_url, allowed=READS, post=_rpc_post, limit=10)) as rpc:
        try:
            if _quantity(rpc('eth_chainId', [])) != spec.chain_id:
                raise ValueError('wrong_rpc_chain')
        except (ValueError, OSError):
            return evm_lp_check(None, None, now, network=spec.id)
        return evm_lp_check(rpc, pool, now, network=spec.id, mint=mint)


class Scanner:
    def __init__(self, db, watch_path, *, rails=None, clock=time.time, pair_reader=market.read_pair,
                 holder_reader=read_holders, metadata_net=None, lp_reader=read_lp):
        self.db, self.watch_path = db, watch_path
        self.rails = {**rugrails.RUG_DEFAULTS, **(rails or {})}
        self.clock, self.pair_reader, self.holder_reader, self.lp_reader = clock, pair_reader, holder_reader, lp_reader
        self.metadata_net = metadata_net
        self.db.execute(ATTEMPTS)

    def scan(self, spec, rows, limit=2):
        now = self.clock()
        self.db.execute('DELETE FROM network_feed_attempts WHERE at<?', (now - MAX_POOL_AGE_S,))
        pending = []
        for pool, (mint, created, reserve) in candidates(spec, rows, now).items():
            key = f'office:gecko:{spec.id}:{pool}:'
            previous = self.db.execute('SELECT at,passed FROM network_feed_attempts WHERE network=? AND pool=?',
                                       (spec.id, pool)).fetchone()
            age = now - previous[0] if previous else float('inf')
            if age >= RECHECK_S:
                pending.append((age, reserve, created, pool, mint, key, previous))
        written = 0
        for _, _, created, pool, mint, key, previous in sorted(pending, reverse=True)[:limit]:
            written += self.observe(spec, mint, pool, created, key, refresh=bool(previous and previous[1]))
        return written

    def evaluate(self, spec, mint, pool, *, source='geckoterminal:new_pools', created=None, refresh=False,
                 advisory=(), operator_override=None):
        snap, fetched, why = self.pair_reader(mint=mint, pool=pool, chain=spec.id)
        now = self.clock()
        holders = dict(status='unknown', reason='market_data_or_liquidity_unavailable')
        price = snap.get('price_usd') if snap else None
        liquidity = snap.get('liquidity_usd') if snap else None
        floor = self.rails['liquidity_usd_min']
        thin = feed.finite(liquidity) and floor is not None and liquidity < floor
        price_ok = feed.finite(price) and price > 0
        if price_ok and not thin:
            holders = self.holder_reader(spec, mint, pool, now)
            if holders.get('status') == 'known':
                with closing(CW.connect(self.watch_path)) as watch:
                    CW.record_evm_identity(watch, spec.id, mint, pool, dict(wallets=holders.get('wallets', []),
                        holders=holders['holder_count'], holder_at=holders['holder_count_at'],
                        top10_pct=holders.get('top10_pct'), top10_incl_pool_pct=holders.get('top10_incl_pool_pct')), self.clock())
        now = self.clock()
        market_cut = dict(snap, fetched_at=fetched) if snap else None
        stored = CW.entry_checks(self.watch_path, spec.id, mint, pool, now)
        flow = ((snap or {}).get('txns') or {}).get('m5') or {}
        links = dict(dexscreener=f'https://dexscreener.com/{spec.id}/{pool}')
        fomo = chains.fomo_url(spec.id, mint)
        if fomo:
            links['fomo'] = fomo
        created_ms = (snap or {}).get('pair_created_at_ms')
        if created is None and feed.finite(created_ms):
            created = created_ms / 1000.
        evidence = dict(network_id=spec.id, mint=mint, pool=pool, market=market_cut, links=links,
                        discovery=dict(source=source, network=spec.gecko, created_at=created),
                        checks=dict(holders=holders, chart=dict(age_s=(snap or {}).get('pair_age_s')),
                                    flow=dict(buys_m5=flow.get('buys'), sells_m5=flow.get('sells')), **stored))
        if operator_override is not None:
            evidence['operator_override'] = operator_override
        reason = None
        if stored['blacklist']['hits']:
            reason = 'blacklisted:' + stored['blacklist']['hits'][0]['kind']
        elif not price_ok:
            reason = 'rug_check_unknown:market_data'
        elif thin:
            reason = 'rug_rail:liquidity_usd'
        else:
            if self.metadata_net is not None and not refresh:
                evidence['checks']['sell_probe'] = evm_sell.probe(self.metadata_net, spec.id, mint, pool, self.clock())
            if spec.chain_id is not None and not refresh:
                evidence['checks']['pool_origin'], evidence['checks']['lp'] = self.lp_reader(spec, pool, self.clock(), mint)
            numbers = dict(rugrails.rug_numbers(evidence, market_cut, now), network=spec.id)
            notes = []
            hit = rugrails.rug_refusal(self.rails, numbers, advisory, notes if advisory else None)
            if operator_override is not None and hit and hit[0] == 'rug_check_unknown:round_trip_loss_pct':
                evidence['operator_override_original_reason'] = hit[0]
                notes = []
                hit = rugrails.rug_refusal(self.rails, numbers, advisory, notes, allow_sell_probe_unknown=True)
            if notes:
                evidence['would_block'] = notes
            reason = hit[0] if hit else None
            probe = evidence['checks'].get('sell_probe') or {}
            if probe.get('status') == 'kill':
                reason = 'kill:sell_probe:' + probe['reason']
        if reason is None and not refresh:
            market_cut.update(feed.public_presence(market_cut, mint, spec.id, net=self.metadata_net, gecko_priority=GS.DISCOVERY))
        return dict(network_id=spec.id, mint=mint, pool=pool, verdict='SKIP' if reason else 'PASS',
                    reason=reason or 'network_hard_filter_pass', ts=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                    inputs_json=json.dumps(dict(evidence=evidence, market_reason=why)))

    def observe(self, spec, mint, pool, created, key, *, refresh=False):
        ticket = self.evaluate(spec, mint, pool, created=created, refresh=refresh)
        now = self.clock()
        # Retry SKIPs and refresh holder observations without rewriting prior tickets.
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO network_feed_attempts VALUES(?,?,?,?)',
                            (spec.id, pool, now, int(refresh or ticket['verdict'] == 'PASS')))
            if refresh:
                return 0
            return feed.write_ticket(self.db, dict(ticket, ticket_id=key + str(int(now))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    cfg = common.load_config(args.config)
    specs = [Network(**row) for row in cfg['networks']]
    if not specs or len(specs) != len({spec.id for spec in specs}):
        raise ValueError('networks_missing_or_duplicated')
    desk = Path(cfg['desk_db'])
    clock_file = cfg.get('clock_file') or desk.with_name('clock_offset.json')
    _proofs.CLOCK_FILE = clock_file
    policy = common.load_config(cfg['book_policy'])['policy']['rug_rails']
    clock = corrected_clock(clock_file)

    with Path(str(desk) + '.networks.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        watch_path = CW.config_path(cfg, desk)
        CW.connect(watch_path).close()
        with closing(feed.open_db(desk)) as db:
            scanner = Scanner(db, watch_path, rails=policy, clock=clock, metadata_net=market.net())
            run(scanner, specs, args.once)


def run(scanner, specs, once):
    while True:
        for spec in specs:
            try:
                url = f'https://api.geckoterminal.com/api/v2/networks/{spec.gecko}/new_pools'
                doc, why, at, cached = market.net().read_gecko(url, wait_s=GS.DISCOVERY_WAIT_S, stale_s=180)
                rows = doc.get('data') if isinstance(doc, dict) else None
                if not isinstance(rows, list):
                    LOG.warning('network=%s discovery_unavailable=%s', spec.id, why or 'invalid_response')
                else:
                    age = max(0., time.time() - at)
                    LOG.info('network=%s tickets_written=%d discovery_cached=%s discovery_age_s=%.1f',
                             spec.id, scanner.scan(spec, rows[:20]), cached, age)
            except (OSError, ValueError, sqlite3.Error):
                LOG.exception('network=%s scan_failed', spec.id)
                if once:
                    raise
            if not once:
                # The public quotas are shared with the other Office scanners.
                time.sleep(NETWORK_GAP_S)
        if once:
            return


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
