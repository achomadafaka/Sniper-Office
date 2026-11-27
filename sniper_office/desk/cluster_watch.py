"""Bounded keyless Solana observations and the Office paper blacklist.

Run as a host collector, not on order admission. The seat and entry rails only read
saved evidence. Same-launch-slot buys are a concentration proxy, not Jito bundle IDs.
"""
import argparse
import base64
from collections import defaultdict
from contextlib import closing
import fcntl
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

from . import chain_data as C, rugcheck as RC
from .chains import MOVE_TYPE
from .onchain import b58
from .seals import readonly as _ro

TOKEN = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
TOKEN_2022 = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
PUBLIC_RPC = 'https://api.mainnet-beta.solana.com'
HOLDER_RPCS = (('solana', PUBLIC_RPC), ('publicnode', 'https://solana-rpc.publicnode.com'),
               ('ankr', 'https://rpc.ankr.com/solana'))
HOLDER_TTL = 90
HOLDER_SCHEMA = '''
CREATE TABLE IF NOT EXISTS holder_counts(
    mint TEXT NOT NULL, program TEXT NOT NULL, at REAL NOT NULL, count INTEGER,
    source TEXT, reason TEXT, PRIMARY KEY(mint,program)
);
CREATE TABLE IF NOT EXISTS holder_rpc_pace(
    provider TEXT PRIMARY KEY, next_at REAL NOT NULL
);
'''
POOL_DISCRIMINATOR = hashlib.sha256(b'account:Pool').digest()[:8]
MIN_RESERVE = 10_000_000_000
DRAIN_RESERVE = 10_000_000
SIGNATURE_LIMIT = 40
LAUNCH_TX_LIMIT = 5
SELLER_BASIS = dict(state='unknown', reason='seller_cost_basis_not_collected')
COVERAGE_POLICY = 'advisory; observed blacklist and configured bundle rails still apply'
# Sniper memecoin_known_group_canary.py APPROVED_ROOTS, known-group-launch-v1.
# This is known-group membership evidence, not a claim of a specific rug.
SEEDS = frozenset({
    'AJZoKpE4xJvDFUj5fjCj2dUajJai9TvbgL5h2SgTiUax',
    '9q5yxUcz9HbfEFG9Ww88h9GGUSWsJV755cUF4AhqSmU1',
    'ADvxxVG6A3BSnnCCawtZL9dqGzgFCR3hd9F1XRoXHWP9',
})
SCHEMA = """
CREATE TABLE IF NOT EXISTS observations(
    mint TEXT NOT NULL, pool TEXT NOT NULL, creator TEXT, at REAL NOT NULL, first_at REAL NOT NULL, doc TEXT NOT NULL,
    quote_vault TEXT, peak INTEGER NOT NULL, peak_slot INTEGER, low_slot INTEGER, drained_at REAL,
    PRIMARY KEY(mint,pool)
);
CREATE INDEX IF NOT EXISTS cluster_creator ON observations(creator);
CREATE TABLE IF NOT EXISTS blacklist(
    kind TEXT NOT NULL CHECK(kind IN ('creator','funder','wallet')),
    address TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL,
    PRIMARY KEY(kind,address,reason)
);
CREATE INDEX IF NOT EXISTS blacklist_address ON blacklist(address);
CREATE TABLE IF NOT EXISTS bsc_identity(
    mint TEXT NOT NULL, pool TEXT NOT NULL, creator TEXT NOT NULL, wallets TEXT NOT NULL,
    holders INTEGER, holder_at REAL, at REAL NOT NULL, PRIMARY KEY(mint,pool)
);
CREATE TABLE IF NOT EXISTS evm_identity(
    network TEXT NOT NULL, mint TEXT NOT NULL, pool TEXT NOT NULL, creator TEXT, wallets TEXT NOT NULL,
    holders INTEGER, holder_at REAL, at REAL NOT NULL, PRIMARY KEY(network,mint,pool)
);
CREATE TABLE IF NOT EXISTS evm_concentration(
    network TEXT NOT NULL, mint TEXT NOT NULL, pool TEXT NOT NULL, at REAL NOT NULL,
    top10_pct REAL NOT NULL, top10_incl_pool_pct REAL, PRIMARY KEY(network,mint,pool)
);
CREATE TABLE IF NOT EXISTS network_blacklist(
    network TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('creator','funder','wallet')),
    address TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(network,address,kind,reason)
);
CREATE TABLE IF NOT EXISTS network_clusters(
    network TEXT NOT NULL, mint TEXT NOT NULL, pool TEXT NOT NULL, at REAL NOT NULL,
    funder TEXT, wallets TEXT NOT NULL, bundled_pct REAL, PRIMARY KEY(network,mint,pool)
);
"""


def config_path(cfg, desk_path):
    return Path(cfg.get('cluster_watch_db') or Path(desk_path).with_name('cluster_watch.db'))


def connect(path):
    conn = sqlite3.connect(path, timeout=5)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript(SCHEMA)
    with conn:
        conn.executemany('INSERT OR IGNORE INTO blacklist VALUES(?,?,?,?)',
                         [('funder', a, 'sniper:known-group-launch-v1:registry-eb81b2da', 1793491200) for a in sorted(SEEDS)])
    return conn


def _addresses(values):
    return [v for v in values if RC._decode(v) is not None]


def record(conn, mint, pool, observed, now):
    """Merge immutable positive evidence, and persist a confirmed depletion once."""
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        prior = conn.execute('SELECT doc,quote_vault,peak,peak_slot,low_slot,drained_at,first_at FROM observations WHERE mint=? AND pool=?',
                             (mint, pool)).fetchone()
        old, vault, peak, peak_slot, low_slot, drained, first_at = prior or ('{}', None, 0, None, None, None, now)
        doc = json.loads(old)
        for k, v in observed.items():
            if v is not None and (k not in ('funders', 'top_funders', 'cluster_wallets', 'holder_wallets') or v):
                doc[k] = v
        current_vault = observed.get('quote_vault')
        amount, slot = observed.get('quote_atomic'), observed.get('reserve_slot')
        if RC._decode(current_vault) is not None and type(amount) is int and 0 <= amount <= 2**63-1 and type(slot) is int and slot > 0:
            if vault is None:
                vault = current_vault
            if current_vault == vault:
                if amount >= MIN_RESERVE and (peak_slot is None or slot > peak_slot):
                    peak, peak_slot, low_slot = amount, slot, None
                elif peak_slot is not None and slot > peak_slot and amount <= DRAIN_RESERVE and drained is None:
                    if low_slot is None:
                        low_slot = slot
                    elif slot > low_slot:
                        drained = now
                        reason = f'watched_pool_drain:{mint}:{pool}:slots:{peak_slot}:{low_slot}:{slot}'
                        excluded = RC.known_funders() | {RC.SYSTEM_PROGRAM, RC.INCINERATOR}
                        creator = doc.get('creator')
                        identities = [('creator', a) for a in _addresses([creator]) if RC.on_curve(a) is True]
                        funders = {doc.get('creator_funder'), *doc.get('top_funders', [])}
                        identities.extend(('funder', a) for a in _addresses(funders) if a not in excluded)
                        conn.executemany('INSERT OR IGNORE INTO blacklist VALUES(?,?,?,?)',
                                         [(kind, a, reason, now) for kind, a in identities if a not in excluded])
                elif low_slot is not None and slot > low_slot and amount > DRAIN_RESERVE:
                    low_slot = None
        conn.execute('INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                     (mint, pool, doc.get('creator'), now, first_at, json.dumps(doc), vault, peak, peak_slot, low_slot, drained))


def report(path, mint, pool, now):
    empty = dict(state='unknown', reason='cluster_observation_unavailable', bundled_pct=None, cluster_wallets=[],
                 funder=None, known_group_hit=None, creator_prior_launches=None, creator_prior_rugs=None, blacklist_hits=[],
                 funding_trace=dict(state='unknown', reason='trace_coverage_not_recorded'),
                 seller_basis=SELLER_BASIS, coverage_policy=COVERAGE_POLICY)
    try:
        with closing(_ro(path)) as conn:
            row = conn.execute('SELECT at,doc,drained_at FROM observations WHERE mint=? AND pool=?', (mint, pool)).fetchone()
            if row is None:
                return empty
            at, raw, drained = row
            doc = json.loads(raw)
            creator = doc.get('creator')
            identities = set(_addresses([creator, *doc.get('funders', []), *doc.get('cluster_wallets', []), *doc.get('holder_wallets', []), *doc.get('bundle_wallets', [])]))
            blacklisted = []
            for addr in sorted(identities):
                hits = conn.execute('SELECT kind,reason,at FROM blacklist WHERE address=? ORDER BY kind,at', (addr,)).fetchall()
                blacklisted.extend(dict(kind=k,address=addr,reason=r,at=t) for k,r,t in hits if t <= now)
            history = conn.execute('SELECT count(DISTINCT mint),count(DISTINCT CASE WHEN drained_at IS NOT NULL THEN mint END) FROM observations WHERE creator=? AND mint<>? AND first_at<=?',
                                   (creator, mint, now)).fetchone() if creator else (None, None)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return empty
    if at > now or not doc:
        return empty
    return dict(empty, state='partial', reason='bounded_public_rpc_observation', as_of=at, creator=creator,
                bundled_pct=doc.get('bundled_pct'), bundle_slot=doc.get('bundle_slot'), bundle_wallets=doc.get('bundle_wallets', []),
                cluster_wallets=doc.get('cluster_wallets', []), funder=doc.get('funder'), funders=doc.get('funders', []),
                creator_funder=doc.get('creator_funder'), known_group_hit=True if identities & SEEDS else None,
                creator_prior_launches=history[0], creator_prior_rugs=history[1], observed_drain_at=drained,
                blacklist_hits=blacklisted, funding_trace=doc.get('funding_trace') or empty['funding_trace'],
                note='Pool creator and confirmed reserve depletion, not proof of token authorship or fraud. Creator history is Office-observed only.')


def entry_checks(path, network, mint, pool, now):
    if network != 'solana':
        cluster = network_cluster(path, network, mint, pool, now)
        hits = evm_hits(path, network, mint, pool, now, cluster)
        if network == 'bsc':
            hits += [hit for hit in bsc_hits(path, mint, pool, now) if hit not in hits]
        return dict(blacklist=dict(hits=hits), bundle=dict(bundled_pct=cluster.get('bundled_pct')), cluster=cluster)
    doc = report(path, mint, pool, now)
    return dict(blacklist=dict(hits=doc.get('blacklist_hits', [])), bundle=dict(bundled_pct=doc.get('bundled_pct')))


def record_bsc_identity(conn, mint, pool, state, now):
    with conn:
        conn.execute("""INSERT INTO bsc_identity VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(mint,pool) DO UPDATE SET creator=excluded.creator,at=excluded.at,
                wallets=CASE WHEN excluded.holders IS NULL THEN bsc_identity.wallets ELSE excluded.wallets END,
                holders=coalesce(excluded.holders,bsc_identity.holders),
                holder_at=CASE WHEN excluded.holders IS NULL THEN bsc_identity.holder_at ELSE excluded.holder_at END
            WHERE excluded.at>=bsc_identity.at""",
            (mint, pool or '', state['creator'], json.dumps(state['wallets']), state['holders'], state['holder_at'], now))


def bsc_hits(path, mint, pool, now):
    if not isinstance(mint, str):
        return []
    try:
        with closing(_ro(path)) as conn:
            identities = set()
            for stored_pool, creator, wallets in conn.execute('SELECT pool,creator,wallets FROM bsc_identity WHERE mint=? AND at<=?',
                                                               (mint.lower(), now)):
                identities.add(creator)
                if isinstance(pool, str) and stored_pool == pool.lower():
                    identities.update(json.loads(wallets))
            hits = []
            for addr in sorted(identities):
                hits += [dict(kind=k,address=addr,reason=r,at=t) for k,r,t in conn.execute(
                    'SELECT kind,reason,at FROM blacklist WHERE lower(address)=? AND at<=? ORDER BY kind,at', (addr,now))]
            return hits
    except (OSError, sqlite3.Error, ValueError):
        return []


def bsc_count_for_order(mint, pool, path, now):
    if not isinstance(mint, str) or not isinstance(pool, str):
        return None, 'holder_observation_missing'
    try:
        with closing(_ro(path)) as conn:
            hit = conn.execute('SELECT holders,holder_at FROM bsc_identity WHERE mint=? AND pool=?',
                               (mint.lower(), pool.lower())).fetchone()
            if hit and type(hit[0]) is int and hit[1] is not None and 0 <= now - hit[1] <= HOLDER_TTL:
                return hit[0], None
    except (OSError, sqlite3.Error):
        pass
    return None, 'holder_observation_missing_or_stale'


def record_evm_identity(conn, network, mint, pool, state, now):
    with conn:
        conn.execute("""INSERT INTO evm_identity VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(network,mint,pool) DO UPDATE SET creator=coalesce(excluded.creator,evm_identity.creator),
                wallets=excluded.wallets,holders=excluded.holders,holder_at=excluded.holder_at,at=excluded.at
            WHERE excluded.at>=evm_identity.at""",
            (network, mint.lower(), pool.lower(), state.get('creator'), json.dumps(state['wallets']),
             state['holders'], state['holder_at'], now))
        top10, at = state.get('top10_pct'), state['holder_at']
        if type(top10) in (int, float) and 0 <= top10 <= 100 and type(at) in (int, float) and 0 <= at <= now:
            conn.execute("""INSERT INTO evm_concentration VALUES(?,?,?,?,?,?)
                ON CONFLICT(network,mint,pool) DO UPDATE SET at=excluded.at,top10_pct=excluded.top10_pct,
                    top10_incl_pool_pct=excluded.top10_incl_pool_pct WHERE excluded.at>=evm_concentration.at""",
                (network, mint.lower(), pool.lower(), at, top10, state.get('top10_incl_pool_pct')))


def evm_holders_for_sheet(network, mint, pool, path, now):
    """Exact-pair concentration with its original observation time and holder TTL."""
    if isinstance(mint, str) and isinstance(pool, str):
        try:
            with closing(_ro(path)) as conn:
                row = conn.execute("""SELECT top10_pct,top10_incl_pool_pct,at FROM evm_concentration
                                      WHERE network=? AND mint=? AND pool=? AND at BETWEEN ? AND ?""",
                                   (network, mint.lower(), pool.lower(), now - HOLDER_TTL, now)).fetchone()
                if row is not None:
                    return dict(top10_pct=row[0], top10_incl_pool_pct=row[1], concentration_at=row[2])
        except (OSError, sqlite3.Error):
            pass
    return {}


def _network_address(value):
    move = MOVE_TYPE.fullmatch(value)
    if move:
        return move[1].lower() + move[2]
    return value.lower() if value.startswith(('0x', '0X')) else value


def network_cluster(path, network, mint, pool, now):
    if isinstance(mint, str) and isinstance(pool, str):
        try:
            with closing(_ro(path)) as conn:
                row = conn.execute('SELECT funder,wallets,bundled_pct,at FROM network_clusters WHERE network=? AND mint=? AND pool=? AND at<=?',
                                   (network, _network_address(mint), _network_address(pool), now)).fetchone()
                if row is not None:
                    wallets = json.loads(row[1])
                    if isinstance(wallets, list) and all(isinstance(w, str) for w in wallets):
                        return dict(status='known', funder=row[0], wallets=wallets, bundled_pct=row[2], at=row[3],
                                    seller_basis=SELLER_BASIS, coverage_policy=COVERAGE_POLICY)
        except (OSError, sqlite3.Error, ValueError):
            pass
    return dict(status='unknown', reason='network_cluster_not_observed',
                seller_basis=SELLER_BASIS, coverage_policy=COVERAGE_POLICY)


def evm_hits(path, network, mint, pool, now, cluster):
    if not isinstance(mint, str):
        return []
    try:
        with closing(_ro(path)) as conn:
            addresses = {_network_address(mint): ['wallet']}
            for wallet in cluster.get('wallets', []):
                addresses.setdefault(_network_address(wallet), []).append('wallet')
            if cluster.get('funder'):
                addresses.setdefault(_network_address(cluster['funder']), []).append('funder')
            for p, creator, wallets in conn.execute('SELECT pool,creator,wallets FROM evm_identity WHERE network=? AND mint=? AND at<=?',
                                                   (network, _network_address(mint), now)):
                if creator:
                    addresses.setdefault(creator.lower(), []).append('creator')
                if isinstance(pool, str) and p == _network_address(pool):
                    for wallet in json.loads(wallets):
                        addresses.setdefault(wallet.lower(), []).extend(('wallet', 'funder'))
            return [dict(kind=k, address=a, reason=r, at=t)
                    for a in sorted(addresses)
                    for k, r, t in conn.execute('SELECT kind,reason,at FROM network_blacklist WHERE network=? AND address=? AND at<=? ORDER BY kind,at',
                                                (network, a, now))
                    if k in addresses[a]]
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return []


def evm_count_for_order(network, mint, pool, path, now):
    if not isinstance(mint, str) or not isinstance(pool, str):
        return None, 'holder_observation_missing'
    try:
        with closing(_ro(path)) as conn:
            row = conn.execute('SELECT holders,holder_at FROM evm_identity WHERE network=? AND mint=? AND pool=? AND at<=?',
                               (network, mint.lower(), pool.lower(), now)).fetchone()
            if row and type(row[0]) is int and row[1] is not None and 0 <= now - row[1] <= HOLDER_TTL:
                return row[0], None
    except (OSError, sqlite3.Error):
        pass
    if network == 'bsc':
        return bsc_count_for_order(mint, pool, path, now)
    return None, 'holder_observation_missing_or_stale'


class PublicChain(C.ChainData):
    methods = C.METHODS | {'getProgramAccounts', 'getAccountInfo'}

    def __init__(self, path, deadline):
        def fetch(url, method, params):
            left = deadline - time.monotonic()
            return C._rpc(url, method, params, timeout=min(C.TIMEOUT, left)) if left > 0 else (None, None)
        super().__init__(path, lambda: PUBLIC_RPC, rpc=fetch)


def public_reader(path, *, budget=14, deadline_s=36, stats=None):
    deadline = time.monotonic() + deadline_s
    client = PublicChain(Path(path).with_name('cluster_public_rpc.db'), deadline)
    def rpc(method, params):
        nonlocal budget
        if not budget:
            return None, 'cluster_rpc_budget'
        budget -= 1
        dials = []
        try:
            data, cached, _ = client._paced_call(method, params, deadline, dials, ttl=C.FINAL_TTL if method == 'getTransaction' else 60 if method == 'getProgramAccounts' else 0)
            if stats is not None and cached:
                stats['rpc_cache_hits'] = stats.get('rpc_cache_hits', 0) + 1
            return data, None
        except (C._Refused, sqlite3.Error, OSError) as exc:
            return None, exc.reason if isinstance(exc,C._Refused) else 'cluster_rpc_cache_unavailable'
        finally:
            if stats is not None:
                stats['wire_calls'] = stats.get('wire_calls', 0) + len(dials)
    return rpc


def holder_count(rpc, mint, program):
    """Count unique positive-balance token owners, not token accounts."""
    if program not in (TOKEN, TOKEN_2022) or RC._decode(mint) is None:
        return None, 'holder_count_program_unsupported'
    mint_raw = RC._decode(mint)
    filters = [{'memcmp': {'offset': 0, 'bytes': mint}}]
    if program == TOKEN:
        filters.insert(0, {'dataSize': 165})
    data_slice = dict(offset=32, length=40) if program == TOKEN else dict(offset=0, length=166)
    ans, why = rpc('getProgramAccounts', [program, dict(commitment='finalized', encoding='base64', withContext=True,
        dataSlice=data_slice, filters=filters)])
    try:
        if type(ans['context']['slot']) is not int or ans['context']['slot'] <= 0:
            raise ValueError
        rows = ans['value']
        if not isinstance(rows, list):
            raise ValueError
        owners, accounts = set(), set()
        for row in rows:
            addr, account = row['pubkey'], row['account']
            raw = base64.b64decode(account['data'][0], validate=True)
            if account['owner'] != program or RC._decode(addr) is None or addr in accounts:
                raise ValueError
            accounts.add(addr)
            if program == TOKEN_2022:
                # Extended token accounts carry AccountType::Account at byte 165. Mint and
                # multisig records sharing the prefix are not token accounts.
                if len(raw) < 165 or len(raw) == 166 and raw[165] != 2:
                    continue
                if len(raw) not in (165, 166) or raw[:32] != mint_raw or raw[108] not in (0, 1, 2):
                    raise ValueError
                if raw[108] == 0:
                    continue
                raw = raw[32:72]
            if len(raw) != 40:
                raise ValueError
            if int.from_bytes(raw[32:], 'little') > 0:
                owners.add(raw[:32])
    except (KeyError, TypeError, IndexError, ValueError):
        return None, why or 'holder_count_incomplete'
    return len(owners), None


def _holder_submit(source, method, params, timeout):
    status, doc = C._rpc(dict(HOLDER_RPCS)[source], method, params, timeout=timeout)
    error = doc.get('error') if isinstance(doc, dict) else None
    if status in (402, 403, 429) or isinstance(error, dict) and error.get('code') in (429, -32429):
        return None, 'provider_backoff'
    if status != 200 or not isinstance(doc, dict) or 'result' not in doc or error:
        code = error.get('code') if isinstance(error, dict) else None
        return None, f'provider_error:{code}' if type(code) is int else 'provider_unavailable'
    return doc['result'], None


def holder_observation(mint, program, path, *, clock=time.time, budget_s=5, submit=_holder_submit):
    """Share one timed observation across the feed, worker and order checks."""
    def fields(at, count, source, reason):
        return dict(holder_count=count, holder_count_at=at, holder_count_source=source,
                    holder_count_reason=reason, holder_count_version=2)

    if program not in (TOKEN, TOKEN_2022) or RC._decode(mint) is None:
        return fields(clock(), None, None, 'holder_count_program_unsupported')
    deadline = time.monotonic() + budget_s
    try:
        with closing(sqlite3.connect(Path(path).with_name('holder_counts.db'), timeout=.5)) as conn:
            conn.executescript(HOLDER_SCHEMA)
            now = clock()
            found = conn.execute('SELECT at,count,source,reason FROM holder_counts WHERE mint=? AND program=?',
                                 (mint, program)).fetchone()
            if found and 0 <= now - found[0] < (HOLDER_TTL if found[1] is not None else 12):
                return fields(*found)

            reason = 'holder_providers_paced'
            count = source = None
            for provider, _ in HOLDER_RPCS:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                now = clock()
                with conn:
                    reserved = conn.execute("""INSERT INTO holder_rpc_pace VALUES(?,?)
                        ON CONFLICT(provider) DO UPDATE SET next_at=excluded.next_at
                        WHERE holder_rpc_pace.next_at<=?""", (provider, now + C.PACE, now)).rowcount
                if not reserved:
                    continue
                count, reason = holder_count(lambda m, p: submit(provider, m, p, min(2., left)), mint, program)
                if reason == 'provider_backoff':
                    with conn:
                        conn.execute('UPDATE holder_rpc_pace SET next_at=max(next_at,?) WHERE provider=?',
                                     (clock() + C.STOP_429, provider))
                if count is not None:
                    source = provider
                    break
            at = clock()
            with conn:
                conn.execute("""INSERT INTO holder_counts VALUES(?,?,?,?,?,?)
                    ON CONFLICT(mint,program) DO UPDATE SET at=excluded.at,count=excluded.count,
                    source=excluded.source,reason=excluded.reason
                    WHERE excluded.at>=holder_counts.at AND (excluded.count IS NOT NULL OR
                    holder_counts.count IS NULL OR excluded.at-holder_counts.at>=?)""",
                    (mint, program, at, count, source, reason, HOLDER_TTL))
            row = conn.execute('SELECT at,count,source,reason FROM holder_counts WHERE mint=? AND program=?',(mint,program)).fetchone()
            return fields(*row)
    except (OSError, sqlite3.Error):
        return fields(clock(), None, None, 'holder_cache_unavailable')


def count_for_order(mint, token_program, path):
    if token_program is None and RC._decode(mint) is not None:
        acct, _ = _account(public_reader(path, budget=1, deadline_s=5), mint, 'jsonParsed')
        try:
            if acct['data']['parsed']['type'] == 'mint':
                token_program = acct['owner']
        except (TypeError, KeyError):
            pass
    found = holder_observation(mint, token_program, path)
    return found['holder_count'], found['holder_count_reason']


def enrich_ticket_holders(checks, mint, path, clock=time.time):
    program = (checks.get('token_safety') or {}).get('owner_program')
    checks.setdefault('holders', {}).update(holder_observation(mint, program, path, clock=clock))


def j7_order_evidence(mint, pool, path, now):
    """Resolve the public pair and collect Solana holder evidence before entry."""
    from . import feed, market

    started = time.monotonic()
    snap, at, why = market.read_pair(mint=mint, pool=pool, chain='solana')
    if not isinstance(snap, dict):
        return None, why or 'market_unknown'
    resolved = snap.get('pair')
    if RC._decode(resolved) is None or (pool is not None and pool != resolved):
        return None, 'pool_identity_unknown'
    rpc = public_reader(path, budget=6, deadline_s=max(0, 20 - (time.monotonic() - started)))
    net = SimpleNamespace(rpc=rpc)
    checks = feed.token_checks(net, time.time, mint, resolved, feed.DEFAULTS['holders_top10_kill_pct'])
    checks['holders'].pop('_book', None)
    holder = holder_observation(mint, checks['token_safety'].get('owner_program'), path,
                                budget_s=max(0, min(5, 20 - (time.monotonic() - started))))
    checks['holders'].update(holder)
    return dict(network_id='solana', mint=mint, pool=resolved, market=dict(snap, fetched_at=at), checks=checks), None


def bundle_share(buys, supply, *, complete):
    if not complete or type(supply) is not int or supply <= 0:
        return None
    if len({wallet for wallet, _ in buys}) < 2:
        return 0.
    total = sum(amount for _, amount in buys)
    return round(total * 100 / supply, 8) if 0 < total <= supply else None


def _account(rpc, address, encoding):
    doc, _ = rpc('getMultipleAccounts', [[address], dict(commitment='finalized', encoding=encoding)])
    try:
        slot = doc['context']['slot']
        return doc['value'][0], slot if type(slot) is int and slot > 0 else None
    except (TypeError, KeyError, IndexError):
        return None, None


def pool_facts(rpc, mint, pool):
    acct, _ = _account(rpc, pool, 'base64')
    try:
        raw = base64.b64decode(acct['data'][0], validate=True)
        if acct['owner'] != RC.PUMP_AMM or len(raw) < RC.POOL_KEYS_AT + 32*6 or raw[:8] != POOL_DISCRIMINATOR:
            return None
        key = lambda n: b58(raw[RC.POOL_KEYS_AT+32*n:RC.POOL_KEYS_AT+32*(n+1)])
        pair = key(1), key(2)
        if mint == RC.WSOL or set(pair) != {mint, RC.WSOL}:
            return None
        base, quote = (4, 5) if pair[0] == mint else (5, 4)
        return dict(creator=key(0), base_vault=key(base), quote_vault=key(quote))
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def _tx(rpc, signature):
    if not C._signature(signature):
        return None
    doc, _ = rpc('getTransaction', [signature,dict(commitment='finalized',encoding='jsonParsed',maxSupportedTransactionVersion=0)])
    return doc if isinstance(doc, dict) else None


def _launch_buys(rpc, mint, pool, facts):
    rows, _ = rpc('getSignaturesForAddress', [pool,dict(commitment='finalized',limit=SIGNATURE_LIMIT)])
    if not isinstance(rows,list) or not 0 < len(rows) < SIGNATURE_LIMIT or not all(isinstance(r,dict) and type(r.get('slot')) is int for r in rows):
        return {}
    slot = min(r['slot'] for r in rows)
    signatures = {r.get('signature') for r in rows if r['slot']==slot and r.get('err') is None}
    if not 0 < len(signatures) <= LAUNCH_TX_LIMIT or None in signatures:
        return {}
    buys, initialized = [], False
    for signature in sorted(signatures):
        tx = _tx(rpc,signature)
        try:
            if tx['slot'] != slot or tx['meta']['err'] is not None:
                return {}
            msg, meta = tx['transaction']['message'], tx['meta']
            keys = [k.get('pubkey') if isinstance(k,dict) else k for k in msg['accountKeys']]
            pool_ix = keys.index(pool)
            if meta['preBalances'][pool_ix] == 0 < meta['postBalances'][pool_ix]:
                initialized = True
                continue
            deltas = {}
            for label, sign in [('preTokenBalances',-1), ('postTokenBalances',1)]:
                for bal in meta[label]:
                    key = keys[bal['accountIndex']], bal['mint']
                    deltas[key] = deltas.get(key,0) + sign * int(bal['uiTokenAmount']['amount'])
            base = deltas.get((facts['base_vault'],mint),0)
            quote = deltas.get((facts['quote_vault'],RC.WSOL),0)
            if base < 0 < quote:
                owners = C._tx_summary(tx)['token_deltas_atomic']
                buyer = next((a['delta'] for a in owners if a['owner']==keys[0] and a['mint']==mint),0)
                if not RC._decode(keys[0]) or buyer <= 0 or buyer > -base:
                    return {}
                buys.append((keys[0],buyer))
        except (ValueError, KeyError, TypeError, IndexError):
            return {}
    if not initialized:
        return {}
    supply, _ = rpc('getTokenSupply',[mint,dict(commitment='finalized')])
    try:
        total = int(supply['value']['amount'])
    except (TypeError, KeyError, ValueError):
        return {}
    return dict(bundled_pct=bundle_share(buys,total,complete=True), bundle_slot=slot, bundle_wallets=sorted({a for a,_ in buys}))


def observe(rpc, mint, pool, prior):
    facts = pool_facts(rpc, mint, pool)
    if facts is None:
        return {}
    vault, slot = _account(rpc, facts['quote_vault'], 'jsonParsed')
    try:
        info = vault['data']['parsed']['info']
        if vault['owner'] == TOKEN and info['mint'] == RC.WSOL and info['owner'] == pool:
            facts.update(quote_atomic=int(info['tokenAmount']['amount']), reserve_slot=slot)
    except (ValueError, KeyError, TypeError):
        pass
    if prior.get('bundled_pct') is None:
        facts.update(_launch_buys(rpc,mint,pool,facts))
    net = SimpleNamespace(rpc=rpc)
    if not prior.get('funders'):
        largest, _ = rpc('getTokenLargestAccounts',[mint,dict(commitment='finalized')])
        rows = largest.get('value', []) if isinstance(largest,dict) else []
        accounts = _addresses([r.get('address') for r in rows[:4] if isinstance(r,dict)])
        owners, _ = rpc('getMultipleAccounts',[accounts,dict(commitment='finalized',encoding='jsonParsed')]) if accounts else (None,None)
        eligible = set()
        for row in (owners or {}).get('value', []) or []:
            try:
                info = row['data']['parsed']['info']
                if info['mint']==mint and RC.on_curve(info['owner']) is True and info['owner'] != pool:
                    eligible.add(info['owner'])
            except (TypeError,KeyError):
                continue
        facts['holder_wallets'] = sorted(eligible)
        creator = facts['creator']
        excluded = RC.known_funders() | {RC.SYSTEM_PROGRAM, RC.INCINERATOR}
        groups = defaultdict(list)
        attempted = resolved = 0
        for wallet in dict.fromkeys([creator,*sorted(eligible)[:3]]):
            if RC.on_curve(wallet) is not True:
                continue
            attempted += 1
            try:
                funder, state = RC.trace_first_funder(net,wallet,max_pages=1)
            except (RuntimeError,ValueError,KeyError,TypeError):
                continue
            if state == 'resolved':
                resolved += 1
                if funder not in excluded:
                    groups[funder].append(wallet)
                    if wallet == creator:
                        facts['creator_funder'] = funder
        facts['funding_trace'] = dict(state='unknown' if not resolved else 'partial' if resolved < attempted else 'known',
                                      attempted=attempted, resolved=resolved, scope='pool_creator_and_top_holder_sample')
        shared = sorted((f for f in groups if len(groups[f]) >= 2),key=lambda f:(-len(groups[f]),f))
        facts.update(funders=sorted(groups), top_funders=shared[:2], cluster_wallets=sorted({a for f in shared for a in groups[f]}),
                     funder=shared[0] if shared else facts.get('creator_funder'))
    return facts


def _j7_candidate(conn, path, now):
    from .market import read_pair

    try:
        with closing(_ro(path)) as j7:
            rows = j7.execute("""SELECT token FROM j7_signals WHERE chain='solana' AND side='buy' AND recv_at>=?
                                 GROUP BY token ORDER BY max(recv_at) DESC LIMIT 20""", (now - 3600,)).fetchall()
    except (OSError, sqlite3.Error):
        return None
    mint = next((m for m, in rows if RC._decode(m) is not None
                 and conn.execute('SELECT 1 FROM observations WHERE mint=? AND first_at>=?', (m, now - 3600)).fetchone() is None), None)
    if mint is None:
        return None
    pair, _, _ = read_pair(mint=mint)
    if isinstance(pair, dict) and RC._decode(pair.get('pair')) is not None:
        return mint, pair['pair']
    return None


def cycle(conn, desk_path, rpc, now, *, j7_path=None, clock=time.time):
    """One bounded observation. Revisit an older watched reserve for every new read."""
    with closing(_ro(desk_path)) as desk:
        tickets = desk.execute("""SELECT mint,pool FROM desk_tickets WHERE network_id='solana' AND pool IS NOT NULL
            AND stage='hard_filter' AND verdict='PASS' ORDER BY id DESC LIMIT 20""").fetchall()
        if desk.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='early_watch'").fetchone():
            tickets += desk.execute("""SELECT mint,pool FROM early_watch WHERE created_at>?
                                       ORDER BY next_at LIMIT 20""", (now - 3600,)).fetchall()
    watched = conn.execute("""SELECT mint,pool FROM observations WHERE drained_at IS NULL AND first_at>=? AND peak>=?
                               ORDER BY at LIMIT 20""", (now-86400,MIN_RESERVE)).fetchall()
    eligible = []
    for mint,pool in dict.fromkeys([*tickets,*watched]):
        if RC._decode(mint) is None or RC._decode(pool) is None:
            continue
        row = conn.execute('SELECT at,doc FROM observations WHERE mint=? AND pool=?',(mint,pool)).fetchone()
        eligible.append((row[0] if row else 0, mint, pool, json.loads(row[1]) if row else {}))
    # Prefer a due watch over new tickets so a flood cannot starve the drain confirmation.
    due = [r for r in eligible if (r[1],r[2]) in watched and now-r[0]>=180]
    copy = _j7_candidate(conn, j7_path, now) if not due and j7_path else None
    if copy is not None:
        mint, pool = copy
        prior = {}
    elif eligible:
        _, mint, pool, prior = min(due or eligible, key=lambda r:r[0])
    else:
        return False
    observed = observe(rpc, mint, pool, prior)
    record(conn, mint, pool, observed, clock())
    return True


def holder_cohort(path, after_id, limit=50):
    """Score actionable tickets from the first post-publish row, in publication order."""
    with closing(_ro(path)) as desk:
        rows = desk.execute("""SELECT id,inputs_json FROM desk_tickets WHERE id>? AND network_id='solana'
            AND stage='hard_filter' AND verdict='PASS' ORDER BY id LIMIT ?""", (after_id, limit)).fetchall()
    successes, versioned, failures = 0, 0, defaultdict(int)
    for _, raw in rows:
        holders = json.loads(raw).get('evidence', {}).get('checks', {}).get('holders', {})
        versioned += holders.get('holder_count_version') == 2
        if holders.get('holder_count_version') == 2 and type(holders.get('holder_count')) is int:
            successes += 1
        else:
            failures[holders.get('holder_count_reason') or 'not_recorded'] += 1
    return dict(after_id=after_id, through_id=rows[-1][0] if rows else None, n=len(rows), versioned=versioned,
                known=successes, failures=dict(failures), complete=len(rows) == limit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--holder-cohort-after', type=int)
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
    if args.holder_cohort_after is not None:
        print(json.dumps(holder_cohort(cfg['desk_db'], args.holder_cohort_after)))
        return
    path = config_path(cfg,cfg['desk_db'])
    j7_path = cfg.get('j7_db') or Path(cfg['desk_db']).with_name('j7.db')
    with Path(str(path) + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(connect(path)) as conn:
            copy_turn = True
            while True:
                try:
                    cycle(conn, cfg['desk_db'], public_reader(path), time.time(), j7_path=j7_path if copy_turn else None)
                except (OSError, sqlite3.Error, ValueError):
                    logging.exception('cluster observation failed')
                copy_turn = not copy_turn
                if args.once:
                    return
                time.sleep(30)


if __name__ == '__main__':
    main()
