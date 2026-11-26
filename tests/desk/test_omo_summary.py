from contextlib import closing
import json
import sqlite3

from sniper_office.services import omo_pipeline as P, omo_runtime as R, omo_summary as S

DAY = 1_795_651_200  # 2026-11-26 00:00 UTC


def journal(tmp_path):
    conn = sqlite3.connect(tmp_path / 'omo.db')
    conn.executescript(P.SCHEMA + S.SCHEMA)
    return conn


def test_once_per_day_with_bounded_retry_and_cost_journal(tmp_path):
    with closing(journal(tmp_path)) as conn:
        cycle = dict(id=1, at=DAY + 100, state='completed', triggers=[],
                     verdicts=[dict(model_symbol='DOG', status='buying', reason='x' * 999)],
                     orders=[dict(mint='m', state='refused', reason='gate', gate_results=[dict(rule='crowd_heat', ok=False)])])
        conn.execute('INSERT INTO cycles(at,payload) VALUES(?,?)', (cycle['at'], json.dumps(cycle)))
        calls = []
        fail = lambda system, package: calls.append(package) or dict(reason='hourly_wake_limit', cost_usd=None)
        now = DAY + 3600
        assert S.due(conn, now)
        assert S.run(conn, now, fail)['state'] == 'failed'
        assert not S.due(conn, now + 60)            # backs off after a failure
        assert S.due(conn, now + S.RETRY_S)
        notes = calls[0]['notes']
        assert calls[0]['candidates'] == [] and len(notes['verdicts'][0]['reason']) == 200
        assert notes['orders'][0]['failed_rules'] == ['crowd_heat']
        lessons = 'L' * 5000
        ok = lambda system, package: dict(text=lessons, cost_usd=0.12, model_usage=dict(charged_tokens=900))
        doc = S.run(conn, now + S.RETRY_S, ok)
        assert doc['state'] == 'ok' and doc['cost_usd'] == 0.12 and len(doc['text'].encode()) == S.SUMMARY_BYTES
        assert not S.due(conn, now + 2 * S.RETRY_S)  # one ok summary per UTC day
        assert S.due(conn, DAY + 86400 + 1)           # next UTC day is due again
        assert S.latest(conn)['day'] == '2026-11-26'


def test_retries_stop_after_max_attempts_and_exceptions_are_journaled(tmp_path):
    def boom(system, package):
        raise ValueError('x')
    with closing(journal(tmp_path)) as conn:
        now = DAY + 10
        for i in range(S.MAX_ATTEMPTS):
            assert S.due(conn, now + i * S.RETRY_S)
            assert S.run(conn, now + i * S.RETRY_S, boom)['reason'] == 'summary_model_ValueError'
        assert not S.due(conn, now + 10 * S.RETRY_S)
        assert S.latest(conn) is None


def test_inputs_trim_to_budget():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript(P.SCHEMA)
        for i in range(400):
            cycle = dict(id=i, at=DAY + i, state='completed', triggers=[],
                         verdicts=[dict(model_symbol=f'S{i}', status='passing', reason='r' * 200)])
            conn.execute('INSERT INTO cycles(at,payload) VALUES(?,?)', (cycle['at'], json.dumps(cycle)))
        notes = S.inputs(conn, DAY + 1000)
        assert len(json.dumps(notes).encode()) <= S.INPUT_BYTES + 100 and notes['truncated'] > 0
        assert notes['verdicts'][0]['symbol'] == 'S399'   # newest kept


def test_prompt_carries_summary_outside_evidence_budget():
    package = dict(at=1, candidates=[], self_summary=dict(day='2026-11-26', lessons='é' * 3000))
    out = json.loads(R.bounded_prompt(package))
    assert out['self_summary']['day'] == '2026-11-26'
    assert len(out['self_summary']['lessons'].encode()) <= S.SUMMARY_BYTES
    assert 'self_summary' not in json.loads(R.bounded_prompt(dict(at=1, candidates=[])))


def test_inputs_use_hydrated_dossier_calls(tmp_path, monkeypatch):
    from sniper_office.services import omo_dossiers as D
    with closing(journal(tmp_path)) as conn:
        conn.executescript(D.SCHEMA)
        mint = '0x' + 'ab' * 20
        seen = []
        def read(c, coins, now, *, ledger_db=None):
            seen.append((coins, ledger_db))
            return [dict(network='base', mint=mint, calls=[
                dict(cycle_id=7, at=DAY + 50, status='buying', reason='r' * 500, outcome=dict(price_change_pct={'15m': 4.0})),
                dict(cycle_id=1, at=DAY - 2 * 86400, status='passing')])]
        monkeypatch.setattr(S.omo_dossiers, 'read', read)
        conn.execute('INSERT INTO omo_dossiers VALUES(?,?,?,?,?)', ('base', mint, 7, DAY + 50, '{}'))
        notes = S.inputs(conn, DAY + 100, ledger_db='ledger.db')
        assert seen == [([dict(network='base', mint=mint)], 'ledger.db')]
        call, = notes['dossiers'][0]['calls']        # call outside the 24 h window dropped
        assert call['outcome'] == dict(price_change_pct={'15m': 4.0}) and len(call['reason']) == 160
