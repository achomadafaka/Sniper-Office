from contextlib import closing
import json
from types import SimpleNamespace

import pytest

from sniper_office.services import orderflow as O
from sniper_office.services import replay_tools as RT


START = 86400
STEP = 900
END = START + 6 * STEP


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setattr(RT.T, 'role_of', lambda _: 'researcher')
    return SimpleNamespace(clock=lambda: 10**10, cfg={
        'bybit_history_db': tmp_path / 'bybit.db',
        'history_db': tmp_path / 'history.db',
        'orderflow_db': tmp_path / 'flow.db',
    })


def preflight(tools, **changes):
    args = dict(venue='bybit', contract='BTCUSDT', timeframe='15m', warmup_start=START, holdout_end=END)
    response = RT.replay_coverage_preflight(tools, **(args | changes))
    return json.loads(response['content'][0]['text'])


def test_bybit_preflight_uses_aggregated_coverage_and_replay_fold_clock(tools):
    with closing(RT.H.writer(tools.cfg['bybit_history_db'])) as db, db:
        db.executemany("INSERT INTO bars VALUES ('bybit','BTCUSDT','1m',?,?,100,100,100,100,1,'fixture')",
                       ((at, at + 60) for at in range(START, END + 14 * 60, 60)
                        if at != START + 2 * STEP + 60))
        # The first boundary has a just-valid earlier settlement. A later
        # settlement covers the rest of the window only from its own timestamp.
        db.executemany("INSERT INTO funding VALUES ('bybit','BTCUSDT',?,0,'fixture')",
                       [((START - 9 * 3600) * 1000,), ((START + 3 * STEP) * 1000,)])
    before = tools.cfg['bybit_history_db'].read_bytes()
    doc = preflight(tools, train=2, test=2)
    assert doc['state'] == 'partial'
    assert doc['candles'] == dict(expected=6, available=5, missing=1, gap_count=1,
                                  gaps=[dict(start=START + 2 * STEP, end=START + 3 * STEP, missing=1)],
                                  gaps_truncated=False)
    with closing(RT.bybit_archive(tools)) as db:
        bars = RT._bybit_bars(db, ['BTCUSDT'], '15m', START, END)
    plan = RT.R.window_plan(bars, [{}], 2, 2)
    assert [(tuple(f['train']['span']), tuple(f['holdout']['span'])) for f in doc['folds']] == plan
    [first, second] = doc['folds']
    assert first['train']['funding'] == dict(expected=3, available=1, missing=2,
                                             replay_boundaries=3, missing_on_replay_boundaries=2)
    assert first['holdout']['candles']['missing'] == 1
    assert first['holdout']['funding']['available'] == 2
    assert second['holdout']['funding']['missing'] == 0
    assert tools.cfg['bybit_history_db'].read_bytes() == before


def test_hyperliquid_preflight_caps_list_but_keeps_gap_totals(tools):
    step = 3600
    end = START + 40 * step
    with closing(RT.H.writer(tools.cfg['history_db'])) as db, db:
        db.executemany("INSERT INTO bars VALUES ('hyperliquid','ETH','1h',?,?,100,100,100,100,1,'fixture')",
                       ((at, at + step) for at in range(START + step, end, 2 * step)))
    doc = preflight(tools, venue='hyperliquid', contract='ETH', timeframe='1h', holdout_end=end)
    assert doc['candles']['gap_count'] == doc['candles']['missing'] == 20
    assert doc['candles']['available'] == 20
    assert len(doc['candles']['gaps']) == 12 and doc['candles']['gaps_truncated']
    assert doc['candles']['gaps'][0] == dict(start=START, end=START + step, missing=1)
    assert doc['folds'][0]['holdout']['funding']['available'] == 0


def test_binance_preflight_uses_its_published_funding_interval(tools):
    with closing(O.open_writer(tools.cfg['orderflow_db'])) as db, db:
        db.executemany("INSERT INTO flow_bars VALUES ('BTCUSDT',3600,?,?,1,0,1,1,1,100,'[]',0,100,100,100,100,1)",
                       ((at, at + 3600) for at in range(START, START + 4 * 3600, 3600)))
        db.execute("INSERT INTO flow_funding VALUES ('BTCUSDT',?, 1, 0)", (START * 1000,))
    doc = preflight(tools, venue='binance_vision', timeframe='1h', holdout_end=START + 4 * 3600, train=2, test=2)
    assert doc['candles']['available'] == 4 and doc['candles']['gap_count'] == 0
    [fold] = doc['folds']
    assert fold['train']['funding']['available'] == 2
    assert fold['holdout']['funding']['available'] == 0


def test_coverage_refuses_unsupported_venue_and_contract_with_archive_inventory(tools, monkeypatch):
    with closing(RT.H.writer(tools.cfg['bybit_history_db'])) as db, db:
        db.execute("INSERT INTO bars VALUES ('bybit','BTCUSDT','1m',?,?,100,100,100,100,1,'fixture')", (START, START + 60))
    reply = preflight(tools, contract='XRPUSDT')
    assert reply['reason'] == 'replay_coverage_contract_unsupported'
    assert reply['archives']['bybit']['symbols'] == ['BTCUSDT']
    reply = preflight(tools, venue='unknown')
    assert reply['reason'] == 'replay_coverage_venue_unsupported'
    assert reply['archives']['bybit']['symbols'] == ['BTCUSDT']
    assert reply['archives']['hyperliquid']['state'] == 'unavailable'
    monkeypatch.setattr(RT.T, 'role_of', lambda _: 'head')
    assert preflight(tools)['reason'] == 'replay_coverage_researcher_required'


def test_coverage_preflight_caps_inputs_and_reuses_calendar_fold_limits(tools):
    assert preflight(tools, timeframe='1m', holdout_end=START + 91 * 86400)['reason'] == 'replay_coverage_input'
    assert preflight(tools, warmup_start=START + 1)['reason'] == 'replay_coverage_input'
    with closing(RT.H.writer(tools.cfg['bybit_history_db'])) as db, db:
        db.execute("INSERT INTO bars VALUES ('bybit','BTCUSDT','1m',?,?,100,100,100,100,1,'fixture')", (START, START + 60))
    doc = preflight(tools, holdout_end=START + 10 * 86400, train_days=1, test_days=1, parameter_sets=8)
    assert doc['reason'] == 'replay_coverage_fold_plan_unavailable'
    assert 'up to 2' in doc['fold_plan_detail']
    assert doc['candles']['available'] == 0 and doc['candles']['missing'] == 960
