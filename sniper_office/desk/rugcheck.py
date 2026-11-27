"""Rug detectors for the hard filter, adapted from the source project's proven ones (nothing imported from it): the check row, PumpSwap LP custody, the on-curve test and the program-owner lookup
for wallet-only holder concentration, and the funder cluster. Every function answers a check row (status pass/kill/unknown + reason); a read that fails is unknown, never pass.

RPC cost per mint (read-only methods through feed.Net.rpc): LP up to 3 calls (pool, largest account addresses, one consistent snapshot); holders +1 (owner programs);
cluster up to 2 signature pages and one transaction per traced owner over the top-20 wallets, run last and only when every other check would pass."""
import base64
import json
from pathlib import Path
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from .onchain import B58 as B58_ALPHABET, WSOL, b58, decode_pool

PUMP_AMM = 'pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA'
SYSTEM_PROGRAM = '11111111111111111111111111111111'
INCINERATOR = '1nc1nerator11111111111111111111111111111111'
POOL_PROGRAMS = frozenset({
    'pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA',   # PumpSwap AMM
    '6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P',   # pump.fun bonding curve
    'LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo',   # Meteora DLMM
    'cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG',   # Meteora DAMM v2
    'Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB',  # Meteora dynamic AMM
    'dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN',   # Meteora dynamic bonding curve
    '675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8',  # Raydium AMM v4
    'CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C',  # Raydium CPMM
    'CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK',  # Raydium CLMM
    'LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj',   # Raydium LaunchLab (Bonk)
    'whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc',   # Orca Whirlpool
})
POOL_KEYS_AT = 11      # discriminator 8, bump 1, index 2; then creator, base mint, quote mint, lp mint, two vaults, lp_supply u64
TOKEN_PROGRAMS = frozenset({'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'})
MIN_LP_PROOF_WSOL = 1_000_000  # 0.001 SOL; a dust reserve does not prove liquidity survived a burn
MAX_PAGES = 2          # signature pages per funder trace: an owner with more than 1000 * MAX_PAGES signatures is 'deep', unresolved
KNOWN_FUNDERS_PATH = Path(__file__).with_name('cluster_known_funders.json')
P25519 = 2 ** 255 - 19
D25519 = -121665 * pow(121666, -1, P25519) % P25519


def check(status, reason, source, fetched_at, **values):
    return dict(status=status, reason=reason, source=source, fetched_at=fetched_at, **values)


def _decode(address):
    """The 32 bytes of a base58 address, or None."""
    if not isinstance(address, str) or not 32 <= len(address) <= 44 or any(c not in B58_ALPHABET for c in address):
        return None
    n = 0
    for c in address:
        n = n * 58 + B58_ALPHABET.index(c)
    raw = (b'\0' * (len(address) - len(address.lstrip('1')))) + n.to_bytes((n.bit_length() + 7) // 8, 'big')
    return raw if len(raw) == 32 else None


def on_curve(address):
    """True for an ed25519 key (a wallet), False for an off-curve address (a PDA), None when unparseable. Pure python point decompression, so no solders dependency."""
    raw = _decode(address)
    if raw is None:
        return None
    y = int.from_bytes(raw, 'little') & (2 ** 255 - 1)
    if y >= P25519:
        return False
    x2 = (y * y - 1) * pow(D25519 * y * y + 1, -1, P25519) % P25519
    return x2 == 0 or pow(x2, (P25519 - 1) // 2, P25519) == 1


def known_funders():
    """Shared infrastructure funders (exchange hot wallets, a co-signer): an owner they funded is resolved but joins no cluster. The committed file, never a live label."""
    return frozenset(json.loads(KNOWN_FUNDERS_PATH.read_bytes())['addresses'])


# ---- PumpSwap LP custody -------------------------------------------------------------------------------------------------------------------------------------------------

def _rpc_slot(result):
    context = result.get('context') if isinstance(result, dict) else None
    slot = context.get('slot') if isinstance(context, dict) else None
    return slot if type(slot) is int and slot > 0 else None


def _lp_pool(account):
    if not isinstance(account, dict):
        return None, 'lp_pool_missing'
    if account.get('owner') != PUMP_AMM:
        return None, 'lp_pool_not_pumpswap'
    data = account.get('data')
    if not isinstance(data, list) or len(data) != 2 or data[1] != 'base64':
        return None, 'lp_pool_unreadable'
    try:
        raw = base64.b64decode(data[0], validate=True)
    except (TypeError, ValueError):
        return None, 'lp_pool_unreadable'
    decoded = decode_pool('pumpswap', raw)
    if decoded is None:
        return None, 'lp_pool_unreadable'
    creator = b58(raw[POOL_KEYS_AT:POOL_KEYS_AT + 32])
    lp_mint = b58(raw[107:139])
    if SYSTEM_PROGRAM in (creator, lp_mint, *decoded['vaults']):
        return None, 'lp_pool_unreadable'
    return dict(decoded, creator=creator, lp_mint=lp_mint, tracked=int.from_bytes(raw[203:211], 'little')), None


def _lp_token_info(account, kind):
    owner = account.get('owner') if isinstance(account, dict) else None
    if not isinstance(owner, str) or owner not in TOKEN_PROGRAMS:
        return {}
    data = account.get('data')
    parsed = data.get('parsed') if isinstance(data, dict) else None
    info = parsed.get('info') if isinstance(parsed, dict) and parsed.get('type') == kind else None
    return info if isinstance(info, dict) else {}


def _atomic(value):
    if not isinstance(value, str) or len(value) > 20 or not value.isascii() or not value.isdecimal():
        return None
    amount = int(value)
    return amount if amount < 2**64 else None


def _lp_balance(account, mint, owner=None):
    info = _lp_token_info(account, 'account')
    token_amount = info.get('tokenAmount')
    if info.get('mint') != mint or info.get('state') != 'initialized' or (owner is not None and info.get('owner') != owner):
        return None, info
    return _atomic(token_amount.get('amount')) if isinstance(token_amount, dict) else None, info


def _only_extensions(info, allowed):
    extensions = info.get('extensions', [])
    return isinstance(extensions, list) and all(isinstance(ext, dict) and ext.get('extension') in allowed for ext in extensions)


def lp_check(net, clock, pair, mint, pool):
    """Check the exact pool, reserves and LP balances. Top-account enumeration can give a lower bound for creator custody."""
    src = 'rpc:pumpswap_pool'
    if str(pair.get('dexId') or '') != 'pumpswap':
        return check('unknown', 'lp_reader_not_available', 'none', clock())
    facts = {}

    def result(status, reason, custody='unverified'):
        return check(status, reason, src, clock(), custody=custody, **facts)

    config = dict(commitment='confirmed')
    initial, why = net.rpc('getAccountInfo', [pool, dict(config, encoding='base64')])
    if why or not isinstance(initial, dict):
        return result('unknown', why or 'lp_pool_unreadable')
    state, why = _lp_pool(initial.get('value'))
    if why:
        return result('unknown', why)
    base, quote = state['base'], state['quote']
    if base == quote or {base, quote} != {mint, WSOL}:
        return result('unknown', 'lp_pool_mismatch')
    first_slot = _rpc_slot(initial)
    if first_slot is None:
        return result('unknown', 'lp_pool_slot_unknown')
    creator, lp_mint = state['creator'], state['lp_mint']
    pool_keys = [pool, lp_mint, *state['vaults']]
    largest, _ = net.rpc('getTokenLargestAccounts', [lp_mint, config])
    rows = largest.get('value') if isinstance(largest, dict) else None
    addresses = dict.fromkeys(row['address'] for row in rows[:20] if isinstance(row, dict)
                              and _decode(row.get('address')) is not None and row['address'] not in pool_keys) if isinstance(rows, list) else {}
    min_slot = max(first_slot, _rpc_slot(largest) or first_slot)
    snapshot, why = net.rpc('getMultipleAccounts', [pool_keys + list(addresses), dict(config, encoding='jsonParsed', minContextSlot=min_slot)])
    values = snapshot.get('value') if isinstance(snapshot, dict) else None
    slot = _rpc_slot(snapshot)
    if slot is None or slot < min_slot or not isinstance(values, list) or len(values) != len(pool_keys) + len(addresses):
        return result('unknown', why or 'lp_snapshot_unusable')
    current, why = _lp_pool(values[0])
    if why or any(current[key] != state[key] for key in ('creator', 'lp_mint', 'base', 'quote', 'vaults')):
        return result('unknown', why or 'lp_pool_changed')
    lp_info = _lp_token_info(values[1], 'mint')
    supply, tracked = _atomic(lp_info.get('supply')), current['tracked']
    if supply is None or supply > tracked:
        return result('unknown', 'lp_supply_unusable')
    base_amount, _ = _lp_balance(values[2], base, pool)
    quote_amount, _ = _lp_balance(values[3], quote, pool)
    wsol, token = (base_amount, quote_amount) if base == WSOL else (quote_amount, base_amount)
    facts.update(creator=creator, lp_mint=lp_mint, lp_supply_atomic=supply, pool_lp_supply_atomic=tracked,
                 slot=slot, wsol_reserve_lamports=wsol, token_reserve_atomic=token, wsol_side='base' if base == WSOL else 'quote')
    if supply == 0:
        if wsol is None or token is None:
            return result('unknown', 'lp_vaults_unreadable', 'no_outstanding')
        if wsol < MIN_LP_PROOF_WSOL or not token:
            return result('unknown', 'lp_reserves_depleted', 'no_outstanding')
        return result('pass', 'lp_burned', 'burned') if tracked else result('unknown', 'lp_burn_unproven', 'no_outstanding')

    balances = [(amount, info) for account in values[4:] if isinstance(account, dict) and account.get('owner') == values[1]['owner']
                for amount, info in [_lp_balance(account, lp_mint)] if amount is not None and _decode(info.get('owner')) is not None]
    observed = sum(amount for amount, _ in balances)
    if observed > supply:
        return result('unknown', 'lp_holder_snapshot_inconsistent')
    creator_balance = sum(amount for amount, info in balances if info['owner'] == creator)
    facts.update(creator_lp_atomic=creator_balance, creator_lp_pct=100 * creator_balance / supply,
                 creator_reserve_pct=100 * creator_balance / tracked, creator_lp_pct_is_lower_bound=observed < supply)
    if creator_balance:
        return result('kill', 'lp_held_by_creator', 'unlocked')
    locked = sum(amount for amount, info in balances if info['owner'] == INCINERATOR and not info.get('delegate')
                 and _only_extensions(info, ('immutableOwner',)))
    if locked == supply and _only_extensions(lp_info, ('metadataPointer', 'tokenMetadata')):
        return result('pass', 'lp_locked_in_incinerator', 'locked')
    return result('unknown', 'lp_outstanding_holder_unproven' if balances else 'lp_holder_unreadable')


# ---- holder book: program-owned owners are not holders -------------------------------------------------------------------------------------------------------------------

def owner_exclusions(net, owners):
    """({owner: exclusion reason or None}, why). A wallet is owned by the System Program; a pool vault authority or a curve is owned by its program; the incinerator holds burned supply. An owner
    with no account is a wallet only when its address is on the ed25519 curve; off-curve with no account, or a row missing from the answer, cannot be classified (why 'owner_program_unknown')."""
    out = {o: 'incinerator' for o in owners if o == INCINERATOR}
    todo = sorted(set(owners) - set(out))
    if todo:
        res, why = net.rpc('getMultipleAccounts', [todo, dict(encoding='jsonParsed')])
        vals = (res or {}).get('value') if isinstance(res, dict) else None
        if not isinstance(vals, list) or len(vals) != len(todo):
            return None, why or 'owner_programs_unreadable'
        for owner, v in zip(todo, vals):
            if v is None:
                if on_curve(owner) is not True:
                    return None, 'owner_program_unknown'
                out[owner] = None
            elif isinstance(v, dict) and isinstance(v.get('owner'), str) and v['owner']:
                # Only a PDA (off-curve) of a vetted pool or launchpad program is a vault or curve. A key that can sign stays a holder whatever program owns its
                # account, and a PDA of any other program (a locker, a creator's own program) is held supply too: excluding it would hide concentration.
                out[owner] = 'program_account:' + v['owner'] if v['owner'] in POOL_PROGRAMS and on_curve(owner) is False else None
            else:
                return None, 'owner_program_unknown'
    return out, None


# ---- funder cluster ------------------------------------------------------------------------------------------------------------------------------------------------------

CLUSTERED_LIMIT = (25, 100)     # clustered supply >= 25% of the attempted book
TOP_FUNDER_LIMIT = (50, 100)    # largest shared funder group >= 50%
MIN_ELIGIBLE_OWNERS = 4         # fewer: the thin-book rule, only a funder shared by two or more owners counts


class ClusterQuota(RuntimeError):
    """The research RPC rate-limited a funder trace."""


class ClusterTraceError(RuntimeError):
    """Fixed reason for a failed history or transaction read."""


def decide_cluster(owners, *, trace_fn, known=frozenset(), workers=8, deadline_s=12., clock=time.monotonic,
                   top_funder_limit=TOP_FUNDER_LIMIT, top_funder_strict=False):
    """-> (allowed, reason, metrics). `owners` = [(owner, atomic balance)]. Port of the source's supply-weighted cluster admission with its desk settings (thin-book rule, early allow on the exact
    bound of the unresolved supply, shared-infrastructure funders excluded). Limits are exact integer ratios. Allowed only on a full or provably sufficient resolution; every other end is
    unknown (deadline, quota, trace error, unresolved owner) except the two blocks, cluster_share_high and cluster_top_funder_high."""
    balances = {}
    for owner, bal in owners:
        if bal > 0:
            balances[owner] = balances.get(owner, 0) + bal
    attempted, funders = sum(balances.values()), {}
    unresolved = {}
    thin = len(balances) < MIN_ELIGIBLE_OWNERS

    def metrics():
        found = {}
        for o, f in funders.items():
            if f not in known:
                found.setdefault(f, []).append(o)
        if thin:
            found = {f: g for f, g in found.items() if len(g) >= 2}
        return dict(attempted_supply=attempted, eligible=len(balances), resolved=len(funders), resolved_supply=sum(balances[o] for o in funders),
                    clustered_supply=sum(balances[o] for g in found.values() if len(g) >= 2 for o in g), largest_funder_supply=max((sum(balances[o] for o in g) for g in found.values()), default=0),
                    excluded_known_funders=sum(1 for f in funders.values() if f in known),
                    trace_unresolved_reasons=dict(unresolved))

    def final(reason, allowed=False):
        return allowed, reason, metrics()

    over = lambda part, limit: part * limit[1] >= attempted * limit[0]

    def top_over(part):
        share, limit = part * top_funder_limit[1], attempted * top_funder_limit[0]
        return share > limit if top_funder_strict else share >= limit

    def block():
        m = metrics()
        if over(m['clustered_supply'], CLUSTERED_LIMIT):
            return final('cluster_share_high')
        if top_over(m['largest_funder_supply']):
            return final('cluster_top_funder_high')

    def bound_allows():
        """True when the unresolved supply cannot push either limit whatever its funders are: all of it joins the largest group (top), each open owner turns a different singleton into a cluster."""
        sums, sizes = {}, {}
        for o, f in funders.items():
            if f not in known:
                sums[f], sizes[f] = sums.get(f, 0) + balances[o], sizes.get(f, 0) + 1
        open_owners = [o for o in balances if o not in funders]
        joinable = sum(balances[o] for o in open_owners) if (len(open_owners) >= 2 or sums) else 0
        singles = sorted((v for f, v in sums.items() if sizes[f] == 1), reverse=True)
        shared_top = max((v for f, v in sums.items() if sizes[f] >= 2), default=0)
        top = max(shared_top if thin else max(sums.values(), default=0), singles[0] if singles else 0) + joinable
        clustered = sum(v for f, v in sums.items() if sizes[f] >= 2) + joinable + (sum(singles[:len(open_owners)]) if joinable else 0)
        return not over(clustered, CLUSTERED_LIMIT) and not top_over(top)

    def early():
        if len(funders) < len(balances) and bound_allows():
            return final('pass_thin_bound' if thin else 'allowed_bound', allowed=True)

    if not balances:
        return final('cluster_no_holders')
    done = block() or early()
    if done:
        return done
    todo = sorted(balances, key=balances.get, reverse=True)
    stop, started = threading.Event(), clock()
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        while todo:
            remaining = deadline_s - (clock() - started)
            if remaining <= 0:
                return final('cluster_unknown_deadline')
            batch, todo = todo[:max(1, workers)], todo[max(1, workers):]
            futures = {pool.submit(trace_fn, o, stop.is_set): o for o in batch}
            finished, pending = wait(futures, timeout=remaining)
            if pending:
                return final('cluster_unknown_deadline')
            for future in finished:
                try:
                    funder, status = future.result()
                except ClusterQuota:
                    unresolved['rpc_rate_limited'] = 1
                    return final('cluster_unknown_quota')
                except ClusterTraceError as exc:
                    unresolved[str(exc)] = 1
                    return final('cluster_unknown_trace_error')
                except Exception:
                    unresolved['trace_error'] = 1
                    return final('cluster_unknown_trace_error')
                if status == 'resolved' and funder:
                    funders[futures[future]] = funder
                else:
                    unresolved[status] = unresolved.get(status, 0) + 1
            done = block() or early()
            if done:
                return done
    finally:
        stop.set()      # a trace in flight stops at its next page: nothing outside it can end it
        pool.shutdown(wait=False, cancel_futures=True)
    if len(funders) != len(balances):
        return final('cluster_unknown_unresolved')
    return final('pass_thin_owners' if thin else 'allowed', allowed=True)


def wrap_close_funder(instructions, owner):
    """The payer that funded `owner` through a closed wrapped-SOL account in these instructions, or None. Pure."""
    def info(ix):
        parsed = ix.get('parsed')
        return (parsed.get('type'), parsed.get('info') or {}) if isinstance(parsed, dict) else (None, {})
    closed = {i.get('account') for ix in instructions for kind, i in [info(ix)] if kind == 'closeAccount' and i.get('destination') == owner}
    credits = []
    for ix in instructions:
        kind, i = info(ix)
        dest = i.get('newAccount') if kind in ('createAccount', 'createAccountWithSeed') else i.get('destination') if kind == 'transfer' else None
        lamports = i.get('lamports')
        if dest in closed and i.get('source') and type(lamports) is int and lamports > 0:
            credits.append((lamports, i['source']))
    best = max(credits)[1] if credits else None
    return best if best and _decode(best) and best != owner else None


def trace_first_funder(net, owner, should_stop=None, max_pages=MAX_PAGES):
    """Return the first funder and the legacy trace status used by the watcher."""
    funder, status = _trace_first_funder(net, owner, should_stop, max_pages)
    return funder, {'resolved': 'resolved', 'depth_cap': 'deep', 'aborted': 'aborted'}.get(status, 'unresolved')


def _trace_first_funder(net, owner, should_stop=None, max_pages=MAX_PAGES):
    """Read the same bounded first-transaction proof and retain the unresolved reason."""
    def call(method, params, unavailable):
        res, why = net.rpc(method, params)
        if why == 'rate_limited':
            raise ClusterQuota(why)
        if why:
            raise ClusterTraceError(unavailable)
        return res
    before, earliest, candidate, err = None, None, None, None
    for _ in range(max_pages):
        if should_stop is not None and should_stop():
            return None, 'aborted'
        params = [owner, dict(limit=1000, **(dict(before=before) if before else {}))]
        rows = call('getSignaturesForAddress', params, 'history_rpc_unavailable')
        if not isinstance(rows, list):
            raise ClusterTraceError('history_unparseable')
        if not rows:
            earliest = candidate
            break
        oldest = rows[-1]
        if not isinstance(oldest, dict) or not isinstance(oldest.get('signature'), str) or not oldest['signature']:
            raise ClusterTraceError('history_unparseable')
        candidate, err = oldest['signature'], oldest.get('err')
        if len(rows) < 1000:
            earliest = candidate
            break
        before = candidate
    else:
        return None, 'depth_cap'
    if not earliest:
        return None, 'history_empty'
    if err is not None:
        return None, 'first_tx_failed'
    if should_stop is not None and should_stop():
        return None, 'interrupted'
    tx = call('getTransaction', [earliest, dict(encoding='jsonParsed', maxSupportedTransactionVersion=1)],
              'first_tx_rpc_unavailable')
    meta = tx.get('meta') if isinstance(tx, dict) else None
    if not isinstance(meta, dict):
        return None, 'first_tx_unproven'
    if meta.get('err') is not None:
        return None, 'first_tx_failed'
    try:
        instructions = list(tx['transaction']['message'].get('instructions') or [])
        for group in meta.get('innerInstructions') or []:
            instructions.extend(group.get('instructions') or [])
        for ix in instructions:
            parsed = ix.get('parsed')
            info = (parsed.get('info') or {}) if isinstance(parsed, dict) else {}
            if isinstance(parsed, dict) and parsed.get('type') in ('transfer', 'createAccount') and (info.get('destination') if parsed['type'] == 'transfer' else info.get('newAccount')) == owner:
                if _decode(info.get('source')) is None or info['source'] == owner:
                    break       # not a funder identity: fall through to the wrap rule
                return info['source'], 'resolved'
        wrapped = wrap_close_funder(instructions, owner)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ClusterTraceError('first_tx_unparseable') from exc
    return (wrapped, 'resolved') if wrapped else (None, 'first_tx_funding_unproven')


def cluster_check(net, clock, book, cfg):
    """The cluster check from `book` = {owner wallet: atomic balance} (program-owned and burned owners already removed). kill on a shared-funder share or a top funder over the limits; pass on a
    full or provably sufficient resolution; unknown otherwise. Hard deadline cfg['cluster_deadline_s'], a pool of cfg['cluster_workers'] threads."""
    allowed, reason, metrics = decide_cluster(list(book.items()), trace_fn=lambda o, stop: _trace_first_funder(net, o, stop), known=known_funders(),
                                              workers=cfg['cluster_workers'], deadline_s=cfg['cluster_deadline_s'])
    attempted = metrics['attempted_supply'] or 1
    shares = dict(clustered_pct=round(metrics['clustered_supply'] / attempted * 100., 4), top_funder_pct=round(metrics['largest_funder_supply'] / attempted * 100., 4))
    status = 'pass' if allowed else 'kill' if reason in ('cluster_share_high', 'cluster_top_funder_high') else 'unknown'
    return check(status, reason, 'rpc:funder_trace', clock(), **shares, **metrics,
                 coverage='complete' if metrics['resolved'] == metrics['eligible'] and metrics['eligible'] else 'incomplete',
                 seller_basis=dict(state='unknown', reason='seller_cost_basis_not_collected'))
