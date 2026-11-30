from types import SimpleNamespace
import sqlite3

import pytest

from sniper_office.desk import chain_data as C, cluster_watch as CW, invest_holders as H, rugcheck as RC


MINT = 'So11111111111111111111111111111111111111112'
ACCOUNTS = ('1' * 32, '5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9',
            '6LY1JzAFVZsP2a2xKrtU6znQMQ5h4i7tocWdgrkZzkzF', 'ASTyfSima4LLAdDgoFGkgqoKowG1LZFDr9fAQrg7iaJZ')
WALLET = 'AgmLJBMDCqWynYnQiPCuj9ewsNNsBJXyzoUhD9LJzN51'
EXCHANGE = ACCOUNTS[1]


def parsed(kind, **fields):
    return dict(owner=CW.TOKEN, data=dict(parsed=dict(type=kind, info=fields)))


def responses(method, params, *, mint=MINT):
    if method == 'getTokenLargestAccounts':
        return dict(context={'slot': 10}, value=[dict(address=addr, amount=str(n), decimals=6)
                   for addr, n in zip(ACCOUNTS, (600, 200, 100, 40))])
    if params[0] == [*ACCOUNTS, MINT]:
        assert method == 'getMultipleAccounts'
        return dict(context={'slot': 11}, value=[parsed('account', owner=owner, mint=mint,
                    tokenAmount=dict(amount=str(n), decimals=6)) for owner, n in
                    [(EXCHANGE, 600), (RC.INCINERATOR, 200), (WALLET, 100), (WALLET, 40)]]
                    + [parsed('mint', supply='1000', decimals=6)])
    assert method == 'getMultipleAccounts' and params[0] == [WALLET]
    return dict(value=[dict(owner=RC.SYSTEM_PROGRAM)])


def timed_clients(tmp_path, primary_status, *, bad_mint=False, edit=None):
    clock = SimpleNamespace(now=100., calls=[])

    def sleep(seconds):
        clock.now += seconds

    def rpc(origin, method, params):
        clock.calls.append((origin, method, clock.now))
        if origin == 'primary' and primary_status != 200:
            return primary_status, None
        result = responses(method, params, mint=WALLET if bad_mint else MINT)
        return 200, (edit(method, params, result) if edit else dict(result=result))

    def client(name):
        return C.ChainData(tmp_path/(name+'.db'), lambda: name, rpc=rpc,
                           clock=lambda: clock.now, monotonic=lambda: clock.now, sleep=sleep)

    return clock, client('primary'), client('public')


def test_fallback_respects_same_paced_public_cache_and_reports_owner_concentration(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 503)
    # A preceding shared public lookup occupied the current slot.
    prior = MINT.replace('So', 'To')
    public.call('getTokenLargestAccounts', [prior, dict(commitment='finalized')])
    doc = H.read(primary, lambda: public, MINT, deadline=clock.now+11)
    assert clock.calls == [('public', 'getTokenLargestAccounts', 100.), ('primary', 'getTokenLargestAccounts', 100.),
                           ('public', 'getTokenLargestAccounts', 102.), ('public', 'getMultipleAccounts', 104.),
                           ('public', 'getMultipleAccounts', 106.)]
    assert doc['provider'] == 'solana_public_rpc' and doc['state'] == 'partial'
    assert doc['concentration']['top1_pct'] == doc['concentration']['top10_pct'] == doc['concentration']['top20_pct'] == 14
    assert doc['concentration']['supply_atomic'] == '1000'
    assert doc['concentration']['excluded_accounts'] == {'exchange': 1, 'burn': 1, 'pool': 0}


@pytest.mark.parametrize('status,reason', [(429, 'provider_rate_limited'), (402, 'provider_quota_exhausted')])
def test_holder_read_never_attempts_fallback_around_provider_stop(tmp_path, status, reason):
    clock, primary, public = timed_clients(tmp_path, status)
    if status == 402:
        primary.rpc = lambda *a: (402, {'quota': True})
    doc = H.read(primary, lambda: pytest.fail('fallback bypassed provider stop'), MINT, deadline=clock.now+9)
    assert doc['state'] == 'unknown' and doc['reason'] == reason


def test_cross_mint_account_never_produces_concentration(tmp_path):
    clock, primary, public = timed_clients(tmp_path, 200, bad_mint=True)
    doc = H.read(primary, lambda: pytest.fail('unexpected fallback'), MINT, deadline=clock.now+9)
    assert doc['state'] == 'partial' and doc['concentration'] is None
    assert doc['coverage_reason'] == 'holder_owner_snapshot_unverified'


@pytest.mark.parametrize('status,expected', [(400, 'provider_error'), (401, 'provider_auth_refused'),
                                             (403, 'provider_auth_refused'), (200, 'provider_error')])
def test_client_errors_and_malformed_200_are_not_outages(tmp_path, status, expected):
    clock, primary, public = timed_clients(tmp_path, status, edit=lambda *a: None)
    fail = lambda: pytest.fail('bad request or auth refusal used fallback')
    doc = H.read(primary, fail, MINT, deadline=clock.now+9)
    assert doc['reason'] == expected
    assert len(clock.calls) == 1


@pytest.mark.parametrize('fault', ['stale_slot', 'oversupply', 'zero_supply'])
def test_invalid_mint_amount_or_snapshot_has_no_concentration(tmp_path, fault):
    def edit(method, params, result):
        if method == 'getMultipleAccounts' and params[0] == [*ACCOUNTS, MINT]:
            if fault == 'stale_slot':
                result['context']['slot'] = 9
            elif fault == 'oversupply':
                result['value'][-1]['data']['parsed']['info']['supply'] = '939'
            else:
                result['value'][-1]['data']['parsed']['info']['supply'] = '0'
        return dict(result=result)

    clock, primary, _ = timed_clients(tmp_path, 200, edit=edit)
    doc = H.read(primary, lambda: pytest.fail('bad snapshot used fallback'), MINT, deadline=clock.now+9)
    assert doc['concentration'] is None and doc['coverage_reason'] == 'holder_owner_snapshot_unverified'


def test_outage_past_deadline_does_not_construct_public_client(tmp_path):
    clock, primary, _ = timed_clients(tmp_path, 503)

    def rpc(*args):
        clock.now = 120
        return 503, None

    primary.rpc = rpc
    data = H.read(primary, lambda: pytest.fail('fallback ran past deadline'), MINT, deadline=109)
    assert data['reason'] == 'provider_unavailable' and data['provider'] == 'helius_research_rpc'


def test_total_count_uses_only_fresh_exact_mint_and_program(tmp_path):
    with sqlite3.connect(tmp_path/'holder_counts.db') as conn:
        conn.executescript(CW.HOLDER_SCHEMA)
        conn.execute('INSERT INTO holder_counts VALUES(?,?,?,?,?,?)',
                     (MINT, CW.TOKEN, 100, 17, 'solana', None))
    cluster = tmp_path/'cluster.db'
    assert H.cached_count(cluster, MINT, CW.TOKEN, 110) == dict(count=17, at=100, source='solana')
    assert H.cached_count(cluster, MINT, CW.TOKEN, 99) is None
    assert H.cached_count(cluster, MINT, CW.TOKEN, 100 + CW.HOLDER_TTL) is None
    assert H.cached_count(cluster, WALLET, CW.TOKEN, 110) is None
    assert H.cached_count(cluster, MINT, CW.TOKEN_2022, 110) is None
