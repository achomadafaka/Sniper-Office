"""A coin desk order on every scanner network is accepted, priced on that network's DexScreener chain, filled, marked and exited end to end."""
import json
import sqlite3
from pathlib import Path

import pytest

from sniper_office.desk import filler as F, paper as P
from test_desk_plugin import NOW, desk, ledger, seat, write_json
from test_filler import ACTOR, POLICY, Rig

NETWORKS = {   # network_id as the scanner writes it -> (mint, pool)
    'base': ('0x' + 'a1' * 20, '0x' + 'b2' * 20), 'ethereum': ('0x' + 'a3' * 20, '0x' + 'b4' * 20), 'bsc': ('0x' + 'a5' * 20, '0x' + 'b6' * 20),
    'monad': ('0x' + 'a7' * 20, '0x' + 'b8' * 20), 'hyperevm': ('0x' + 'a9' * 20, '0x' + 'ba' * 20), 'elysium': ('0x' + 'ac' * 20, '0x' + 'bd' * 20),
    'sui': ('0x' + '1f' * 32 + '::coin::COIN', '0x' + '2e' * 32), 'solana': ('So1ana' + 'A' * 32, 'Poo1' + 'B' * 36)}


class Market:
    def __init__(self, chain, mint, pool):
        self.chain, self.mint, self.pool, self.price, self.urls = chain, mint, pool, 1.0, []

    def __call__(self, url):
        self.urls.append(url)
        return 200, dict(pairs=[dict(chainId=self.chain, pairAddress=self.pool, dexId='dex', baseToken=dict(address=self.mint), priceUsd=str(self.price), liquidity=dict(usd=100000.))])


@pytest.mark.parametrize('network', sorted(NETWORKS))
def test_order_fill_mark_and_exit_on_every_network(tmp_path, monkeypatch, network):
    mint, pool = NETWORKS[network]
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    ev = dict(checks=dict(holders=dict(top10_pct=10., top10_incl_pool_pct=60.)), market=dict(fetched_at=NOW - 10, liquidity_usd=100000., market_cap_usd=500000., volume_usd=dict(h24=200000.), pair_created_at_ms=(NOW - 86400) * 1000.))
    row = ('t1', network, mint, pool, '2027-01-15T07:59:50+00:00', json.dumps(dict(evidence=ev)))
    pol = dict(rail_bounds=dict(sl_pct=[10, 40], tp_pct=[15, 150]), rug_rails=dict(holders_min=None))
    t = seat(tmp_path, monkeypatch, role='judge', cfg=dict(desk_db=desk(tmp_path / 'd.db', [row]), ledger_db=ledger(tmp_path / 'l.db', []), book_policy=write_json(tmp_path / 'bp.json', dict(policy=pol))))
    d = json.loads(P.paper_order(t, 't1', reason='why', thesis='t', disproof='d', exit_plan='e', tp_pct=50)['content'][0]['text'])
    assert d['state'] == 'queued', d
    req = sqlite3.connect(t.db_path).execute("SELECT request_id,detail_json FROM desk_paper_requests").fetchone()
    (tmp_path / 'f').mkdir()
    r = Rig(tmp_path / 'f')
    r.market = Market(network, mint, pool)
    Path(r.cfg['book_policy']).write_text(json.dumps(dict(policy=dict(POLICY, rug_rails=dict(holders_min=None)))))
    r.f = r.start()
    conn = sqlite3.connect(r.tmp / 'o.db')
    conn.execute('INSERT INTO desk_paper_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', (req[0], 'order', 'ep', ACTOR, 1, r.now, 't1', network, mint, pool, None, 'why', req[1]))
    conn.commit(); conn.close()
    assert r.tick()['results'][0] == 'filled'
    assert ('/latest/dex/pairs/%s/' % network) in r.market.urls[0]                                    # priced on that network's chain
    r.tick()
    assert r.q('SELECT count(*) FROM marks')[0][0] >= 1
    r.market.price = 1.6                                                                               # +60 %, past the 50 % take-profit
    r.tick(); r.tick()
    assert r.q('SELECT state,exit_reason FROM orders') == [('closed', 'tp')]
