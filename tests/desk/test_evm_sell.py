import pytest
from contextlib import closing
import json

MINT, POOL = '0x' + '1' * 40, '0x' + '2' * 40


class Provider:
    def __init__(self):
        self.calls = []
        self.response = dict(chain=dict(id='8453'), token=dict(address=MINT), pairAddress=POOL,
                             simulationSuccess=True, honeypotResult=dict(isHoneypot=False),
                             simulationResult=dict(buyTax=2, sellTax=10))

    def get(self, url):
        self.calls.append(url)
        return self.response, None


def test_exact_pair_sell_probe_combines_simulated_buy_and_sell_tax():
    from sniper_office.desk import evm_sell as E

    p = Provider()
    doc = E.probe(p, 'base', MINT, POOL, 100)
    assert doc['status'] == 'pass'
    assert doc['round_trip_loss_pct'] == pytest.approx(11.8)
    assert 'chainID=8453' in p.calls[0] and f'pair={POOL}' in p.calls[0]
    p.response['honeypotResult']['isHoneypot'] = True
    assert E.probe(p, 'base', MINT, POOL, 100)['status'] == 'kill'


def test_unavailable_unsupported_and_identity_mismatch_are_unknown():
    from sniper_office.desk import evm_sell as E

    p = Provider()
    assert E.probe(p, 'elysium', MINT, POOL, 100)['reason'] == 'unsupported_network'
    assert not p.calls
    assert E.probe(p, 'base', MINT, '0x' + '3' * 64, 100)['reason'] == 'unsupported_pair_identity'
    p.response['chain']['id'] = '1'
    assert E.probe(p, 'base', MINT, POOL, 100)['reason'] == 'simulation_identity_mismatch'
    p.response['chain']['id'] = '8453'
    p.response['simulationSuccess'] = False
    assert E.probe(p, 'base', MINT, POOL, 100)['status'] == 'unknown'


def test_network_ticket_records_simulation_result_and_applies_rails(tmp_path):
    from sniper_office.desk import feed, network_feed as N

    now = 1795704000
    snapshot = dict(pair=POOL, price_usd=.1, liquidity_usd=25000, fdv_usd=100000,
                    volume_usd={'h24': 1000}, pair_created_at_ms=(now - 3600) * 1000,
                    listed_links=[dict(kind='website', url='https://example.com')])
    holders = dict(status='known', holder_count=150, holder_count_at=now, wallets=[],
                   top10_pct=20, top10_incl_pool_pct=50)
    provider = Provider()
    spec = N.Network('base', 'base', 8453)
    with closing(feed.open_db(tmp_path / 'desk.db')) as db:
        scanner = N.Scanner(db, tmp_path / 'watch.db', clock=lambda: now,
                            pair_reader=lambda **kw: (snapshot, now, None), holder_reader=lambda *a: holders,
                            metadata_net=provider, rails=dict(round_trip_loss_pct_max=8.,
                                                              round_trip_unknown_refuses=['base']))
        ticket = scanner.evaluate(spec, MINT, POOL, source='omo_screen')
        assert ticket['verdict'] == 'SKIP' and ticket['reason'] == 'rug_rail:round_trip_loss_pct'
        provider.response['simulationResult']['sellTax'] = 1
        ticket = scanner.evaluate(spec, MINT, POOL, source='j7')
        assert ticket['verdict'] == 'PASS'
        probe = json.loads(ticket['inputs_json'])['evidence']['checks']['sell_probe']
        assert probe['round_trip_loss_pct'] == pytest.approx(2.98)
        provider.response['simulationSuccess'] = False
        ticket = scanner.evaluate(spec, MINT, POOL)
        assert ticket['reason'] == 'rug_check_unknown:round_trip_loss_pct'
