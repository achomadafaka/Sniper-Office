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
from .onchain import b58

TOKEN = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
PUBLIC_RPC = 'https://api.mainnet-beta.solana.com'
POOL_DISCRIMINATOR = hashlib.sha256(b'account:Pool').digest()[:8]
MIN_RESERVE = 10_000_000_000
DRAIN_RESERVE = 10_000_000
SIGNATURE_LIMIT = 40
LAUNCH_TX_LIMIT = 5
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
"""


def config_path(cfg, desk_path):
    return Path(cfg.get('cluster_watch_db') or Path(desk_path).with_name('cluster_watch.db'))


def _ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)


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
                 funder=None, known_group_hit=None, creator_prior_launches=None, creator_prior_rugs=None, blacklist_hits=[])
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
                blacklist_hits=blacklisted,
                note='Pool creator and confirmed reserve depletion, not proof of token authorship or fraud. Creator history is Office-observed only.')


def entry_checks(path, network, mint, pool, now):
    doc = report(path, mint, pool, now) if network == 'solana' else {}
    return dict(blacklist=dict(hits=doc.get('blacklist_hits', [])), bundle=dict(bundled_pct=doc.get('bundled_pct')))


class PublicChain(C.ChainData):
    methods = C.METHODS | {'getProgramAccounts', 'getAccountInfo'}

    def __init__(self, path, deadline):
        def fetch(url, method, params):
            left = deadline - time.monotonic()
            return C._rpc(url, method, params, timeout=min(C.TIMEOUT, left)) if left > 0 else (None, None)
        super().__init__(path, lambda: PUBLIC_RPC, rpc=fetch)


def public_reader(path, *, budget=14, deadline_s=36):
    deadline = time.monotonic() + deadline_s
    client = PublicChain(Path(path).with_name('cluster_public_rpc.db'), deadline)
    def rpc(method, params):
        nonlocal budget
        if not budget:
            return None, 'cluster_rpc_budget'
        budget -= 1
        try:
            data, _, _ = client._paced_call(method, params, deadline, [], ttl=C.FINAL_TTL if method == 'getTransaction' else 60 if method == 'getProgramAccounts' else 0)
            return data, None
        except (C._Refused, sqlite3.Error, OSError) as exc:
            return None, exc.reason if isinstance(exc,C._Refused) else 'cluster_rpc_cache_unavailable'
    return rpc


def holder_count(rpc, mint, program):
    """Count unique positive-balance token owners, not token accounts."""
    if program != TOKEN or RC._decode(mint) is None:
        return None, 'holder_count_program_unsupported'
    ans, why = rpc('getProgramAccounts', [TOKEN, dict(commitment='finalized', encoding='base64', withContext=True,
        dataSlice=dict(offset=32, length=40), filters=[{'dataSize': 165}, {'memcmp': {'offset': 0, 'bytes': mint}}])])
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
            if account['owner'] != TOKEN or len(raw) != 40 or RC._decode(addr) is None or addr in accounts:
                raise ValueError
            accounts.add(addr)
            if int.from_bytes(raw[32:], 'little') > 0:
                owners.add(raw[:32])
    except (KeyError, TypeError, IndexError, ValueError):
        return None, why or 'holder_count_incomplete'
    return len(owners), None


def count_for_order(mint, token_program, path):
    rpc = public_reader(path, budget=2, deadline_s=12)
    if token_program is None and RC._decode(mint) is not None:
        acct, _ = _account(rpc, mint, 'jsonParsed')
        try:
            if acct['data']['parsed']['type'] == 'mint':
                token_program = acct['owner']
        except (TypeError, KeyError):
            pass
    return holder_count(rpc, mint, token_program)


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
    n, count_why = holder_count(rpc, mint, checks['token_safety'].get('owner_program'))
    checks['holders'].update(holder_count=n, holder_count_reason=count_why)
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
        for wallet in dict.fromkeys([creator,*sorted(eligible)[:3]]):
            if RC.on_curve(wallet) is not True:
                continue
            try:
                funder, state = RC.trace_first_funder(net,wallet,max_pages=1)
            except (RuntimeError,ValueError,KeyError,TypeError):
                continue
            if state=='resolved' and funder not in excluded:
                groups[funder].append(wallet)
                if wallet == creator:
                    facts['creator_funder'] = funder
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--once',action='store_true')
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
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
