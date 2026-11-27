from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office.services import omo_pipeline as P, omo_stalks as S


def insert(conn, cycle_id, at, **payload):
    with conn:
        conn.execute('INSERT INTO cycles VALUES(?,?,?)', (cycle_id, at, json.dumps(
            dict(id=cycle_id, at=at, completed_at=at, state='completed', **payload))))


def verdict(i, status='stalking'):
    return dict(network='base', mint=f'0x{i:040x}', pool='0x'+'f'*40, symbol=f'C{i}', status=status,
                entry='reclaim 1', invalidation='below .8', reason='fixture')


def test_cap_followups_and_expiry_are_durable(tmp_path):
    path = tmp_path / 'journal.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(P.SCHEMA + S.SCHEMA)
        insert(conn, 1, 1000, verdicts=[verdict(i) for i in range(9)])
        S.sync(conn, 1000)
        assert len(S.active(conn, 1000)) == 8
        assert S.due(conn, 1149) is None
        original = S.due(conn, 1150)
        assert original['entry'] == 'reclaim 1' and original['expires_at'] == 4600
        assert len(P.recent(path)['cycles'][0]['stalk_updates']) == 9
        follow = dict(kind='stalk', stalk_id=original['id'], network=original['network'], mint=original['mint'])
        insert(conn, 2, 1150, triggers=[follow], verdicts=[verdict(0, 'pass')], cost_usd=.01)
        S.sync(conn, 1150)
        assert len(S.active(conn, 1150)) == 7
        update, = P.recent(path)['cycles'][0]['stalk_updates']
        assert update['state'] == 'passed' and update['last_cost_usd'] == .01
        assert S.active(conn, 4600) == []
    with closing(sqlite3.connect(path)) as conn:
        S.sync(conn, 4600)
        assert S.due(conn, 4600) is None


def test_followup_model_package_ignores_full_cycle_history():
    from sniper_office.services.omo_runtime import bounded_prompt
    c = dict(verdict(0), model_symbol='C0', market=dict(state='observed'), required_verdict=True)
    compact = json.loads(bounded_prompt(dict(candidates=[c], follow_up={'entry':'reclaim 1'},
                                             remember=[{'note':'full cycle history'}], book={'secret_fixture':1})))
    assert len(compact['candidates']) == 1
    assert compact['follow_up']['entry'] == 'reclaim 1'
    assert 'remember' not in compact and 'book' not in compact


def test_recheck_reads_only_the_bound_pool_and_refuses_expired_buys(tmp_path, monkeypatch):
    from sniper_office.services import omo_runtime as R

    paper = tmp_path / 'config.json'
    paper.write_text(json.dumps(dict(actor='old-omo', role='omo', ledger_epoch='omo-1')))
    runtime = R.Runtime(dict(model_seat=dict(actor='pipeline'), paper_seat_config=paper), clock=lambda: 1300)
    row = dict(verdict(0), expires_at=1300, prior_verdict=verdict(0))
    monkeypatch.setattr(runtime, '_seat', lambda: object())
    calls = []

    def sheet(seat, network, mint, now, *, pool, fomo):
        calls.append((network, mint, pool, now))
        assert fomo == 'theses'
        return dict(state='observed', pool=pool, price_usd=1.2,
                    fomo_theses=dict(state='known', fetched_at=1199, theses=[]))

    monkeypatch.setattr(R.watch, 'sheet', sheet)
    refusal = dict(rule_id='crowd_heat', detail='host crowd heat 100', count=1)
    package = runtime.gather_stalk(dict(row, last_gate_refusal=refusal), 1200)
    assert calls == [(row['network'], row['mint'], row['pool'], 1200)]
    assert package['follow_up']['prior_verdict'] == row['prior_verdict']
    prompt = json.loads(R.bounded_prompt(package))
    assert 'crowd_heat' not in prompt['candidates'][0]['market']
    assert prompt['follow_up']['last_gate_refusal'] == dict(refusal, current_gate_status='obsolete')
    candidate, = package['candidates']
    assert runtime.place(candidate, {}, 12) == dict(state='refused', reason='stalk_expired')


def test_repeated_gate_refusal_ends_stalk_and_keeps_both_receipts(tmp_path):
    path = tmp_path / 'journal.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(P.SCHEMA + S.SCHEMA)
        insert(conn, 1, 1000, verdicts=[verdict(0)])
        S.sync(conn, 1000)
        stalk = S.due(conn, 1150)
        trigger = dict(kind='stalk', stalk_id=stalk['id'])
        order = dict(state='refused', reason='omo_gate:buy_pressure',
                     rules=[{'id': 'buy_pressure', 'pass': False, 'detail': '1h buys 5, sells 8'}])
        for cycle_id, at in [(2, 1150), (3, 1300)]:
            insert(conn, cycle_id, at, triggers=[trigger], verdicts=[verdict(0, 'buying')], orders=[order])
            S.sync(conn, at)
            latest = P.recent(path)['cycles'][0]
            receipt = latest['stalk_updates'][0]['last_gate_refusal']
            assert (receipt['rule_id'], receipt['detail'], receipt['count'], receipt['cycle_id']) == (
                'buy_pressure', order['rules'][0]['detail'], cycle_id - 1, cycle_id)
        assert S.active(conn, 1300) == []
        assert latest['stalk_updates'][0]['last_status'] == 'pass'
        assert latest['stalk_updates'][0]['last_reason'] == 'repeated_gate_refusal:buy_pressure'
        assert latest['verdicts'][0]['status'] == 'buying'


@pytest.mark.parametrize('rule,closed', [('buy_pressure', True), ('crowd_heat', False)])
def test_rollout_restores_only_current_blocking_refusals(tmp_path, rule, closed):
    with closing(sqlite3.connect(tmp_path / 'journal.db')) as conn:
        conn.executescript(P.SCHEMA + S.SCHEMA)
        insert(conn, 1, 1000, verdicts=[verdict(0)])
        S.sync(conn, 1000)
        stalk = S.due(conn, 1150)
        trigger = dict(kind='stalk', stalk_id=stalk['id'])
        order = dict(state='refused', reason=f'omo_gate:{rule}',
                     rules=[{'id': rule, 'pass': False, 'detail': 'historical refusal'}])
        insert(conn, 2, 1150, triggers=[trigger], orders=[order])
        insert(conn, 3, 1300, triggers=[trigger], orders=[order])
        with conn:
            conn.execute("UPDATE omo_stalk_state SET value=3 WHERE key='last_cycle'")
            conn.execute("UPDATE omo_stalks SET payload=json_remove(payload,'$.gate_refusals')")
        S.sync(conn, 1300)
        row = json.loads(conn.execute('SELECT payload FROM cycles WHERE id=3').fetchone()[0])
        assert row['orders'] == [order]
        if closed:
            assert S.active(conn, 1300) == []
            assert row['stalk_updates'][0]['last_gate_refusal']['count'] == 2
            assert row['stalk_updates'][0]['last_status'] == 'pass'
        else:
            assert len(S.active(conn, 1300)) == 1 and 'stalk_updates' not in row


POOL = '0x' + 'f' * 40


def snap(price=1.0, buys=10, sells=2, h1=9000.0, pool=POOL, hour=(42, 40), **market):
    return dict(pair=pool, price_usd=price, txns=dict(m5=dict(buys=buys, sells=sells), h1=dict(zip(('buys', 'sells'), hour))),
                volume_usd=dict(h1=h1), **market)


def test_trigger_is_kept_only_on_stalking_and_bounded():
    c = dict(symbol='A', model_symbol='A', network='base', mint='0x' + 'a' * 40, pool=POOL, required_verdict=True)
    t = {'kind': 'price_above', 'value': 1.2, 'within_min': 20}
    doc = lambda call: P._parse(json.dumps(dict(verdict=dict(call=call, reason='r', entry='e', invalidation='i',
                                                              trigger=t, cancel={'kind': 'price_below', 'value': .8}))), [c], stalk=True)
    v, = doc('stalking')['verdicts']
    assert v['trigger'] == dict(kind='price_above', value=1.2, within_min=20.) and v['cancel']['kind'] == 'price_below'
    assert 'trigger' not in doc('buying')['verdicts'][0] and 'trigger' not in doc('pass')['verdicts'][0]
    assert S.valid_trigger(dict(kind='buyers_lead_5m', value=50)) is None and S.valid_trigger(dict(kind='nope', value=1)) is None


def test_legacy_stalk_recheck_with_trigger_moves_to_host_checks():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript(P.SCHEMA + S.SCHEMA)
        insert(conn, 1, 1000, verdicts=[verdict(0)])
        S.sync(conn, 1000)
        original = S.due(conn, 1150)
        follow = dict(kind='stalk', stalk_id=original['id'])
        call = dict(verdict(0), trigger=dict(kind='price_above', value=1.2, within_min=10))
        insert(conn, 2, 1150, triggers=[follow], verdicts=[call])
        S.sync(conn, 1150)
        assert S.due(conn, 1150) is None
        armed, = S.armed(conn, 1150)
        assert (armed['id'], armed['pool'], armed['expires_at']) == (original['id'], original['pool'], 1750)
        assert conn.execute('SELECT expires_at FROM omo_stalks').fetchone() == (1750,)
        assert armed['trigger'] == call['trigger'] and armed['baseline'] is None


def test_check_needs_a_fresh_exact_pool_read_and_a_baseline():
    stalk = dict(pool=POOL, trigger=dict(kind='price_above', value=1.2), cancel=dict(kind='price_below', value=.8), baseline=None)
    assert S.check(stalk, snap(), 1000 - 121, 1000)[0] == 'not_checked'
    assert S.check(stalk, snap(pool='0x' + 'e' * 40), 1000, 1000)[0] == 'not_checked'
    assert S.check(dict(stalk), snap(price=1.3), 1000, 1000)[:1] == ('trigger_invalid',)   # already true at baseline
    assert S.check(stalk, snap(price=1.0), 1000, 1000)[0] == 'waiting' and stalk['baseline']['price_usd'] == 1.0
    assert S.check(dict(stalk), snap(price=.7), 1000, 1000)[0] == 'cancelled'
    assert S.check(dict(stalk), snap(price=1.25), 1000, 1000)[0] == 'fired'
    assert S.check(dict(stalk, trigger=dict(kind='buyers_lead_5m', value=2)), snap(buys=2, sells=0), 1000, 1000)[0] == 'waiting'


class _Runtime:
    paper = {}

    def __init__(self):
        self.placed = []

    def gather_stalk(self, stalk, now):
        return dict(candidates=[dict(network=stalk['network'], mint=stalk['mint'], pool=stalk['pool'], symbol=stalk['symbol'],
                                     model_symbol=stalk['symbol'], source='omo_screen', required_verdict=True,
                                     market=dict(state='observed', pool=stalk['pool']))])

    def place(self, candidate, verdict, cycle_id):
        self.placed.append((candidate['mint'], verdict['status']))
        return dict(state='queued', request_id='r1')


def test_fired_trigger_buys_through_place_once_and_closes_ordered(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'journal.db')) as conn:
        conn.executescript(P.SCHEMA + S.SCHEMA)
        v = dict(verdict(0), trigger=dict(kind='price_above', value=1.2, within_min=10.), cancel=None)
        insert(conn, 1, 1000, verdicts=[v])
        S.sync(conn, 1000)
        stalk, = S.active(conn, 1000)
        assert stalk['expires_at'] == 1600 and S.due(conn, 5000) is None   # host-checked: no model rechecks
        runtime, price = _Runtime(), [1.0]
        read = lambda **kw: (snap(price=price[0]), clock[0], None)
        clock = [1000.]
        assert P.run_triggers(conn, runtime, read, 30, clock=lambda: clock[0]) == []   # baseline, waiting
        clock[0], price[0] = 1031., 1.3
        report, = P.run_triggers(conn, runtime, read, 30, clock=lambda: clock[0])
        assert runtime.placed == [(v['mint'], 'buying')] and report['cost_usd'] == 0
        clock[0] = 1100.
        assert P.run_triggers(conn, runtime, read, 30, clock=lambda: clock[0]) == [] and len(runtime.placed) == 1
        assert S.active(conn, 1100) == []
        row, = conn.execute("SELECT payload FROM omo_stalks").fetchall()
        assert json.loads(row[0])['state'] == 'ordered'
        assert [r[0] for r in conn.execute('SELECT outcome FROM omo_trigger_checks ORDER BY id')] == ['waiting', 'fired']


def test_five_minute_trigger_waits_for_the_hour_gate_without_a_model_recheck():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript(P.SCHEMA + S.SCHEMA)
        call = dict(verdict(0), trigger=dict(kind='buyers_lead_5m', value=3, within_min=10))
        insert(conn, 1, 1000, verdicts=[call])
        S.sync(conn, 1000)
        runtime, clock = _Runtime(), [1000.]
        current = [snap(buys=5, sells=1, hour=(40, 45))]
        read = lambda **kw: (current[0], clock[0], None)
        assert P.run_triggers(conn, runtime, read, 30, clock=lambda: clock[0]) == []
        stalk, = S.active(conn, 1000)
        assert stalk['trigger'] == call['trigger'] and stalk['last_trigger_check']['reason'] == 'omo_gate:buy_pressure'
        clock[0], current[0] = 1031., snap(buys=5, sells=1, hour=(None, None))
        assert P.run_triggers(conn, runtime, read, 30, clock=lambda: clock[0]) == [] and not runtime.placed
        assert S.due(conn, 1060) is None
        clock[0], current[0] = 1062., snap(buys=5, sells=1, hour=(47, 44))
        report, = P.run_triggers(conn, runtime, read, 30, clock=lambda: clock[0])
        assert report['cost_usd'] == 0 and runtime.placed == [(call['mint'], 'buying')]
        assert list(conn.execute('SELECT outcome,reason FROM omo_trigger_checks ORDER BY id')) == [
            ('waiting', 'omo_gate:buy_pressure'), ('waiting', 'omo_gate_unknown:buy_pressure'), ('fired', None)]


def test_positive_host_trigger_still_waits_on_known_market_gate_failures():
    stalk = dict(pool=POOL, baseline={}, trigger=dict(kind='price_above', value=1.2))
    badly_thin = snap(price=1.3, liquidity_usd=14_999.)
    assert S.check(stalk, badly_thin, 1000, 1000) == ('waiting', 1.3, 'omo_gate:liquidity_floor')
    assert S.check(stalk, snap(price=1.3, h1=7_999), 1000, 1000)[2] == 'omo_gate:volume_alive'
    absent = snap(price=1.3, presence_state='known', listed_links=[])
    assert S.check(stalk, absent, 1000, 1000)[2] == 'omo_gate:public_presence'


def test_model_recheck_prompt_still_exists_for_untriggered_stalks():
    assert isinstance(S.SYSTEM, str) and 'Recheck one exact paper coin' in S.SYSTEM
