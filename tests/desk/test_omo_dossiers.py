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
