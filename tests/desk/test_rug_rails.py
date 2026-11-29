"""Coin desk hard rug rails (book policy rug_rails): each rail refuses by name, an unknown number refuses as rug_check_unknown:<field>, and the two real 2026-11-26 entries the operator flagged are refused."""
import json
import sqlite3
from pathlib import Path

import pytest

from sniper_office.desk import paper as P
from test_desk_plugin import NOW, desk, ledger, seat, write_json

FIX = Path(__file__).parent / 'fixtures'
PLAN = dict(reason='why', thesis='t', disproof='d', exit_plan='e')
GOOD = dict(top10_pct=20., holders=300., liquidity_usd=50000., vol24h_mcap=2., pool_age_s=7200., pool_share_pct=60.)


def real(name):
    return json.loads((FIX / ('rug_%s.json' % name)).read_text())['evidence']


@pytest.mark.parametrize('field,value,reason', [
    ('top10_pct', 50.1, 'rug_rail:top10_pct'), ('holders', 99., 'rug_rail:holders'), ('liquidity_usd', 19999., 'rug_rail:liquidity_usd'),
    ('vol24h_mcap', 10.5, 'rug_rail:vol24h_mcap'), ('top10_pct', None, 'rug_check_unknown:top10_pct'), ('holders', None, 'rug_check_unknown:holders'),
    ('liquidity_usd', None, 'rug_check_unknown:liquidity_usd'), ('vol24h_mcap', None, 'rug_check_unknown:vol24h_mcap'), ('pool_age_s', None, 'rug_check_unknown:pool_age_s')])
def test_each_rail_refuses_by_name(field, value, reason):
    assert P.rug_refusal({}, GOOD) is None
    assert P.rug_refusal({}, dict(GOOD, **{field: value}))[0] == reason


def test_young_pool_with_most_supply_in_the_pool_refuses_unless_widely_held():
    young = dict(GOOD, pool_age_s=600., pool_share_pct=85.)
    assert P.rug_refusal({}, young)[0] == 'rug_rail:young_pool_share'
    assert P.rug_refusal({}, dict(young, holders=501.)) is None                       # widely held: exempt
    assert P.rug_refusal({}, dict(young, pool_share_pct=80.)) is None                 # at the limit: allowed
    assert P.rug_refusal({}, dict(young, pool_age_s=1800.)) is None                   # 30 min old: not young
    assert P.rug_refusal({}, dict(young, pool_share_pct=None))[0] == 'rug_check_unknown:pool_share_pct'
    assert P.rug_refusal(dict(young_pool_share_max=90.), young) is None               # the limits come from the policy


@pytest.mark.parametrize('name,age,share', [('yaranaika', 406, 89.77), ('jacket', 92, 90.67)])
def test_the_two_flagged_entries_are_refused(name, age, share):
    ev = real(name)
    n = P.rug_numbers(ev, None, ev['market']['fetched_at'])
    assert round(n['pool_age_s']) == age and round(n['pool_share_pct'], 2) == share
    assert P.rug_refusal({}, n)[0] == 'rug_check_unknown:holders'                     # no holder count is collected today
    assert P.rug_refusal({}, dict(n, holders=150.))[0] == 'rug_rail:young_pool_share'  # and with one, the young pool rail holds them


def test_a_rail_set_to_null_is_off_and_the_young_pool_rail_still_holds_the_flagged_coins():
    off = dict(holders_min=None)
    assert P.rug_refusal(off, dict(GOOD, holders=None)) is None
    for name in ('yaranaika', 'jacket'):
        ev = real(name)
        assert P.rug_refusal(off, P.rug_numbers(ev, None, ev['market']['fetched_at']))[0] == 'rug_rail:young_pool_share'


def test_hooks_for_blacklist_and_bundles():
    assert P.rug_refusal({}, dict(GOOD, blacklisted=['creator']))[0] == 'blacklisted:creator'
    assert P.rug_refusal({}, dict(GOOD, bundled_pct=None)) is None                     # no bundled_pct_max configured: not enforced yet
    assert P.rug_refusal(dict(bundled_pct_max=25.), dict(GOOD, bundled_pct=30.)) == ('rug_rail:bundled_pct', dict(value=30., limit=25.))
    assert P.rug_refusal(dict(bundled_pct_max=25.), dict(GOOD, bundled_pct=None))[0] == 'rug_check_unknown:bundled_pct'
    ev = dict(checks=dict(blacklist=dict(hits=[dict(kind='creator', address='x')]), bundle=dict(bundled_pct=12.5)))
    n = P.rug_numbers(ev, None, NOW)
    assert n['blacklisted'] == ['creator'] and n['bundled_pct'] == 12.5


def ticket_row(tid, evidence):
    return (tid, 'solana', 'mint_' + tid, 'pool_' + tid, '2027-01-15T08:00:00+00:00', json.dumps(dict(evidence=evidence)))


def env(tmp_path, monkeypatch, evidence, role='scout', rug=None, read=None):
    calls = []
    def fake_read(**kw):
        calls.append(kw)
        return read if read is not None else (None, NOW, 'pair_not_found')
    monkeypatch.setattr(P.M, 'read_pair', fake_read)
    monkeypatch.setattr(P.F, 'public_presence', lambda snap, mint, network, net=None: dict(listed_links=snap.get('listed_links'), presence_state='known' if isinstance(snap.get('listed_links'), list) else 'unknown', presence_sources={}))
    monkeypatch.setattr(P.M, 'net', lambda: None)
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=None)))   # no store, no network in tests
    monkeypatch.setattr(P.CW, 'count_for_order', lambda *a: pytest.fail('holder count fetched'))
    monkeypatch.setattr(P.CW, 'j7_order_evidence', lambda *a: pytest.fail('j7 evidence fetched'))
    pol = dict(rail_bounds=dict(sl_pct=[10, 40], tp_pct=[15, 150]))
    if rug is not None:
        pol['rug_rails'] = rug
    cfg = dict(desk_db=desk(tmp_path / 'd.db', [ticket_row('a', evidence)]), ledger_db=ledger(tmp_path / 'l.db', []),
               book_policy=write_json(tmp_path / 'bp.json', dict(policy=pol)))
    return seat(tmp_path, monkeypatch, role=role, cfg=cfg), calls


def j(out):
    return json.loads(out['content'][0]['text'])


def fresh(evidence, holders):
    ev = json.loads(json.dumps(evidence))
    ev['market']['fetched_at'] = NOW - 10
    ev['market']['pair_created_at_ms'] = (NOW - 4000) * 1000.
    ev['checks']['holders']['holder_count'] = holders
    ev['checks']['holders']['holder_count_at'] = NOW - 30
    return ev


def test_paper_order_applies_the_rails_for_scout_and_the_copy_lane(tmp_path, monkeypatch):
    ev = fresh(real('yaranaika'), 300)
    for role in ('scout', 'copy_desk'):
        (tmp_path / role).mkdir()
        t, _ = env(tmp_path / role, monkeypatch, dict(ev, checks=dict(ev['checks'], holders=dict(ev['checks']['holders'], holder_count=40))), role=role, rug={})
        kw = dict(sl_pct=20, tp_pct=50) if role == 'copy_desk' else {}
        d = j(P.paper_order(t, 'a', **PLAN, **kw))
        assert d['state'] == 'refused' and d['reason'] == 'rug_rail:holders' and d['value'] == 40 and d['limit'] == 100
    (tmp_path / 'ok').mkdir()
    t, calls = env(tmp_path / 'ok', monkeypatch, ev, rug={})
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued' and calls == []      # fresh ticket: no live re-read


def test_a_stale_ticket_is_reread_live_and_a_failed_read_refuses(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    ev['market']['fetched_at'] = NOW - 600                                            # older than 2 min
    t, calls = env(tmp_path, monkeypatch, ev, rug={})
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'rug_check_unknown:market_data' and calls == [dict(mint='mint_a', pool='pool_a', chain='solana')]
    (tmp_path / 'x').mkdir()
    snap = dict(ev['market'], liquidity_usd=0.)                                        # the live read says the pool was pulled
    t, _ = env(tmp_path / 'x', monkeypatch, ev, rug={}, read=(snap, NOW, None))
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'rug_rail:liquidity_usd'


def test_a_book_without_rug_rails_is_unchanged_and_an_unreadable_policy_refuses(tmp_path, monkeypatch):
    t, _ = env(tmp_path, monkeypatch, real('jacket'))
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued'
    Path(t.cfg['book_policy']).write_text('not json')
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'book_policy_unknown'
    assert not sqlite3.connect(t.db_path).execute("SELECT 1 FROM desk_paper_requests WHERE ticket_id='a' AND kind='order' AND reason IS NULL").fetchall()


def test_j7_ticket_takes_order_time_evidence_and_records_the_resolved_pool(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), 300)
    good = dict(network_id='solana', mint='mint_a', pool='RESOLVED', market=ev['market'], checks=dict(ev['checks']))
    t, _ = env(tmp_path, monkeypatch, dict(signal=dict(side='buy'), trader='t1', mint='mint_a'), rug={})
    seen = []
    monkeypatch.setattr(P.CW, 'j7_order_evidence', lambda mint, pool, path, now: seen.append((mint, pool)) or (good, None))
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued' and seen == [('mint_a', 'pool_a')]
    assert sqlite3.connect(t.db_path).execute("SELECT pool FROM desk_paper_requests WHERE kind='order'").fetchall() == [('RESOLVED',)]
    (tmp_path / 'x').mkdir()
    t, _ = env(tmp_path / 'x', monkeypatch, dict(signal=dict(side='buy')), rug={})
    monkeypatch.setattr(P.CW, 'j7_order_evidence', lambda *a: (None, 'pool_identity_unknown'))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'rug_check_unknown:j7_evidence' and d['why'] == 'pool_identity_unknown'


def test_holder_count_is_fetched_only_when_the_rail_is_on_and_the_ticket_lacks_it(tmp_path, monkeypatch):
    ev = fresh(real('yaranaika'), None)
    t, _ = env(tmp_path, monkeypatch, ev, rug={})
    monkeypatch.setattr(P.CW, 'count_for_order', lambda mint, program, path: (23, None))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'rug_rail:holders' and d['value'] == 23          # the operator's count for this coin
    (tmp_path / 'x').mkdir()
    t, _ = env(tmp_path / 'x', monkeypatch, ev, rug=dict(holders_min=None))   # rail off: no fetch (the stub fails the test if called)
    assert j(P.paper_order(t, 'a', **PLAN))['state'] == 'queued'


def test_a_stored_blacklist_hit_refuses_even_when_the_ticket_is_clean(tmp_path, monkeypatch):
    t, _ = env(tmp_path, monkeypatch, fresh(real('jacket'), 300), rug={})
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[dict(kind='creator', address='C', reason='rugged', at=NOW - 10)]), bundle=dict(bundled_pct=None)))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'blacklisted:creator' and d['kinds'] == ['creator']


def test_a_stored_hit_refuses_before_any_network_read(tmp_path, monkeypatch):
    ev = fresh(real('jacket'), None)
    ev['market']['fetched_at'] = NOW - 600                                            # stale: would need a live re-read
    t, calls = env(tmp_path, monkeypatch, ev, rug={})
    monkeypatch.setattr(P.CW, 'entry_checks', lambda *a: dict(blacklist=dict(hits=[dict(kind='wallet', address='W')]), bundle=dict(bundled_pct=None)))
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'blacklisted:wallet' and calls == []    # no pair read, no holder count (that stub fails if called)


def test_book_policy_read_shows_the_frozen_exit_policy_to_any_seat(tmp_path, monkeypatch):
    pol = dict(max_hold_s=1800., catastrophe_pct=55., rail_bounds=dict(sl_pct=[10, 40], tp_pct=[15, 150]), clip_usd=25., rug_rails=dict(holders_min=None))
    cfg = dict(book_policy=write_json(tmp_path / 'bp.json', dict(label='pilot', policy=pol)))
    d = j(P.book_policy_read(seat(tmp_path, monkeypatch, role='researcher', cfg=cfg)))
    assert d['state'] == 'known' and d['label'] == 'pilot' and len(d['version']) == 16
    assert d['exits']['max_hold_s'] == 1800. and d['exits']['catastrophe_pct'] == 55. and d['exits']['sl_pct'] == 30.     # sl from the fill engine default
    assert 'sl_pct' in d['defaulted'] and 'max_hold_s' not in d['defaulted'] and d['seat_rail_bounds']['tp_pct'] == [15, 150]
    assert d['rug_rails']['holders_min'] is None and d['rug_rails']['liquidity_usd_min'] == 20000.
    assert j(P.book_policy_read(seat(tmp_path, monkeypatch, role='researcher', cfg={})))['reason'] == 'book_policy_unconfigured'
    Path(cfg['book_policy']).write_text('{')
    assert j(P.book_policy_read(seat(tmp_path, monkeypatch, role='researcher', cfg=cfg)))['reason'] == 'book_policy_unreadable'


@pytest.mark.parametrize('book,writeoff_s', [('omo-invest', 0), ('ordinary-paper', 1800.)])
def test_book_policy_read_resolves_zero_writeoff_for_its_book(tmp_path, monkeypatch, book, writeoff_s):
    cfg = dict(ledger_epoch=book, book_policy=write_json(tmp_path / 'bp.json', dict(policy=dict(unpriced_writeoff_s=0))))
    resolved = j(P.book_policy_read(seat(tmp_path, monkeypatch, role='researcher', cfg=cfg)))
    assert resolved['book_id'] == book
    assert resolved['exits']['unpriced_writeoff_s'] == writeoff_s
    assert ('unpriced_writeoff_s' in resolved['defaulted']) is (writeoff_s != 0)


def test_a_ticket_holder_count_older_than_90_s_is_refetched_and_evm_chains_use_the_network_counter(tmp_path, monkeypatch):
    ev = fresh(real('yaranaika'), 600)
    ev['checks']['holders']['holder_count_at'] = NOW - 120
    t, _ = env(tmp_path, monkeypatch, ev, rug={})
    monkeypatch.setattr(P.CW, 'count_for_order', lambda mint, program, path: (40, None))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'rug_rail:holders' and d['value'] == 40                # the stale 600 was not used
    (tmp_path / 'b').mkdir()
    rows = [('a', 'bsc', 'mint_a', 'pool_a', '2027-01-15T08:00:00+00:00', json.dumps(dict(evidence=fresh(real('yaranaika'), None))))]
    cfg = dict(desk_db=desk(tmp_path / 'b' / 'd.db', rows), ledger_db=ledger(tmp_path / 'b' / 'l.db', []),
               book_policy=write_json(tmp_path / 'b' / 'bp.json', dict(policy=dict(rug_rails={}))))
    t = seat(tmp_path / 'b', monkeypatch, role='scout', cfg=cfg)
    monkeypatch.setattr(P.CW, 'count_for_order', lambda *a: pytest.fail('solana counter used for bsc'))
    monkeypatch.setattr(P.CW, 'evm_count_for_order', lambda net, mint, pool, path, now: (None, 'holder_observation_missing_or_stale'))
    assert j(P.paper_order(t, 'a', **PLAN))['reason'] == 'rug_check_unknown:holders'
    monkeypatch.setattr(P.CW, 'evm_count_for_order', lambda net, mint, pool, path, now: (55, None) if (net, mint, pool) == ('bsc', 'mint_a', 'pool_a') else pytest.fail('wrong coin'))
    d = j(P.paper_order(t, 'a', **PLAN))
    assert d['reason'] == 'rug_rail:holders' and d['value'] == 55              # the bsc counter, never the solana one


def test_feed_list_and_sheet_read_name_the_ticket_network(tmp_path, monkeypatch):
    rows = [('b', 'bsc', '0xmint', '0xpool', '2027-01-15T07:59:50+00:00', json.dumps(dict(evidence=dict(checks={}))))]
    t = seat(tmp_path, monkeypatch, role='scout', cfg=dict(desk_db=desk(tmp_path / 'd.db', rows), sheet_live=False))
    assert [i['network_id'] for i in j(P.feed_list(t))['items']] == ['bsc']
    assert json.loads(P.sheet_read(t, 'b')['content'][0]['text'])['network_id'] == 'bsc'


def test_advisory_rails_record_would_block_and_the_hard_rails_still_refuse():
    adv = ('young_pool_share', 'holders_min', 'vol24h_mcap_max')
    young = dict(GOOD, holders=20., vol24h_mcap=30., pool_age_s=600., pool_share_pct=90.)
    notes = []
    assert P.rug_refusal({}, young, adv, notes) is None
    assert [x['reason'] for x in notes] == ['would_block:rug_rail:holders', 'would_block:rug_rail:vol24h_mcap', 'would_block:rug_rail:young_pool_share']
    assert P.rug_refusal({}, young)[0] == 'rug_rail:holders'                                  # other books: unchanged
    notes = []
    assert P.rug_refusal({}, dict(young, holders=None, pool_share_pct=None), adv, notes) is None   # unknown holder data is advisory too
    assert [x['reason'] for x in notes][0] == 'would_block:rug_check_unknown:holders'
    for hard in (dict(top10_pct=60.), dict(liquidity_usd=1000.), dict(liquidity_usd=None), dict(blacklisted=['creator'])):
        assert P.rug_refusal({}, dict(young, **hard), adv, []) is not None, hard                # top10 (not made advisory here), liquidity and unknown liquidity, blacklist still block
    assert P.rug_refusal(dict(bundled_pct_max=20.), dict(young, bundled_pct=30.), adv, [])[0] == 'rug_rail:bundled_pct'
    assert P.rug_refusal({}, dict(young, top10_pct=60.), ('liquidity_usd_min',), []) is not None  # liquidity cannot be made advisory


def test_omo_1_keeps_only_the_danger_rails_hard():
    adv = ('young_pool_share', 'holders_min', 'vol24h_mcap_max', 'top10_pct_max')
    rails = dict(liquidity_usd_min=15000., round_trip_loss_pct_max=8.)
    soft = dict(GOOD, top10_pct=95., holders=5., vol24h_mcap=40., pool_age_s=60., pool_share_pct=99., round_trip_loss_pct=2.)
    notes = []
    assert P.rug_refusal(rails, soft, adv, notes) is None and len(notes) == 4                  # all four recorded, none refuses
    notes = []
    assert P.rug_refusal(rails, dict(soft, top10_pct=None, vol24h_mcap=None, round_trip_loss_pct=None), adv, notes) is None
    assert {x['reason'] for x in notes} >= {'would_block:rug_check_unknown:top10_pct', 'would_block:rug_check_unknown:vol24h_mcap', 'would_block:rug_check_unknown:round_trip_loss_pct'}
    for hard, reason in ((dict(round_trip_loss_pct=9.), 'rug_rail:round_trip_loss_pct'), (dict(round_trip_loss_pct=float('inf')), 'rug_rail:round_trip_loss_pct'),
                         (dict(liquidity_usd=14999.), 'rug_rail:liquidity_usd'), (dict(liquidity_usd=None), 'rug_check_unknown:liquidity_usd'), (dict(blacklisted=['funder']), 'blacklisted:funder')):
        assert P.rug_refusal(rails, dict(soft, **hard), adv, [])[0] == reason
    assert P.rug_refusal(dict(rails, bundled_pct_max=20.), dict(soft, bundled_pct=25.), adv, [])[0] == 'rug_rail:bundled_pct'
    for status in ('kill', 'fail', 'bogus'):
        assert P.rug_numbers(dict(checks=dict(sell_probe=dict(status=status))), None, NOW)['round_trip_loss_pct'] == float('inf'), status   # a killed or unrecognised probe is unsellable
    assert P.rug_numbers(dict(checks=dict(sell_probe=dict(status='kill', round_trip_loss_pct=2.))), None, NOW)['round_trip_loss_pct'] == float('inf')   # a kill overrides its number
    assert P.rug_numbers(dict(checks=dict(sell_probe=dict(status='unknown'))), None, NOW)['round_trip_loss_pct'] is None


def test_an_unknown_round_trip_is_recorded_until_the_book_flips_it_to_refuse():
    rails = dict(round_trip_loss_pct_max=8.)
    notes = []
    assert P.rug_refusal(rails, dict(GOOD, round_trip_loss_pct=None), (), notes) is None and notes[0]['reason'] == 'would_block:rug_check_unknown:round_trip_loss_pct'
    assert P.rug_refusal(dict(rails, round_trip_unknown_refuses=True), dict(GOOD, round_trip_loss_pct=None), (), [])[0] == 'rug_check_unknown:round_trip_loss_pct'


def test_the_unknown_round_trip_flip_can_be_scoped_to_the_networks_a_probe_covers():
    rails = dict(round_trip_loss_pct_max=8., round_trip_unknown_refuses=['ethereum', 'bsc', 'base'])
    assert P.rug_refusal(rails, dict(GOOD, round_trip_loss_pct=None, network='base'), (), [])[0] == 'rug_check_unknown:round_trip_loss_pct'
    notes = []
    assert P.rug_refusal(rails, dict(GOOD, round_trip_loss_pct=None, network='monad'), (), notes) is None and notes      # uncovered chain: recorded
    assert P.rug_refusal(rails, dict(GOOD, round_trip_loss_pct=3., network='base'), (), []) is None                      # a known good round trip passes
