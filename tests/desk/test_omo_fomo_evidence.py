import json
import sqlite3

from sniper_office.services import omo_pipeline as P, omo_runtime as R


def test_gather_prioritizes_fresh_required_fomo_over_optional_cache(tmp_path, monkeypatch):
    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='omo', role='omo', ledger_epoch='omo-1',
                                    desk_db=str(tmp_path / 'desk.db'), ledger_db=str(tmp_path / 'ledger.db'))))
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='p'), networks=['base'], search_max=0))
    monkeypatch.setattr(runtime, '_seat', object)
    monkeypatch.setattr(R.P, 'book_view', lambda seat: R.P.out(dict(state='known')))
    def sheet(*args, fomo, **kwargs):
        assert fomo is None
        return dict(state='observed')

    monkeypatch.setattr(R.watch, 'sheet', sheet)
    mints = ['0x' + format(i + 1, '040x') for i in range(6)]
    signals = [dict(signal_id=f's{i}', chain='base', token=mint, symbol=f'J{i}', side='buy', tier='watch',
                    watch_until=1100, ticket_passed=True,
                    handle=None, usd=None, pnl_pct=None, holding_usd=None, recv_at=1000, text=None, trader_stats=None)
               for i, mint in enumerate(mints)]
    monkeypatch.setattr(R, '_copy_signals', lambda *a: dict(state='known', items=signals))
    monkeypatch.setattr(R, '_screen', lambda *a: [])
    monkeypatch.setattr(R.market, 'read_pair', lambda mint, chain, pool=None: (dict(pair=mint), 1000, None))
    tape = dict(state='fresh', trades_n=3, fetched_at=1004)
    tape_calls = []
    calls = []

    class TapeRead:
        def __init__(self, rows, get, clock):
            assert not calls
            tape_calls.extend(row['mint'] for row in rows)

        def finish(self):
            assert calls == [(mints[idx], True) for idx in (1, 0, 0, 2)]
            tape_calls.append('finish')
            return [tape.copy(), None, tape.copy()]

    def scan(*args):
        assert tape_calls == [mints[1], mints[2], mints[0], 'finish']
        return []

    monkeypatch.setattr(R.omo_pool_trades, 'TapeRead', TapeRead, raising=False)
    monkeypatch.setattr(R.omo_screen, 'scan', scan)

    class Reader:
        def theses_for_evidence(self, mint, now, *, network, fresh=None):
            calls.append((mint, fresh))
            if mint in (mints[0], mints[5]) and calls.count((mint, fresh)) == 1:
                wait = 10 if fresh else 2
                return dict(state='unknown', reason='rate_limited', read_state='rate_limited', retry_after_s=wait)
            if mint == mints[2]:
                return dict(state='unknown', reason='rate_limited', read_state='rate_limited', retry_after_s=60)
            if mint == mints[4]:
                return dict(state='unknown', reason='unsupported_network', read_state='unavailable')
            return dict(state='known', read_state='fresh' if fresh else 'cached', fetched_at=1010 if fresh else 990,
                        thesis_total=1, theses=[dict(text='Evidence thesis')])

    monkeypatch.setattr(R.P.FR, 'reader_for_config', lambda cfg: Reader())
    sleeps = []
    monkeypatch.setattr(R.time, 'sleep', sleeps.append)
    triggers = [dict(kind='story', network='base', mint=mints[2]),
                dict(kind='j7', event_key='s0', network='base', mint=mints[0]),
                dict(kind='scanner', ticket_id='office:feed:x', ticket_at=999, network='base', mint=mints[1])]
    package = runtime.gather(1000, triggers=triggers, pool_trade_get=lambda _: None)
    assert calls == [(mints[idx], fresh) for idx, fresh in
                     [(1, True), (0, True), (0, True), (2, True), (3, False), (4, False), (5, False)]]
    assert sleeps == [10]
    candidates = package['candidates']
    sent = []

    def reason(system, package):
        sent.append(json.loads(R.bounded_prompt(package)))
        return dict(text=json.dumps(dict(verdicts=[dict(symbol=row['model_symbol'], call='pass',
                                                       reason='Fixture') for row in candidates])))

    with sqlite3.connect(':memory:') as conn:
        cycle = P.cycle(conn, gather=lambda _: package, reason=reason, place=lambda *a: None,
                        clock=lambda: 1020, charts=False)
    assert cycle['state'] == 'completed'
    (prompt,) = sent
    reads = {r['mint']: r['fomo_read'] for r in cycle['evidence_receipts']}
    assert [reads[mint]['state'] for mint in mints] == ['fresh', 'fresh', 'rate_limited', 'cached', 'unavailable', 'rate_limited']
    assert reads[mints[3]]['age_s'] == 30 and reads[mints[0]]['age_s'] == 10
    assert reads[mints[4]]['reason'] == 'unsupported_network'
    assert all('crowd_heat' not in c['market'] for c in candidates)
    for row in prompt['candidates']:
        assert row['market']['fomo_read'] == reads[row['mint']]
    known = next(row for row in prompt['candidates'] if row['mint'] == mints[0])
    assert known['market']['fomo_theses']['theses'] == [dict(text='Evidence thesis')]
    assert known['market']['pool_trades_60m'] == dict(tape, age_at_thinking_s=16)
    assert next(row for row in cycle['evidence_receipts'] if row['mint'] == mints[0])['pool_trades_60m'] == known['market']['pool_trades_60m']
    pending = next(row for row in cycle['evidence_receipts'] if row['mint'] == mints[2])['pool_trades_60m']
    assert (pending['state'], pending['reason']) == ('unavailable', 'tape_fomo_window_closed')


def test_stalk_tape_starts_before_the_sheet_and_finishes_without_another_read(monkeypatch):
    runtime = object.__new__(R.Runtime)
    runtime.clock = lambda: 1000
    monkeypatch.setattr(runtime, '_seat', object)
    stalk = dict(network='base', mint='0x' + '1' * 40, pool='0x' + '2' * 40, symbol='A', expires_at=1010)
    events = []

    class TapeRead:
        def __init__(self, rows, get, clock):
            assert rows[0]['required_verdict'] and rows[0]['pool'] == stalk['pool']
            events.append('started')

        def finish(self):
            events.append('finished')
            return [None]

    def sheet(*args, fomo, **kwargs):
        assert fomo == 'theses'
        events.append('sheet')
        return dict(state='observed')

    monkeypatch.setattr(R.omo_pool_trades, 'TapeRead', TapeRead)
    monkeypatch.setattr(R.watch, 'sheet', sheet)
    (row,) = runtime.gather_stalk(stalk, 1000, pool_trade_get=lambda _: None)['candidates']
    assert events == ['started', 'sheet', 'finished']
    assert row['market']['pool_trades_60m']['reason'] == 'tape_fomo_window_closed'


def test_scanner_trigger_wins_same_mint_dedup_over_story(tmp_path, monkeypatch):
    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='omo', role='omo', ledger_epoch='omo-1',
                                    desk_db=str(tmp_path / 'desk.db'), ledger_db=str(tmp_path / 'ledger.db'))))
    runtime = R.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='p'), networks=['base'], search_max=0))
    monkeypatch.setattr(runtime, '_seat', object)
    monkeypatch.setattr(R.P, 'book_view', lambda seat: R.P.out(dict(state='known')))
    monkeypatch.setattr(R.watch, 'sheet', lambda *a, **k: dict(state='observed'))
    monkeypatch.setattr(R, '_copy_signals', lambda *a: dict(state='known', items=[]))
    monkeypatch.setattr(R, '_screen', lambda *a: [])
    monkeypatch.setattr(R.market, 'read_pair', lambda mint, chain, pool=None: (dict(pair=mint), 1000, None))
    monkeypatch.setattr(R.omo_screen, 'scan', lambda *a: [])
    monkeypatch.setattr(R.P.FR, 'reader_for_config', lambda cfg: None)
    mint = '0x' + '1' * 40
    triggers = [dict(kind='story', network='base', mint=mint),
                dict(kind='scanner', network='base', mint=mint, ticket_id='office:feed:x', ticket_at=999)]
    (cand,) = [c for c in runtime.gather(1000, triggers=triggers)['candidates'] if c['mint'] == mint]
    assert cand['source'] == 'scanner' and cand['ticket_id'] == 'office:feed:x'
