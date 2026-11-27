"""Bounded, read-only Solana funder tracing for the cluster shadow."""

from contextlib import closing
from pathlib import Path
import sqlite3
import time

from . import rugcheck

DEFAULT_PAGES = 4
DEFAULT_TRANSACTIONS = 2
PAGE_SIZE = 1000
COMPUTE_BUDGET = 'ComputeBudget111111111111111111111111111111'
SYSTEM_CREDITS = {'transfer': 'destination', 'transferWithSeed': 'destination',
                  'createAccount': 'newAccount', 'createAccountWithSeed': 'newAccount'}
CACHE = '''CREATE TABLE IF NOT EXISTS resolved_funders_v2 (
    wallet TEXT PRIMARY KEY, funder TEXT NOT NULL, signature TEXT NOT NULL,
    slot INTEGER NOT NULL, read_at REAL NOT NULL)'''


def _cached(path, wallet):
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.5)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resolved_funders_v2'").fetchone():
            return None
        return conn.execute('SELECT funder,signature,slot,read_at FROM resolved_funders_v2 WHERE wallet=?',
                            (wallet,)).fetchone()


def _remember(path, wallet, proof):
    with closing(sqlite3.connect(path, timeout=.5)) as conn, conn:
        conn.execute(CACHE)
        conn.execute('INSERT OR IGNORE INTO resolved_funders_v2 VALUES(?,?,?,?,?)', (wallet, *proof))
        existing = conn.execute('SELECT funder,signature,slot,read_at FROM resolved_funders_v2 WHERE wallet=?',
                                (wallet,)).fetchone()
        return existing if existing[:3] == proof[:3] else None


def _wallet_balances(message, meta, wallet):
    keys, before, after = message.get('accountKeys'), meta.get('preBalances'), meta.get('postBalances')
    if not all(isinstance(values, list) for values in (keys, before, after)) or not len(keys) == len(before) == len(after):
        return None
    slots = [i for i, key in enumerate(keys) if (key.get('pubkey') if isinstance(key, dict) else key) == wallet]
    if len(slots) != 1:
        return None
    i = slots[0]
    return (before[i], after[i]) if type(before[i]) is type(after[i]) is int and min(before[i], after[i]) >= 0 else None


def _interpret(tx, signature, slot, wallet):
    """A unique native credit, or absence of effect proved by the entire instruction set."""
    if not isinstance(tx, dict) or type(tx.get('slot')) is not int or tx['slot'] != slot:
        return None, 'first_tx_unproven'
    meta, body = tx.get('meta'), tx.get('transaction')
    if not isinstance(meta, dict) or 'err' not in meta or meta['err'] is not None or not isinstance(body, dict):
        return None, 'first_tx_unproven'
    signatures, message = body.get('signatures'), body.get('message')
    if not isinstance(signatures, list) or not signatures or signatures[0] != signature or not isinstance(message, dict):
        return None, 'first_tx_unproven'
    top, inner = message.get('instructions'), meta.get('innerInstructions')
    balances = _wallet_balances(message, meta, wallet)
    if balances is None or balances[0] != 0:
        return None, 'first_tx_balance_unproven'
    if not isinstance(top, list) or not isinstance(inner, list):
        return None, 'first_tx_unparseable'
    instructions = list(top)
    for group in inner:
        if not isinstance(group, dict) or not isinstance(group.get('instructions'), list):
            return None, 'first_tx_unparseable'
        instructions.extend(group['instructions'])
    funders, net_credit = set(), 0
    for ix in instructions:
        program = ix.get('programId') if isinstance(ix, dict) else None
        if program == COMPUTE_BUDGET:
            continue
        parsed = ix.get('parsed') if program == rugcheck.SYSTEM_PROGRAM else None
        kind = parsed.get('type') if isinstance(parsed, dict) else None
        info = parsed.get('info') if isinstance(kind, str) and kind in SYSTEM_CREDITS else None
        if not isinstance(info, dict) or type(info.get('lamports')) is not int or info['lamports'] <= 0:
            return None, 'first_tx_funding_unproven'
        source, destination = info.get('source'), info.get(SYSTEM_CREDITS[kind])
        if rugcheck._decode(source) is None or rugcheck._decode(destination) is None:
            return None, 'first_tx_funding_unproven'
        if destination == wallet and source != wallet:
            funders.add(source)
            net_credit += info['lamports']
        elif source == wallet and destination != wallet:
            net_credit -= info['lamports']
    if net_credit != balances[1]:
        return None, 'first_tx_balance_unproven'
    if len(funders) > 1:
        return None, 'first_tx_funder_ambiguous'
    if funders and net_credit > 0:
        return funders.pop(), None
    if not funders:
        return None, 'no_effect'
    return None, 'first_tx_funding_unproven'


class _Unresolved(Exception):
    pass


def trace(net, wallet, *, cache_path, should_stop=None, max_pages=DEFAULT_PAGES,
          max_transactions=DEFAULT_TRANSACTIONS, clock=time.time):
    """Trace one wallet. Only independently identified native credits enter the shadow cache."""
    if (type(max_pages) is not int or not 1 <= max_pages <= DEFAULT_PAGES or
            type(max_transactions) is not int or not 1 <= max_transactions <= DEFAULT_TRANSACTIONS):
        raise ValueError('funder_trace_bounds')
    path = Path(cache_path)
    calls = 0

    def result(reason=None, proof=None, *, cache_hit=False):
        funder, signature, slot, at = proof or (None, None, None, None)
        return dict(status='resolved' if proof else 'unresolved', wallet=wallet, reason=reason, funder=funder,
                    signature=signature, slot=slot, read_at=at, cache_hit=cache_hit, rpc_calls=0 if cache_hit else calls)

    def rpc(method, params):
        nonlocal calls
        if should_stop is not None and should_stop():
            raise _Unresolved('trace_deadline')
        calls += 1
        data, why = net.rpc(method, params)
        if should_stop is not None and should_stop():
            raise _Unresolved('trace_deadline')
        if why:
            raise _Unresolved('rpc_rate_limited' if why == 'rate_limited' else 'rpc_unavailable')
        return data

    if rugcheck._decode(wallet) is None:
        return result('wallet_invalid')
    try:
        if proof := _cached(path, wallet):
            return result(proof=proof, cache_hit=True)
        rows, seen, before = [], set(), None
        for _ in range(max_pages):
            options = dict(limit=PAGE_SIZE, commitment='finalized')
            if before is not None:
                options['before'] = before
            page = rpc('getSignaturesForAddress', [wallet, options])
            if not isinstance(page, list) or len(page) > PAGE_SIZE:
                return result('history_unparseable')
            for row in page:
                signature = row.get('signature') if isinstance(row, dict) else None
                if (not isinstance(signature, str) or not signature or len(signature) > 128 or signature in seen
                        or type(row.get('slot')) is not int or row['slot'] <= 0 or 'err' not in row
                        or (rows and row['slot'] > rows[-1][1])):
                    return result('history_unparseable')
                rows.append((signature, row['slot'], row['err']))
                seen.add(signature)
            if len(page) < PAGE_SIZE:
                break
            before = rows[-1][0]
        else:
            return result('depth_cap')
        if not rows:
            return result('history_empty')
        checked = 0
        for signature, slot, error in reversed(rows):
            if error is not None:
                continue  # finalized signature status proves the transaction failed
            if checked == max_transactions:
                return result('transaction_cap')
            checked += 1
            tx = rpc('getTransaction', [signature, dict(encoding='jsonParsed', commitment='finalized',
                                                       maxSupportedTransactionVersion=0)])
            funder, reason = _interpret(tx, signature, slot, wallet)
            if funder:
                proof = _remember(path, wallet, (funder, signature, slot, clock()))
                return result(proof=proof) if proof is not None else result('cache_conflict')
            if reason != 'no_effect':
                return result(reason)
        return result('funding_unproven')
    except _Unresolved as exc:
        return result(str(exc))
    except (OSError, sqlite3.Error):
        return result('cache_or_transport_unavailable')
