from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office.desk import candidate_tickets as T

NOW = 1795784649.0
MINT = '0x' + '1' * 40
POOL = '0x' + '2' * 40
AUDIT = dict(kind='sell_probe_unknown', operator='Alpha', reason='one supervised paper order',
             note='cycle 619', at=NOW, book='omo-1', network='bsc', mint=MINT, pool=POOL)
UNKNOWN = dict(status='unknown', reason='http_404', source='honeypot.is:simulation', fetched_at=NOW)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    policy = tmp_path / 'paper.json'
    policy.write_text(json.dumps(dict(policy=dict(rug_rails=dict(round_trip_loss_pct_max=8,
        round_trip_unknown_refuses=['bsc'], liquidity_usd_min=15000),
        rug_rails_advisory=['top10_pct_max', 'holders_min']))))
    network_feed = tmp_path / 'network_feed.json'
    network_feed.write_text(json.dumps(dict(book_policy=str(policy), networks=[dict(id='bsc', gecko='bsc')])))
    market = dict(pair=POOL, price_usd=.01, liquidity_usd=30000, market_cap_usd=80000,
                  volume_usd=dict(h24=60000), pair_created_at_ms=(NOW - 3600) * 1000)
    probe = dict(UNKNOWN)
    calls = []

    def simulate(*args):
        calls.append(args)
        return dict(probe)

    scanner = T.network_feed.Scanner
    monkeypatch.setattr(T.network_feed, 'Scanner', lambda *args, **kwargs: scanner(
        *args, pair_reader=lambda **identity: (dict(market), NOW, None),
        holder_reader=lambda *identity: dict(status='unknown'), **kwargs))
    monkeypatch.setattr(T.CW, 'entry_checks', lambda *args: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    monkeypatch.setattr(T.network_feed.evm_sell, 'probe', simulate)
    monkeypatch.setattr(T.feed, 'public_presence', lambda *args, **kwargs: {})
    config = dict(desk_db=str(tmp_path / 'desk.db'), network_feed_config=str(network_feed),
                  book_policy=str(policy), ledger_epoch='omo-1')
    return T.TicketWriter(config, clock=lambda: NOW), probe, market, calls


def test_operator_ticket_waives_only_unknown_and_preserves_original_receipt(scenario):
    writer, _, _, calls = scenario
    original = writer.ticket_for_pair('bsc', MINT, POOL, 'omo_screen', NOW)
    fresh = writer.ticket_for_pair('bsc', MINT, POOL, 'omo_screen', NOW, operator_override=AUDIT)
    assert original[0] != fresh[0]
    assert original[1:] == ('SKIP', 'rug_check_unknown:round_trip_loss_pct')
    assert fresh[1] == 'PASS'
    assert writer.ticket_for_pair('bsc', MINT, POOL, 'omo_screen', NOW, operator_override=AUDIT) == fresh
    assert writer.ticket_for_pair('bsc', MINT, POOL, 'omo_screen', NOW) == original
    assert len(calls) == 2
    with closing(sqlite3.connect(writer.desk)) as db:
        raw = dict(db.execute('SELECT ticket_id,inputs_json FROM desk_tickets'))
    before, after = (json.loads(raw[ticket[0]])['evidence'] for ticket in (original, fresh))
    assert before['checks']['sell_probe'] == after['checks']['sell_probe'] == UNKNOWN
    assert 'operator_override' not in before and after['operator_override'] == AUDIT
    assert after['operator_override_original_reason'] == original[2]


@pytest.mark.parametrize(('probe_change', 'market_change', 'reason'), [
    ({'status': None}, {}, 'rug_check_unknown:round_trip_loss_pct'),
    ({'status': 'kill', 'reason': 'simulated_sell_blocked'}, {}, 'kill:sell_probe:simulated_sell_blocked'),
    ({'status': 'pass', 'round_trip_loss_pct': 10}, {}, 'rug_rail:round_trip_loss_pct'),
    ({}, {'volume_usd': {}}, 'rug_check_unknown:vol24h_mcap'),
    ({}, {'liquidity_usd': 14000}, 'rug_rail:liquidity_usd'),
])
def test_operator_cannot_bypass_other_checks(scenario, probe_change, market_change, reason):
    writer, probe, market, _ = scenario
    probe.update(probe_change)
    market.update(market_change)
    result = writer.ticket_for_pair('bsc', MINT, POOL, 'omo_screen', NOW, operator_override=AUDIT)
    assert result[1:] == ('SKIP', reason)


def test_operator_ticket_rejects_wrong_pair_before_reading(scenario):
    writer, _, _, calls = scenario
    result = writer.ticket_for_pair('bsc', MINT, POOL, 'omo_screen', NOW,
                                    operator_override=dict(AUDIT, pool='0x' + '3' * 40))
    assert result[:2] == (None, 'SKIP')
    assert calls == []
