import json
import sqlite3

from sniper_office.services import omo_pipeline as P


def test_cycle_dossier_keeps_last_five_with_exact_pool_outcomes():
    conn = sqlite3.connect(':memory:')
    now = 1000
    mint, pool = '0x' + 'a' * 40, '0x' + 'b' * 40
    row = dict(network='base', mint=mint, pool=pool, symbol='X', model_symbol='X')
    observed = []

    def reason(_, package):
        observed.append(package.get('coin_dossiers'))
        return dict(text=json.dumps(dict(verdicts=[dict(symbol='X', call='buying', reason='buyers lead')],
                                          fomo=50)))

    for step in range(7):
        current = dict(row, market=dict(market_fetched_at=now, price_usd=1 + step, flow=dict(volume_usd={'h1': 10 + step})))
        P.cycle(conn, clock=lambda: now, gather=lambda _: dict(candidates=[current]),
                reason=reason, place=lambda *_: dict(state='refused', reason='omo_gate:crowd_heat'))
        now += 100
    calls = observed[-1][0]['calls']
    assert [call['cycle_id'] for call in calls] == [6, 5, 4, 3, 2]
    assert calls[0]['reason'] == 'buyers lead'
    assert calls[0]['order']['reason'] == 'omo_gate:crowd_heat'
    assert calls[0]['later']['price_usd'] == 7
    assert calls[0]['later']['flow']['volume_1h_usd'] == 16

    different_pool = dict(current, pool='0x' + 'c' * 40)
    P.cycle(conn, clock=lambda: now, gather=lambda _: dict(candidates=[different_pool]),
            reason=reason, place=lambda *_: dict(state='queued'))
    assert 'later' not in observed[-1][0]['calls'][0]
    assert observed[-1][0]['calls'][1]['later']['price_usd'] == 7

    now += 91 * 86400
    P.cycle(conn, clock=lambda: now, gather=lambda _: dict(candidates=[current]),
            reason=reason, place=lambda *_: dict(state='queued'))
    assert observed[-1] == []


def test_dossiers_have_a_separate_budget_in_both_prompt_modes(monkeypatch):
    from sniper_office.services import omo_runtime as R

    row = dict(model_symbol='X', market=dict(price_usd=1))
    dossiers = [dict(network='base', mint='0x' + 'a' * 40, calls=[dict(reason='past refusal')])]
    package = dict(candidates=[row], coin_dossiers=dossiers)
    base_bytes = len(R.bounded_prompt(dict(candidates=[row])).encode())
    monkeypatch.setattr(R, 'PROMPT_BYTES', base_bytes)
    assert json.loads(R.bounded_prompt(package))['coin_dossiers'] == dossiers
    assert json.loads(R.bounded_prompt(dict(package, follow_up={})))['coin_dossiers'] == dossiers


def test_default_dossier_cap_is_twelve_kib_and_favors_recent_calls():
    from sniper_office.services import omo_runtime as R

    dossiers = [dict(network='base', mint=str(i),
                     calls=[dict(at=n, evidence='x' * 500, reason='y' * 160) for n in range(5, 0, -1)])
                for i in range(6)]
    dropped = []
    output = json.loads(R.bounded_prompt(dict(candidates=[], coin_dossiers=dossiers), dropped=dropped))
    packed = output['coin_dossiers']
    assert len(json.dumps(packed, separators=(',', ':')).encode()) <= 12 * 1024
    assert len(packed) == len(dossiers)
    assert all(item['calls'][0]['at'] == 5 for item in packed)
    assert dropped and all(path.startswith('coin_dossiers.') for path in dropped)


def test_dossier_hydrates_marks_and_verified_order_and_stalk_outcomes(tmp_path):
    from sniper_office.services import omo_dossiers as D, omo_misses as M

    db = sqlite3.connect(':memory:')
    db.executescript(P.SCHEMA + M.SCHEMA + D.SCHEMA)
    ledger = tmp_path / 'paper.db'
    with sqlite3.connect(ledger) as c:
        c.execute('CREATE TABLE request_outcomes(request_id,kind,outcome,reason,at)')
        c.execute("INSERT INTO request_outcomes VALUES('req','order','filled',NULL,1010)")
    mint, pool = ('0x' + x * 40 for x in 'ab')
    coin = dict(network='base', mint=mint, pool=pool, symbol='X', price_usd=1, price_at=1000)

    def insert(i, at, status, **fields):
        doc = dict(id=i, at=at, state='completed', completed_at=at,
                   candidate_observations=[coin], verdicts=[dict(coin, status=status, entry='breakout')], **fields)
        db.execute('INSERT INTO cycles VALUES(?,?,?)', (i, at, json.dumps(doc)))

    insert(1, 1000, 'stalking', stalk_updates=[dict(coin, id=7, entry='breakout', expires_at=4600)])
    insert(2, 1005, 'buying', triggers=[dict(kind='stalk', stalk_id=7)],
           orders=[dict(coin, state='queued', request_id='req')])
    insert(3, 1011, 'buying', orders=[dict(coin, state='refused', reason='omo_gate:buy_pressure')])
    M.sync(db, 1011)
    D.sync(db, 1011)
    assert D.read(db, [coin], 1009, ledger_db=ledger)[0]['calls'][0]['outcome']['order']['state'] == 'queued'
    M.sample(db, [], 1905, lambda **_: (dict(pair=pool, price_usd=1.25), 1905, None))
    M.sample(db, [], 4731, None)
    refused, filled, stalk = D.read(db, [coin], 4731, ledger_db=ledger)[0]['calls']
    assert refused['outcome']['order']['rule'] == 'buy_pressure'
    assert filled['outcome']['order']['state'] == 'filled'
    assert stalk['outcome']['stalk']['entry_hit'] is True
    assert stalk['outcome']['price_change_pct']['15m']['return_pct'] == 25
    assert stalk['outcome']['price_change_pct']['60m'] == dict(return_pct=None, reason='price_observation_missing')


def test_thesis_fields_are_bounded_persisted_and_visible_to_summary():
    from sniper_office.services import omo_dossiers as D, omo_misses as M, omo_summary

    db = sqlite3.connect(':memory:')
    mint, pool = ('0x' + x * 40 for x in 'ab')
    coin = dict(network='base', mint=mint, pool=pool, symbol='X', model_symbol='X')
    candidate = dict(coin, market=dict(market_fetched_at=1000, price_usd=1))
    thesis = dict(claim='x' * 1000, catalyst='followed buys', horizon_min=15, proves_wrong='hourly buyers lose')
    checks = [dict(source='fomo', claim='volume is alive', status='verified', evidence='market.flow.volume_usd.h1'),
              dict(source='trader', claim='new product', status='verified')]
    reply = dict(verdicts=[dict(symbol='X', call='buying', reason='buyers lead', my_thesis=thesis,
                                thesis_checks=checks + [checks[0]] * 8)], fomo=30)
    doc = P.cycle(db, clock=lambda: 1000, gather=lambda _: dict(candidates=[candidate]),
                  reason=lambda *_: dict(text=json.dumps(reply)),
                  place=lambda *_: dict(state='refused', reason='omo_gate:buy_pressure'))
    verdict, = doc['verdicts']
    assert len(verdict['my_thesis']['claim']) == 240
    assert len(verdict['thesis_checks']) == 4
    assert verdict['thesis_checks'][1]['status'] == 'uncheckable'
    host_reply = P.host_trigger_buy(dict(coin, trigger=dict(kind='price_above', value=1), prior_verdict=verdict), 1.1)
    host_verdict, = P._parse(host_reply(None, None)['text'], [candidate], stalk=True)['verdicts']
    assert host_verdict['my_thesis'] == verdict['my_thesis']
    M.sync(db, 1000)
    M.sample(db, [], 1900, lambda **_: (dict(pair=pool, price_usd=1.25), 1900, None))
    D.sync(db, 1900)
    entry, = D.read(db, [coin], 1900)[0]['calls']
    assert entry['my_thesis'] == verdict['my_thesis'] and entry['thesis_checks'] == verdict['thesis_checks']
    grade = entry['outcome']['thesis_grade']
    assert grade['horizon_mark'] == '15m' and grade['marks']['15m']['direction'] == 'up'
    assert grade['marks']['60m']['reason'] == 'horizon_pending'
    assert grade['gate']['rule'] == 'buy_pressure'
    daily, = omo_summary.inputs(db, 1900, None)['dossiers'][0]['calls']
    assert daily['my_thesis'] == entry['my_thesis']
    assert daily['outcome']['thesis_grade'] == grade
