import base64
from contextlib import closing

from sniper_office.desk import cluster_watch as W, rugcheck as RC
from sniper_office.desk.onchain import b58


def address(n):
    return b58(bytes([n]) * 32)


MINT, POOL, OWNER, OTHER = [address(i) for i in range(1, 5)]
CREATOR, FUNDER = [a for a in (address(i) for i in range(7, 20)) if RC.on_curve(a)][:2]


def test_blacklist_persists_only_confirmed_watched_drain(tmp_path):
    path = tmp_path / 'watch.db'
    seed = next(iter(W.SEEDS))
    report = dict(creator=CREATOR, funders=[FUNDER], creator_funder=FUNDER, cluster_wallets=[OWNER], bundled_pct=35,
                  quote_vault=OTHER, quote_atomic=20_000_000_000, reserve_slot=100)
    with closing(W.connect(path)) as conn:
        W.record(conn, MINT, POOL, report, 100)
        checks = W.entry_checks(path, 'solana', MINT, POOL, 101)
        assert checks['bundle']['bundled_pct'] == 35
        assert not checks['blacklist']['hits']
        assert W.entry_checks(path, 'solana', MINT, OTHER, 101)['bundle']['bundled_pct'] is None
        W.record(conn, MINT, POOL, dict(report, reserve_slot=101, quote_atomic=1), 110)
        assert not W.entry_checks(path, 'solana', MINT, POOL, 111)['blacklist']['hits']
        W.record(conn, MINT, POOL, dict(report, reserve_slot=101, quote_atomic=1), 112)
        assert not W.entry_checks(path, 'solana', MINT, POOL, 113)['blacklist']['hits']
        W.record(conn, MINT, POOL, dict(report, reserve_slot=102, quote_atomic=1), 114)
        hits = W.entry_checks(path, 'solana', MINT, POOL, 115)['blacklist']['hits']
        assert {h['kind']: h['address'] for h in hits} == {'creator': CREATOR, 'funder': FUNDER}
        assert all(h['at'] == 114 for h in hits)
        W.record(conn, address(8), address(9), dict(report, funders=[seed]), 1795690000)
        assert any(h['address'] == seed for h in W.entry_checks(path, 'solana', address(8), address(9), 1795690001)['blacklist']['hits'])
    assert W.report(path, MINT, POOL, 118)['creator_prior_rugs'] == 0
    assert W.report(path, address(8), address(9), 1795690001)['creator_prior_rugs'] == 1


def test_partial_trace_and_seller_basis_are_explicit_unknown(tmp_path):
    path = tmp_path / 'watch.db'
    trace = dict(state='partial', resolved=1, attempted=4, scope='pool_creator_and_top_holder_sample')
    with closing(W.connect(path)) as conn:
        W.record(conn, MINT, POOL, dict(funding_trace=trace), 100)
    see = W.report(path, MINT, POOL, 100)
    assert see['funding_trace'] == trace
    assert see['seller_basis'] == dict(state='unknown', reason='seller_cost_basis_not_collected')
    assert see['coverage_policy'] == 'advisory; observed blacklist and configured bundle rails still apply'
    assert W.report(path, MINT, OTHER, 100)['funding_trace']['state'] == 'unknown'


def test_holder_count_filters_empty_accounts_and_deduplicates_owners():
    def row(account, owner, amount):
        raw = RC._decode(owner) + amount.to_bytes(8, 'little')
        return dict(pubkey=account, account=dict(owner=W.TOKEN, data=[base64.b64encode(raw).decode(), 'base64']))
    def rpc(method, params):
        assert method == 'getProgramAccounts'
        assert params[1]['filters'] == [{'dataSize': 165}, {'memcmp': {'offset': 0, 'bytes': MINT}}]
        return dict(context=dict(slot=7), value=[row(address(8), OWNER, 10), row(address(9), OWNER, 15), row(address(10), OTHER, 0)]), None
    assert W.holder_count(rpc, MINT, W.TOKEN) == (1, None)
    assert W.holder_count(lambda *_: (None, 'rpc_refused'), MINT, W.TOKEN) == (None, 'rpc_refused')
    assert W.holder_count(lambda *_: (dict(context=dict(slot=7), value=[{}]), None), MINT, W.TOKEN)[0] is None


def test_launch_slot_proxy_requires_distinct_buyers_and_complete_slot():
    buys = [(OWNER, 300), (OTHER, 100)]
    assert W.bundle_share(buys, 1000, complete=True) == 40
    assert W.bundle_share([(OWNER, 300), (OWNER, 100)], 1000, complete=True) == 0
    assert W.bundle_share(buys, 1000, complete=False) is None


def test_j7_order_evidence_joins_public_pair_and_holders(monkeypatch, tmp_path):
    from sniper_office.desk import feed, market

    snap = dict(pair=POOL, volume_usd={'h24': 400_000}, market_cap_usd=100_000, liquidity_usd=25_000)
    monkeypatch.setattr(market, 'read_pair', lambda **_: (snap, 100, None))
    monkeypatch.setattr(W, 'public_reader', lambda *a, **k: object())
    monkeypatch.setattr(feed, 'token_checks', lambda *a: {
        'token_safety': {'owner_program': W.TOKEN},
        'holders': {'top10_pct': 21, 'top10_incl_pool_pct': 68, '_book': {'private': 1}},
    })
    monkeypatch.setattr(W, 'holder_observation', lambda *a, **k: dict(holder_count=155, holder_count_reason=None))
    evidence, why = W.j7_order_evidence(MINT, None, tmp_path / 'watch.db', 100)
    assert why is None and evidence['pool'] == POOL
    assert evidence['market']['volume_usd']['h24'] / evidence['market']['market_cap_usd'] == 4
    assert evidence['checks']['holders'] == dict(top10_pct=21, top10_incl_pool_pct=68, holder_count=155, holder_count_reason=None)
    assert W.j7_order_evidence(MINT, OTHER, tmp_path / 'watch.db', 100) == (None, 'pool_identity_unknown')


def test_watcher_can_pick_a_j7_pool_without_a_desk_ticket(monkeypatch, tmp_path):
    import sqlite3

    from sniper_office.desk import market

    desk, j7, watch = (tmp_path / n for n in ('desk.db', 'j7.db', 'watch.db'))
    with closing(sqlite3.connect(desk)) as d:
        d.execute('CREATE TABLE desk_tickets(id,mint,pool,network_id,stage,verdict)')
    with closing(sqlite3.connect(j7)) as d, d:
        d.execute('CREATE TABLE j7_signals(chain,side,token,recv_at)')
        d.execute("INSERT INTO j7_signals VALUES('solana','buy',?,100)", (MINT,))
    monkeypatch.setattr(market, 'read_pair', lambda **_: (dict(pair=POOL), 101, None))
    monkeypatch.setattr(W, 'observe', lambda *a: dict(creator=CREATOR))
    with closing(W.connect(watch)) as conn:
        assert W.cycle(conn, desk, None, 101, j7_path=j7, clock=lambda: 102)
        assert W.report(watch, MINT, POOL, 103)['creator'] == CREATOR
        assert not W.cycle(conn, desk, None, 103, j7_path=j7, clock=lambda: 104)


def test_pool_facts_accepts_either_native_vault_orientation():
    def fixture(base, quote, base_vault, quote_vault):
        raw = W.POOL_DISCRIMINATOR + bytes(3) + b''.join(RC._decode(a) for a in (
            CREATOR, base, quote, FUNDER, base_vault, quote_vault))
        return lambda *_: (dict(context=dict(slot=8), value=[dict(owner=RC.PUMP_AMM,
            data=[base64.b64encode(raw).decode(), 'base64'])]), None)
    normal = fixture(MINT, RC.WSOL, OWNER, OTHER)
    reversed_pair = fixture(RC.WSOL, MINT, OTHER, OWNER)
    expected = dict(creator=CREATOR, base_vault=OWNER, quote_vault=OTHER)
    assert W.pool_facts(normal, MINT, POOL) == expected
    assert W.pool_facts(reversed_pair, MINT, POOL) == expected
    assert W.pool_facts(reversed_pair, FUNDER, POOL) is None


def test_token_2022_count_accepts_base_and_extended_accounts(monkeypatch):
    def row(key, owner, amount, extra=b''):
        raw = RC._decode(MINT) + RC._decode(owner) + amount.to_bytes(8, 'little') + bytes(36) + b'\x01' + bytes(56) + extra
        return dict(pubkey=key, account=dict(owner=W.TOKEN_2022, data=[base64.b64encode(raw).decode(), 'base64']))
    def rpc(method, params):
        assert method == 'getProgramAccounts' and params[0] == W.TOKEN_2022
        assert params[1]['filters'] == [{'memcmp': {'offset': 0, 'bytes': MINT}}]
        return dict(context=dict(slot=8), value=[row(address(10), OWNER, 1), row(address(11), OWNER, 5, b'\x02'),
                                                 row(address(12), OTHER, 0, b'\x02')]), None
    assert W.holder_count(rpc, MINT, W.TOKEN_2022) == (1, None)


def test_holder_cache_fails_over_and_preserves_observation_time(tmp_path):
    paths, now = [], [100]
    def submit(source, method, params, timeout):
        paths.append(source)
        if source == W.HOLDER_RPCS[0][0]:
            return None, 'provider_backoff'
        return dict(context=dict(slot=8), value=[]), None
    path = tmp_path / 'watch.db'
    a = W.holder_observation(MINT, W.TOKEN, path, clock=lambda: now[0], submit=submit)
    now[0] = 110
    b = W.holder_observation(MINT, W.TOKEN, path, clock=lambda: now[0], submit=submit)
    assert a == b and a['holder_count'] == 0 and a['holder_count_at'] == 100
    assert len(paths) == 2 and a['holder_count_source'] == paths[1]
