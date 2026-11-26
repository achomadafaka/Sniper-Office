"""omo protocol wiring (book policy omo: {since, seal}): paper_order seals every decision of an omo book before queueing (refusals too, with nothing queued); the filler verifies the seal from its own policy file, so a request cannot opt out."""
import json
import sqlite3
from pathlib import Path

import pytest

from sniper_office.desk import filler as F, paper as P, seals as SL
from test_desk_plugin import NOW, desk, ledger, seat, write_json
from test_filler import ACTOR, MINT, POLICY, POOL, Rig
from test_rug_rails import PLAN, fresh, j, real, ticket_row

OMO = dict(since=NOW - 3600, seal=True)


class Heat:
    def __init__(self, score=50., why=None):
        self.score, self.why, self.calls = score, why, []

    def score_for_pipeline(self, mint, now, *, network='solana'):
        self.calls.append(('pipeline', mint))
        return (self.score, NOW - 5, None) if self.score is not None else (None, None, self.why)

    def score_for_order(self, mint, now, *, network='solana'):
        self.calls.append(mint)
        if network != 'solana' and self.score is not None:
            return None, None, 'unsupported_network'
        return (self.score, NOW - 5, None) if self.score is not None else (None, None, self.why)


def env(tmp_path, monkeypatch, evidence, omo=OMO, rug=None, heat=None):
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    monkeypatch.setattr(P.FR, 'reader_for_config', lambda cfg: heat if heat is not None else Heat())
    pol = dict(rail_bounds=dict(sl_pct=[10, 40], tp_pct=[15, 150]), omo=omo, rug_rails=rug if rug is not None else dict(holders_min=None))
    cfg = dict(desk_db=desk(tmp_path / 'd.db', [ticket_row('a', evidence)]), ledger_db=ledger(tmp_path / 'l.db', []), book_policy=write_json(tmp_path / 'bp.json', dict(policy=pol)))
    return seat(tmp_path, monkeypatch, role='scout', cfg=cfg)


def seals_rows(tmp_path):
    with sqlite3.connect(tmp_path / 'seals.db') as c:
        return c.execute('SELECT request_id,preimage FROM seals').fetchall()


def test_an_omo_book_seals_the_queued_order_before_the_insert(tmp_path, monkeypatch):
    t = env(tmp_path, monkeypatch, fresh(real('jacket'), 300))
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued'
    (row,) = sqlite3.connect(t.db_path).execute("SELECT request_id,kind,epoch_id,actor_id,at,ticket_id,network_id,mint,pool,order_id,reason,detail_json FROM desk_paper_requests").fetchall()
    req = dict(zip(('request_id', 'kind', 'epoch_id', 'actor_id', 'at', 'ticket_id', 'network_id', 'mint', 'pool', 'order_id', 'reason', 'detail_json'), row))
    assert set(json.loads(req['detail_json'])['seal']) == {'version', 'sha256'} and json.loads(req['detail_json'])['book_id'] == P.book_id(t)
    with SL.readonly(tmp_path / 'seals.db') as c:
        assert SL.verify_request(c, req)['state'] == 'verified'
    doc = json.loads(seals_rows(tmp_path)[0][1])
    assert doc['verdict'] == 'queued' and doc['gate_results'] == [{'id': 'rug_rails', 'pass': True, 'detail': 'pass'}]


def test_an_omo_refusal_is_sealed_and_nothing_is_queued(tmp_path, monkeypatch):
    t = env(tmp_path, monkeypatch, fresh(real('jacket'), 300), rug=dict(holders_min=500))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'rug_rail:holders' and d['sealed'] is True
    assert not sqlite3.connect(t.db_path).execute('SELECT 1 FROM desk_paper_requests').fetchall()
    doc = json.loads(seals_rows(tmp_path)[0][1])
    assert doc['verdict'] == 'refused' and doc['outcome_reason'] == 'rug_rail:holders' and doc['inputs']['rug']['holders'] == 300 and doc['request']['detail']['book_id'] == P.book_id(t)


def test_a_seal_store_failure_queues_nothing_and_a_book_without_omo_is_unsealed(tmp_path, monkeypatch):
    t = env(tmp_path, monkeypatch, fresh(real('jacket'), 300))
    monkeypatch.setattr(P.SL, 'persist', lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('disk')))
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'seal_store_unavailable'
    assert not sqlite3.connect(t.db_path).execute('SELECT 1 FROM desk_paper_requests').fetchall()
    (tmp_path / 'x').mkdir()
    t = env(tmp_path / 'x', monkeypatch, fresh(real('jacket'), 300), omo=dict(since=NOW + 3600, seal=True))   # protocol not started yet
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued' and not (tmp_path / 'x' / 'seals.db').exists()


def omo_rig(tmp_path, since=NOW - 3600):
    r = Rig(tmp_path)
    Path(r.cfg['book_policy']).write_text(json.dumps(dict(policy=dict(POLICY, omo=dict(since=since, seal=True)))))
    r.f = r.start()
    return r


def sealed_request(r, rid='req1', tamper=None, strip=False):
    detail = dict(rails={})
    req = dict(request_id=rid, kind='order', epoch_id='ep', actor_id=ACTOR, at=r.now, ticket_id='t1', network_id='solana', mint=MINT, pool=POOL, order_id=None, reason='because', detail_json=detail)
    detail['seal'] = SL.persist(r.tmp / 'seals.db', req, [], {})
    if tamper:
        detail.update(tamper)
    if strip:
        detail.pop('seal')
    conn = sqlite3.connect(r.tmp / 'o.db')
    conn.execute('INSERT INTO desk_paper_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', (rid, 'order', 'ep', ACTOR, 1, r.now, 't1', 'solana', MINT, POOL, None, 'because', json.dumps(detail)))
    conn.commit(); conn.close()


@pytest.mark.parametrize('kw,result,reason', [({}, 'filled', None), (dict(strip=True), 'refused', 'seal_missing'), (dict(tamper=dict(rails=dict(sl_pct=40.))), 'refused', 'seal_mismatch:request')])
def test_the_filler_verifies_the_seal_from_its_own_policy(tmp_path, kw, result, reason):
    r = omo_rig(tmp_path)
    sealed_request(r, **kw)
    assert r.tick()['results'][0] == result
    assert r.q('SELECT reason FROM request_outcomes') == [(reason,)]


def test_an_unsealed_request_after_since_is_refused_and_one_before_since_fills(tmp_path):
    r = omo_rig(tmp_path)
    SL.persist(tmp_path / 'seals.db', dict(request_id='other', kind='order', epoch_id='ep', actor_id=ACTOR, at=r.now, ticket_id='t', network_id='solana', mint='M2', pool='P2', order_id=None, reason='x', detail_json={}), [], {})
    r.request()                                                                 # an order queued with no seal at all
    assert r.tick()['results'][0] == 'refused' and r.q('SELECT reason FROM request_outcomes') == [('seal_missing',)]
    (tmp_path / 'b').mkdir()
    r = omo_rig(tmp_path / 'b', since=NOW + 10 ** 6)                            # pre-protocol: no record, no link, fills as before
    r.request()
    assert r.tick()['results'][0] == 'filled'


def test_with_no_store_an_unlinked_request_is_refused_and_a_linked_one_waits(tmp_path):
    r = omo_rig(tmp_path)
    r.request()
    assert r.tick()['results'][0] == 'refused' and r.q('SELECT reason FROM request_outcomes') == [('seal_missing',)]
    (tmp_path / 'b').mkdir()
    r = omo_rig(tmp_path / 'b')
    r.request(seal=dict(version=SL.VERSION, sha256='0' * 64))
    assert r.tick()['results'][0] == 'deferred:seal_store_unavailable'


def gate_env(tmp_path, monkeypatch, market_edit, omo=dict(OMO, gate=True)):
    ev = fresh(real('jacket'), 300)
    ev['market'].update(market_edit)
    return env(tmp_path, monkeypatch, ev, omo=omo)


def test_the_omo_gate_runs_after_the_rug_rails_and_names_the_first_failing_rule(tmp_path, monkeypatch):
    t = gate_env(tmp_path, monkeypatch, dict(listed_links=[dict(kind='social', url='https://x.com/a')]))
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued'
    doc = json.loads(seals_rows(tmp_path)[0][1])
    assert [r['id'] for r in doc['gate_results'] if r.get('rule') == 'omo'] == ['liquidity_floor', 'volume_alive', 'buy_pressure', 'not_newborn_fade', 'public_presence', 'crowd_heat', 'cash_available', 'already_held']
    (tmp_path / 'b').mkdir()
    t = gate_env(tmp_path / 'b', monkeypatch, dict(listed_links=None))             # no info block: known empty, so no public presence
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'omo_gate:public_presence' and d['sealed'] is True
    (tmp_path / 'c').mkdir()
    t = gate_env(tmp_path / 'c', monkeypatch, dict(txns=dict(h1=dict(buys=None, sells=None)), listed_links=[dict(kind='website', url='https://a.io')]))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'omo_gate:buy_pressure' and next(r for r in d['rules'] if r['id'] == 'buy_pressure')['detail'] == 'unknown'


def test_omo_exit_profile_is_frozen_at_order_time_and_closes_on_a_liquidity_break(tmp_path):
    r = omo_rig(tmp_path, since=NOW + 10 ** 6)                                   # seals not active: this test is the exit path only
    profile = P.OMO.exit_profile(dict(omo=dict(exit=True)))
    r.request(omo_exit=profile)
    assert r.tick()['results'][0] == 'filled'
    assert json.loads(r.q('SELECT policy_json FROM orders')[0][0])['omo_exit'] == profile
    r.market.liq = 3000.                                                         # at or under omo's 4000 USD liquidity floor (from the test bounds)
    r.tick(); r.tick()
    assert r.q('SELECT state,exit_reason FROM orders') in ([('closed', 'omo:exit_liquidity_break')],)


def omo_book_rig(tmp_path, liq=100000.):
    doc = json.loads((Path(__file__).parents[2] / 'config' / 'book_policy_omo.example.json').read_text())
    doc['policy']['omo']['since'] = NOW + 10 ** 6                                  # seals not in this test: exits only
    r = Rig(tmp_path)
    Path(r.cfg['book_policy']).write_text(json.dumps(doc))
    r.f, r.market.liq = r.start(), liq
    return r, doc['policy']


def test_the_omo_book_has_no_office_sl_tp_trail_only_the_catastrophe_backstop_and_max_hold(tmp_path):
    r, pol = omo_book_rig(tmp_path)
    seen = dict(top10_pct=8., holders=300., liquidity_usd=90000., vol24h_mcap=2., pool_age_s=4000., pool_share_pct=60., blacklisted=[], bundled_pct=None, at=NOW)
    r.request(omo_exit=P.OMO.exit_profile(pol), rug=seen)
    assert r.tick()['results'][0] == 'filled'
    frozen = json.loads(r.q('SELECT policy_json FROM orders')[0][0])
    assert (frozen['sl_pct'], frozen['tp_pct'], frozen['trail_pct'], frozen['catastrophe_pct']) == (0., 0., 0., 50.) and frozen['omo_exit']['enabled'] is True
    r.market.price = 0.65                                                       # -35 %: an Office sl at 30 would have fired; here nothing does
    r.tick()
    assert r.q('SELECT state FROM orders') == [('open',)]
    r.market.price = 3.0                                                        # +200 %: no Office tp
    r.tick()
    assert r.q('SELECT state FROM orders') == [('open',)]
    r.market.price = 0.45                                                       # -55 %: the backstop
    r.tick()
    assert r.q('SELECT state,exit_reason FROM orders') == [('closed', 'catastrophe')]


def test_the_omo_book_refuses_seat_rails(tmp_path, monkeypatch):
    doc = json.loads((Path(__file__).parents[2] / 'config' / 'book_policy_omo.example.json').read_text())
    t = env(tmp_path, monkeypatch, fresh(real('jacket'), 300), omo=dict(OMO, gate=False))
    Path(t.cfg['book_policy']).write_text(json.dumps(dict(doc, policy=dict(doc['policy'], omo=dict(OMO, gate=False)))))
    assert j(P.paper_order(t, 'a', sl_pct=20, **PLAN))['reason'] == 'rail_out_of_bounds:sl_pct'


def test_crowd_heat_is_host_computed_after_the_rug_rails_and_sealed(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    heat = Heat(95.)
    t = env(tmp_path, monkeypatch, ev, omo=dict(OMO, gate=True), heat=heat)
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'omo_gate:crowd_heat' and heat.calls == ['mint_a']
    assert json.loads(seals_rows(tmp_path)[0][1])['inputs']['rug']['fomo'] == dict(score=95., fetched_at=NOW - 5, reason=None, formula='office-crowdheat')
    (tmp_path / 'b').mkdir()
    t = env(tmp_path / 'b', monkeypatch, ev, omo=dict(OMO, gate=True), heat=Heat(None, 'fomo_unavailable'))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'omo_gate:crowd_heat' and next(r for r in d['rules'] if r['id'] == 'crowd_heat')['detail'] == 'unknown'
    (tmp_path / 'c').mkdir()
    heat = Heat(50.)
    t = env(tmp_path / 'c', monkeypatch, ev, omo=dict(OMO, gate=True), rug=dict(holders_min=500), heat=heat)
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'rug_rail:holders' and heat.calls == []     # never read before the rug rails pass


def test_crowd_heat_is_not_applicable_on_a_chain_fomo_does_not_cover(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    monkeypatch.setattr(P.FR, 'reader_for_config', lambda cfg: Heat())
    rows = [('a', 'bsc', 'mint_a', 'pool_a', '2027-01-15T08:00:00+00:00', json.dumps(dict(evidence=ev)))]
    pol = dict(omo=dict(OMO, gate=True), rug_rails=dict(holders_min=None))
    t = seat(tmp_path, monkeypatch, role='scout', cfg=dict(desk_db=desk(tmp_path / 'd.db', rows), ledger_db=ledger(tmp_path / 'l.db', []), book_policy=write_json(tmp_path / 'bp.json', dict(policy=pol))))
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued'
    heat = next(r for r in json.loads(seals_rows(tmp_path)[0][1])['gate_results'] if r['id'] == 'crowd_heat')
    assert heat['pass'] is True and heat['detail'] == 'not_applicable:bsc'


def test_a_mapped_non_solana_chain_with_no_score_refuses(tmp_path, monkeypatch):
    class Mapped(Heat):
        def score_for_order(self, mint, now, *, network='solana'):
            return None, None, 'provider_unavailable'
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))
    monkeypatch.setattr(P.FR, 'reader_for_config', lambda cfg: Mapped())
    rows = [('a', 'bsc', 'mint_a', 'pool_a', '2027-01-15T08:00:00+00:00', json.dumps(dict(evidence=ev)))]
    pol = dict(omo=dict(OMO, gate=True), rug_rails=dict(holders_min=None))
    t = seat(tmp_path, monkeypatch, role='scout', cfg=dict(desk_db=desk(tmp_path / 'd.db', rows), ledger_db=ledger(tmp_path / 'l.db', []), book_policy=write_json(tmp_path / 'bp.json', dict(policy=pol))))
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'omo_gate:crowd_heat'


def test_on_an_advisory_book_the_would_block_is_sealed_and_the_order_queues_and_fills(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 40)                                                   # 40 holders, a 97 s old pool with 90 % in the pool
    t = env(tmp_path, monkeypatch, ev, rug={})
    pol = json.loads(Path(t.cfg['book_policy']).read_text())
    pol['policy']['rug_rails_advisory'] = ['young_pool_share', 'holders_min', 'vol24h_mcap_max']
    Path(t.cfg['book_policy']).write_text(json.dumps(pol))
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued'
    doc = json.loads(seals_rows(tmp_path)[0][1])
    assert [g['detail'] for g in doc['gate_results'] if g['id'] == 'rug_advisory'] == ['would_block:rug_rail:holders']
    seen = json.loads(sqlite3.connect(t.db_path).execute('SELECT detail_json FROM desk_paper_requests').fetchone()[0])['rug']
    r = Rig(tmp_path / 'fill') if (tmp_path / 'fill').mkdir() is None else None
    Path(r.cfg['book_policy']).write_text(json.dumps(dict(policy=dict(POLICY, rug_rails={}, rug_rails_advisory=pol['policy']['rug_rails_advisory']))))
    r.f = r.start()
    r.request(rug=dict(seen, at=NOW))
    assert r.tick()['results'][0] == 'filled'                                         # the filler applies the same advisory list


def test_omo_presence_on_a_live_reread_uses_the_presence_helper_and_unknown_is_not_empty(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market']['fetched_at'] = NOW - 600                                       # stale: re-read live
    snap = dict(ev['market'], fetched_at=NOW - 1, listed_links=None)
    def run(name, presence):
        (tmp_path / name).mkdir()
        t = env(tmp_path / name, monkeypatch, ev, omo=dict(OMO, gate=True))
        monkeypatch.setattr(P.M, 'read_pair', lambda **kw: (snap, NOW, None))
        monkeypatch.setattr(P.M, 'net', lambda: 'NET')
        calls = []
        monkeypatch.setattr(P.F, 'public_presence', lambda s, mint, network, net=None: calls.append((mint, network, net)) or presence)
        d = j(P.paper_order(t, 'a', **PLAN))
        return d, calls
    d, calls = run('known', dict(listed_links=[dict(kind='social', url='https://x.com/a')], presence_state='known', presence_sources={}))
    assert d['state'] == 'queued' and calls == [('mint_a', 'solana', 'NET')]
    d, _ = run('unknown', dict(listed_links=None, presence_state='unknown', presence_sources=dict(geckoterminal_token_info='http_503')))
    assert d['reason'] == 'omo_gate:public_presence' and next(r for r in d['rules'] if r['id'] == 'public_presence')['detail'] == 'unknown'
    d, _ = run('empty', dict(listed_links=[], presence_state='known', presence_sources={}))
    assert d['reason'] == 'omo_gate:public_presence' and next(r for r in d['rules'] if r['id'] == 'public_presence')['detail'] != 'unknown'


def test_the_pipeline_orders_through_paper_order_with_the_cycle_sealed_and_model_fomo_only_as_commentary(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    t = env(tmp_path, monkeypatch, ev, omo=dict(OMO, gate=True), heat=Heat(50.))
    conn = sqlite3.connect(t.db_path)
    conn.execute("UPDATE office_v2_roster SET role='omo'"); conn.commit(); conn.close()
    cfg = dict(t.cfg, office_db=str(t.db_path))
    d = P.host_order(cfg, t.actor, 'a', dict(thesis='breakout with buyers', invalidation='loses the pool', fomo=99, model='claude-opus-5-5'), 'cyc-1', clock=lambda: NOW)
    assert d['state'] == 'queued', d
    detail = json.loads(sqlite3.connect(t.db_path).execute('SELECT detail_json FROM desk_paper_requests').fetchone()[0])
    assert detail['pipeline'] == dict(cycle_id='cyc-1', model='claude-opus-5-5', model_fomo=99) and detail['plan']['thesis'] == 'breakout with buyers'
    doc = json.loads(seals_rows(tmp_path)[0][1])
    assert doc['request']['detail']['pipeline']['cycle_id'] == 'cyc-1'
    assert next(g for g in doc['gate_results'] if g['id'] == 'crowd_heat')['pass'] is True   # host heat 50 gates; the model's 99 (out of range) does not
    conn = sqlite3.connect(t.db_path)
    conn.execute("UPDATE office_v2_roster SET role='scout'"); conn.commit(); conn.close()
    assert P.host_order(cfg, t.actor, 'a', dict(thesis='x'), 'cyc-2', clock=lambda: NOW)['reason'] == 'pipeline_seat_not_omo'


def test_the_pipeline_defaults_missing_omo_inputs_to_zero_like_the_original_and_seals_which(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market'].update(txns=dict(h1=dict(buys=None, sells=None)), listed_links=[dict(kind='social', url='https://x.com/a')])
    t = env(tmp_path, monkeypatch, ev, omo=dict(OMO, gate=True), heat=Heat(50.))
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'omo_gate:buy_pressure'        # a seat order: unknown fails as unknown
    conn = sqlite3.connect(t.db_path)
    conn.execute("UPDATE office_v2_roster SET role='omo'"); conn.commit(); conn.close()
    d = P.host_order(dict(t.cfg, office_db=str(t.db_path)), t.actor, 'a', dict(thesis='x', invalidation='y'), 'cyc-9', clock=lambda: NOW)
    assert d['reason'] == 'omo_gate:buy_pressure'                                          # the original: 0 buys vs 0 sells fails buy pressure
    doc = json.loads(seals_rows(tmp_path)[-1][1])
    assert {g['detail'] for g in doc['gate_results'] if g['id'] == 'omo_input'} == {'defaulted:buys1h', 'defaulted:sells1h'}


def test_cash_and_already_held_read_the_live_book(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    t = env(tmp_path, monkeypatch, ev, omo=dict(OMO, gate=True))
    with sqlite3.connect(t.cfg['ledger_db']) as c:
        c.execute("INSERT INTO orders(order_id,book_id,mint,state) VALUES('o1','ep','mint_a','open')")
        c.execute("INSERT INTO cashflows VALUES('o1',-990.,0)")
    d = j(P.paper_order(t, 'a', **PLAN))
    rules = {r['id']: r for r in d['rules']}
    assert d['reason'] == 'omo_gate:cash_available' and rules['cash_available']['detail'] == 'cash 10.00, ticket 25.00'
    assert rules['already_held'] == {'id': 'already_held', 'pass': False, 'detail': 'size already on'}


@pytest.mark.parametrize('edit', [dict(omo=dict(OMO, gate=False)), dict(omo=dict(gate=True, seal=False, since=NOW - 3600)), dict(omo=dict(OMO, gate=True, since=NOW + 3600)), dict(rug_rails=None), dict(omo=None)])
def test_a_pipeline_order_is_refused_unless_rails_gate_and_seal_are_all_on(tmp_path, monkeypatch, edit):
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    t = env(tmp_path, monkeypatch, ev, omo=dict(OMO, gate=True), heat=Heat(50.))
    pol = json.loads(Path(t.cfg['book_policy']).read_text())
    for k, v in edit.items():
        if v is None:
            pol['policy'].pop(k, None)
        else:
            pol['policy'][k] = v
    Path(t.cfg['book_policy']).write_text(json.dumps(pol))
    conn = sqlite3.connect(t.db_path)
    conn.execute("UPDATE office_v2_roster SET role='omo'"); conn.commit(); conn.close()
    d = P.host_order(dict(t.cfg, office_db=str(t.db_path)), t.actor, 'a', dict(thesis='x', invalidation='y'), 'cyc-3', clock=lambda: NOW)
    assert d['reason'] == 'pipeline_requires_omo_protocol'
    assert not sqlite3.connect(t.db_path).execute('SELECT 1 FROM desk_paper_requests').fetchall()


def test_the_pipeline_uses_the_original_crowd_heat_formula_and_seats_the_office_one(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    heat = Heat(50.)
    t = env(tmp_path, monkeypatch, ev, omo=dict(OMO, gate=True), heat=heat)
    conn = sqlite3.connect(t.db_path)
    conn.execute("UPDATE office_v2_roster SET role='omo'"); conn.commit(); conn.close()
    assert P.host_order(dict(t.cfg, office_db=str(t.db_path)), t.actor, 'a', dict(thesis='x', invalidation='y'), 'cyc-5', clock=lambda: NOW)['state'] == 'queued'
    assert heat.calls == [('pipeline', 'mint_a')]
    fomo = json.loads(seals_rows(tmp_path)[0][1])['inputs']['rug']['fomo']
    assert fomo['formula'] == 'omo-pipeline-crowdheat-v1' and fomo['score'] == 50.


@pytest.mark.parametrize('advisory,score,seat_call,queued', [
    (True, 100, False, True),
    (True, None, False, True),
    (False, 100, False, False),
    (True, 100, True, False),
])
def test_heat_advisory_only_applies_to_the_host_pipeline(tmp_path, monkeypatch, advisory, score, seat_call, queued):
    ev = fresh(real('jacket'), 300)
    ev['market']['listed_links'] = [dict(kind='social', url='https://x.com/a')]
    t = env(tmp_path, monkeypatch, ev, omo=dict(OMO, gate=True), heat=Heat(score, 'rate_limited'))
    path = Path(t.cfg['book_policy'])
    policy = json.loads(path.read_text())
    policy['policy']['omo_heat_advisory'] = advisory
    path.write_text(json.dumps(policy))
    with sqlite3.connect(t.db_path) as conn:
        conn.execute("UPDATE office_v2_roster SET role='omo'")
    reply = (j(P.paper_order(t, 'a', **PLAN)) if seat_call else
             P.host_order(dict(t.cfg, office_db=str(t.db_path)), t.actor, 'a',
                          dict(thesis='x', invalidation='y'), 'cyc-6', clock=lambda: NOW))
    seal = json.loads(seals_rows(tmp_path)[0][1])
    assert seal['inputs']['rug']['fomo']['score'] == score
    heat_rule = next(r for r in seal['gate_results'] if r['id'] == 'crowd_heat')
    if queued:
        assert reply['state'] == 'queued'
        warning, = reply['rules']
        assert warning['pass'] is True and warning['heat'] == score
        assert warning['detail'].startswith('would_block:')
        assert heat_rule == dict(warning, rule='omo')
    else:
        assert reply['reason'] == 'omo_gate:crowd_heat'
        assert heat_rule['pass'] is False
