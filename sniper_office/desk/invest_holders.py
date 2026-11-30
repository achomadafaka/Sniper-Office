"""Paced, read-only Solana holder samples for Investor Omo."""

from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from . import chain_data as C, cluster_watch as CW, rugcheck as RC


SAMPLE_SIZE = 20
WAIT_S = 12
_U64_MAX = 2**64 - 1


def _atomic(value):
    if isinstance(value, str) and 0 < len(value) <= 20 and value.isascii() and value.isdigit():
        number = int(value)
        if number <= _U64_MAX:
            return number
    return None


def _parsed(account):
    return C._dict(C._dict(C._dict(account).get('data')).get('parsed'))


def _snapshot(rows, mint, items):
    if not isinstance(rows, list) or len(rows) != len(items) + 1:
        return None
    mint_account = C._dict(rows[-1])
    program = mint_account.get('owner')
    parsed = _parsed(mint_account)
    info = C._dict(parsed.get('info'))
    supply, decimals = _atomic(info.get('supply')), C._int(info.get('decimals'))
    if (program not in (CW.TOKEN, CW.TOKEN_2022) or parsed.get('type') != 'mint'
            or not supply or decimals is None or not 0 <= decimals <= 255):
        return None
    resolved = []
    for item, entry in zip(items, rows[:-1]):
        account, parsed = C._dict(entry), _parsed(entry)
        info = C._dict(parsed.get('info'))
        owner, amount_info = info.get('owner'), C._dict(info.get('tokenAmount'))
        amount = _atomic(amount_info.get('amount'))
        if (account.get('owner') != program or parsed.get('type') != 'account' or info.get('mint') != mint
                or RC._decode(owner) is None or amount is None or amount_info.get('decimals') != decimals):
            return None
        resolved.append(dict(item, owner=owner, amount=str(amount), decimals=decimals))
    if sum(int(item['amount']) for item in resolved) > supply:
        return None
    return program, supply, decimals, resolved


def _exchange_owners():
    labels = json.loads(RC.KNOWN_FUNDERS_PATH.read_bytes())['addresses']
    return {owner for owner, label in labels.items() if label['type'] == 'Centralized Exchange'}


def _concentration(items, supply, decimals, rpc):
    excluded = {owner: 'exchange' for owner in _exchange_owners()}
    excluded[RC.INCINERATOR] = 'burn'
    owners = {item['owner'] for item in items} - excluded.keys()
    # A signing key is never excluded as a pool authority, regardless of its account's program.
    unresolved = sorted(owner for owner in owners if RC.on_curve(owner) is not True)
    programs, reason = RC.owner_exclusions(SimpleNamespace(rpc=rpc), unresolved)
    if programs is None:
        return None, reason
    excluded.update((owner, 'pool') for owner, program in programs.items() if program)
    counts, balances = Counter({'exchange': 0, 'burn': 0, 'pool': 0}), Counter()
    for item in items:
        owner, amount = item['owner'], int(item['amount'])
        if owner in excluded:
            counts[excluded[owner]] += 1
        elif amount:
            balances[owner] += amount
    ranked = sorted(balances.values(), reverse=True)
    summary = {f'top{n}_pct': round(100 * sum(ranked[:n]) / supply, 6) for n in (1, 10, 20)}
    return dict(summary, supply_atomic=str(supply), decimals=decimals,
                excluded_accounts=dict(counts), sampled_owners=len(ranked), sample_only=True), None


def _observe(client, mint, deadline, *, holder_primary=False):
    def observe():
        def paced(method, params):
            return client._paced_call(method, params, deadline, [], strict_transport=True, holder_primary=holder_primary)

        def rpc(method, params):
            return paced(method, params)[0], None

        result, cached, at = paced('getTokenLargestAccounts', [mint, {'commitment': 'finalized'}])
        rows, slot = C._dict(result).get('value'), RC._rpc_slot(result)
        if not isinstance(rows, list) or not 0 < len(rows) <= SAMPLE_SIZE or slot is None:
            raise C._Refused('holder_sample_unverified')
        items, _ = C._clean([C._dict(row) for row in rows], dict(address=C._address, amount=C._digits, decimals=C._int))
        addresses = [item['address'] for item in items]
        if len(set(addresses)) != len(items) or any(RC._decode(address) is None for address in addresses):
            raise C._Refused('holder_sample_unverified')
        doc = dict(state='partial', reason='top_20_only', asof=dict(kind='now', at=at), cached=cached, items=items,
                   owners='unknown', concentration=None, coverage_reason=None, total_holder_count=None,
                   note='Largest token accounts sampled and grouped by verified owner. Shares use total mint supply. '
                        'Excluded accounts are limited to verified pool authorities, listed exchanges and the incinerator.')
        try:
            params = [[*addresses, mint], dict(encoding='jsonParsed', commitment='finalized')]
            owner_rows, owner_cached, owner_at = paced('getMultipleAccounts', params)
            owner_slot = RC._rpc_slot(owner_rows)
            snapshot = (_snapshot(C._dict(owner_rows).get('value'), mint, items)
                        if owner_slot is not None and owner_slot >= slot else None)
            if snapshot is None:
                doc['coverage_reason'] = 'holder_owner_snapshot_unverified'
                return doc
            program, supply, decimals, owners = snapshot
            doc.update(items=owners, owners='known', token_program=program, cached=cached and owner_cached,
                       decimals=decimals, asof=dict(kind='now', at=max(at, owner_at)))
            doc['concentration'], doc['coverage_reason'] = _concentration(owners, supply, decimals, rpc)
        except C._Refused as exc:
            doc['coverage_reason'] = exc.reason
            if exc.auth_pause_until is not None:
                doc['primary_auth_pause_until'] = exc.auth_pause_until
        return doc

    return client._answer('chain_token_holders', dict(mint=mint, as_of=None), observe)


def read(primary, public_client, mint, *, deadline, on_primary_fetch=None):
    if primary is None:
        public = public_client()
        if public is None:
            return dict(state='unknown', reason='chain_config_unknown')
        return dict(_observe(public, mint, deadline), provider='solana_public_rpc')
    result = _observe(primary, mint, deadline, holder_primary=True)
    if on_primary_fetch is not None and 'fetch_id' in result:
        on_primary_fetch(result['fetch_id'])
    result['provider'] = 'helius_research_rpc'
    reason = next((code for code in (result.get('reason'), result.get('coverage_reason'))
                   if code in ('provider_unavailable', 'provider_auth_refused')), None)
    if reason is None:
        return result
    public = public_client() if primary.monotonic() < deadline else None
    if public is None:
        return result
    fallback = _observe(public, mint, deadline)
    context = {'fallback_from': reason}
    if 'primary_auth_pause_until' in result:
        context['primary_auth_pause_until'] = result['primary_auth_pause_until']
    if fallback['state'] == 'partial' or result['state'] != 'partial':
        return dict(fallback, provider='solana_public_rpc', **context)
    return dict(result, fallback_reason=fallback.get('reason'), **context)


def cached_count(path, mint, program, now):
    if path is None or program not in (CW.TOKEN, CW.TOKEN_2022):
        return None
    try:
        uri = Path(path).resolve().with_name('holder_counts.db').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=.1)) as conn:
            row = conn.execute('SELECT at,count,source FROM holder_counts WHERE mint=? AND program=?', (mint, program)).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if (row and type(row[1]) is int and row[1] >= 0 and row[2] in dict(CW.HOLDER_RPCS)
            and 0 <= now - row[0] < CW.HOLDER_TTL):
        return dict(count=row[1], at=row[0], source=row[2])
    return None
