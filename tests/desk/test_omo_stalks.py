from contextlib import closing
import json
import sqlite3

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

    def sheet(seat, network, mint, now, *, pool):
        calls.append((network, mint, pool, now))
        return dict(state='observed', pool=pool, price_usd=1.2)

    monkeypatch.setattr(R.watch, 'sheet', sheet)
    package = runtime.gather_stalk(row, 1200)
    assert calls == [(row['network'], row['mint'], row['pool'], 1200)]
    assert package['follow_up']['prior_verdict'] == row['prior_verdict']
    candidate, = package['candidates']
    assert runtime.place(candidate, {}, 12) == dict(state='refused', reason='stalk_expired')
