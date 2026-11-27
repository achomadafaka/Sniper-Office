from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office.desk import filler as F, paper as P
from test_desk_plugin import NOW, write_json
from test_filler import Market, POLICY
from test_omo_wiring import LINKS, OMO, gate_env, seals_rows, set_role

MINT, POOL = '0x' + '1' * 40, '0x' + '2' * 40
AUDIT = dict(kind='sell_probe_unknown', book='omo-1', network='bsc', mint=MINT, pool=POOL,
             at=NOW - 2, operator='operator', reason='one paper entry', note='documented decision')
RAILS = dict(holders_min=None, round_trip_loss_pct_max=8., round_trip_unknown_refuses=['bsc'])


def order(tmp_path, monkeypatch, probe, *, market=None, override=AUDIT, audit=AUDIT):
    t = gate_env(tmp_path, monkeypatch, dict(LINKS, **(market or {})), rug=RAILS, omo=dict(OMO, gate=True))
    set_role(t, 'omo')
    t.cfg['ledger_epoch'] = 'omo-1'
    with closing(sqlite3.connect(t.cfg['desk_db'])) as conn, conn:
        evidence = json.loads(conn.execute('SELECT inputs_json FROM desk_tickets').fetchone()[0])['evidence']
        evidence['checks'].pop('sell_probe', None)
        if probe is not None:
            evidence['checks']['sell_probe'] = probe
        if audit is not None:
            evidence['operator_override'] = audit
        conn.execute('UPDATE desk_tickets SET network_id=?,mint=?,pool=?,inputs_json=?',
                     ('bsc', MINT, POOL, json.dumps(dict(evidence=evidence))))
    ledger = tmp_path / 'operator-ledger.db'
    with closing(F.open_ledger(ledger)) as conn:
        conn.execute("INSERT INTO capital_flows(book_id,at,kind,usd,note) VALUES('omo-1',0,'initial',1000,'fixture')")
    t.cfg['ledger_db'] = str(ledger)
    cfg = dict(t.cfg, office_db=str(t.db_path))
    result = P.host_order(cfg, t.actor, 'a', {}, 'operator-test', clock=lambda: NOW, operator_override=override)
    return t, cfg, result


@pytest.mark.parametrize('fill_liquidity', [100_000., 100.])
def test_explicit_unknown_override_queues_and_fills_through_the_sealed_omo_path(tmp_path, monkeypatch, fill_liquidity):
    t, cfg, result = order(tmp_path, monkeypatch, dict(status='unknown', reason='http_404'))
    assert result['state'] == 'queued'
    doc = json.loads(seals_rows(tmp_path)[0][1])
    assert doc['request']['detail']['operator_override'] == AUDIT
    assert doc['request']['detail']['omo_exit']
    assert doc['inputs']['rug']['round_trip_loss_pct'] is None
    mark = Market(chain='bsc', mint=MINT, pool=POOL)
    mark.liq = fill_liquidity
    fill_cfg = dict(cfg, books=[dict(book_id='omo-1', actor_ids=[t.actor], capital_usd=1000)],
                    book_policy=write_json(tmp_path / 'fill-policy.json', dict(policy=dict(POLICY, omo=dict(OMO, gate=True), rug_rails=RAILS))))
    fill = F.Filler(fill_cfg, clock=lambda: NOW, fetch=mark)
    try:
        outcome = fill.tick()['results'][0]
        if fill_liquidity < 20_000:
            assert outcome == 'refused'
            assert fill.ledger.execute('SELECT reason FROM request_outcomes').fetchone() == ('rug_rail:liquidity_usd',)
            assert fill.ledger.execute('SELECT COUNT(*) FROM orders').fetchone() == (0,)
            return
        assert outcome == 'filled'
        policy, proof = fill.ledger.execute('SELECT policy_json,fill_proof FROM orders').fetchone()
        assert json.loads(proof)['operator_override'] == AUDIT
        assert json.loads(policy)['omo_exit'] == doc['request']['detail']['omo_exit']
    finally:
        fill.ledger.close()


@pytest.mark.parametrize(('probe', 'market', 'reason'), [
    (dict(status='kill', reason='simulated_sell_blocked'), {}, 'rug_rail:round_trip_loss_pct'),
    (dict(status='pass', round_trip_loss_pct=9.), {}, 'rug_rail:round_trip_loss_pct'),
    (None, {}, 'rug_check_unknown:round_trip_loss_pct'),
    (dict(status='unknown'), dict(liquidity_usd=100.), 'rug_rail:liquidity_usd'),
    (dict(status='unknown'), dict(presence_state='unknown'), 'omo_gate:public_presence'),
])
def test_override_does_not_bypass_other_rail_or_known_sell_failure(tmp_path, monkeypatch, probe, market, reason):
    t, _, result = order(tmp_path, monkeypatch, probe, market=market)
    assert result['state'] == 'refused' and result['reason'] == reason
    with closing(sqlite3.connect(t.db_path)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM desk_paper_requests').fetchone()[0] == 0


@pytest.mark.parametrize('override', [None, dict(AUDIT, mint='0x' + '3' * 40), dict(AUDIT, note='changed')])
def test_override_ticket_requires_its_exact_host_audit(tmp_path, monkeypatch, override):
    _, _, result = order(tmp_path, monkeypatch, dict(status='unknown'), override=override)
    assert result['state'] == 'refused' and result['reason'] == 'operator_override_ticket_mismatch'
