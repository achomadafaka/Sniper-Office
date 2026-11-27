import json

from sniper_office.services import omo_runtime as R


def test_gather_reads_fomo_for_every_candidate_even_with_missing_market(tmp_path, monkeypatch):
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
    monkeypatch.setattr(R.omo_screen, 'scan', lambda *a: [])
    calls = []

    class Reader:
        def theses_for_evidence(self, mint, now, *, network):
            calls.append(mint)
            if mint == mints[-1] and calls.count(mint) == 1:
                return dict(state='unknown', reason='rate_limited', retry_after_s=1)
            return dict(state='known', thesis_total=1, theses=[dict(text='Evidence thesis')])

    monkeypatch.setattr(R.P.FR, 'reader_for_config', lambda cfg: Reader())
    sleeps = []
    monkeypatch.setattr(R.time, 'sleep', sleeps.append)
    candidates = runtime.gather(1000, triggers=[dict(kind='j7', event_key='s0', network='base', mint=mints[0])])['candidates']
    assert calls == mints + [mints[-1]]
    assert sleeps == [1]
    assert all(c['market']['fomo_theses']['thesis_total'] == 1 for c in candidates)
    assert all('crowd_heat' not in c['market'] for c in candidates)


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
