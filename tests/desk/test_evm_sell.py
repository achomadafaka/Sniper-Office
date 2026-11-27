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


class FallbackProvider(Provider):
    def __init__(self, primary_reason='http_404'):
        super().__init__()
        self.primary_reason = primary_reason
        self.security = dict(code=1, result={MINT: dict(is_honeypot='0', cannot_buy='0', cannot_sell_all='0',
                             is_in_dex='1', transfer_pausable='0', trading_cooldown='0', is_blacklisted='0',
                             buy_tax='0.02', sell_tax='0.01', transfer_tax='0', dex=[dict(pair=POOL, pool_fee='0.0025')])})

    def get(self, url):
        self.calls.append(url)
        if 'honeypot.is' in url:
            return (None, self.primary_reason) if self.primary_reason else (self.response, None)
        return self.security, None


def test_fallback_checks_the_exact_chain_token_and_pool_and_retains_both_sources():
    from sniper_office.desk import evm_sell as E

    net = FallbackProvider()
    row = E.probe(net, 'base', MINT, POOL, 100)
    assert row['status'] == 'pass' and row['round_trip_loss_pct'] == pytest.approx(2.98)
    assert [entry['reason'] for entry in row['sources']] == ['http_404', 'token_security_both_legs']
    assert net.calls[1] == f'https://api.gopluslabs.io/api/v1/token_security/8453?contract_addresses={MINT}'


@pytest.mark.parametrize('changes,expected', [
    (dict(is_honeypot='1'), ('kill', 'token_security_honeypot')),
    (dict(cannot_sell_all='1'), ('kill', 'token_security_cannot_sell_all')),
    (dict(transfer_pausable='1'), ('unknown', 'token_security_transfer_restrictions')),
    (dict(transfer_pausable='1', sell_tax='1'), ('kill', 'token_security_prohibitive_tax')),
    (dict(trading_cooldown=None), ('unknown', 'token_security_flags_unknown')),
    (dict(sell_tax=''), ('unknown', 'token_security_tax_unknown')),
    (dict(dex=[dict(pair='0x' + '3' * 40)]), ('unknown', 'token_security_pair_unverified')),
    (dict(dex=[dict(pair=POOL), dict(pair='0x' + '3' * 40)]), ('unknown', 'token_security_tax_pair_unverified')),
])
def test_fallback_distinguishes_evidenced_failures_and_unknowns(changes, expected):
    from sniper_office.desk import evm_sell as E

    net = FallbackProvider()
    net.security['result'][MINT].update(changes)
    row = E.probe(net, 'base', MINT, POOL, 100)
    assert (row['status'], row['reason']) == expected
    if 'pair' not in row or row['status'] == 'kill':
        assert 'round_trip_loss_pct' not in row


@pytest.mark.parametrize(('sell_tax', 'reason'), [('0.01', 'rug_check_unknown:round_trip_loss_pct'), ('0.09', 'rug_rail:round_trip_loss_pct')])
def test_partial_fallback_tax_cannot_clear_the_rail_or_hide_a_known_loss(sell_tax, reason):
    from sniper_office.desk import evm_sell as E, rugrails as R

    net = FallbackProvider()
    net.security['result'][MINT].update(transfer_pausable='1', sell_tax=sell_tax)
    row = E.probe(net, 'base', MINT, POOL, 100)
    n = dict(R.rug_numbers(dict(checks=dict(sell_probe=row)), None, 100), network='base')
    rails = dict(round_trip_loss_pct_max=8., round_trip_unknown_refuses=['base'])
    assert row['status'] == 'unknown' and R.rug_refusal(rails, n)[0] == reason


@pytest.mark.parametrize('primary_reason', [None, 'rate_limited', 'http_503'])
def test_fallback_runs_only_for_missing_primary_record(primary_reason):
    from sniper_office.desk import evm_sell as E

    net = FallbackProvider(primary_reason)
    net.response['honeypotResult']['isHoneypot'] = True
    row = E.probe(net, 'base', MINT, POOL, 100)
    assert row['status'] == ('kill' if primary_reason is None else 'unknown') and len(net.calls) == 1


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
        fallback = scanner.metadata_net = FallbackProvider()
        ticket = scanner.evaluate(spec, MINT, POOL, source='omo_screen')
        assert ticket['verdict'] == 'PASS'
        probe = json.loads(ticket['inputs_json'])['evidence']['checks']['sell_probe']
        assert [entry['reason'] for entry in probe['sources']] == ['http_404', 'token_security_both_legs']
        fallback.security['result'][MINT]['cannot_sell_all'] = '1'
        assert scanner.evaluate(spec, MINT, POOL)['reason'] == 'kill:sell_probe:token_security_cannot_sell_all'
