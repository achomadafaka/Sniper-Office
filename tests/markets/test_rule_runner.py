import json
from contextlib import closing
from dataclasses import replace

import pytest

from conftest import put_perp, put_stock
from sniper_office.markets import books as B
from sniper_office.markets import rule_runner as R
from sniper_office.markets import rule_signals as S
from sniper_office.services import replay_history as H

SID = 'catalog-v1-perps-funding-3600-long'


def rules_cfg(tmp, base=(), coins=('BTC',), symbols=()):
    return dict(base, enabled=True, coins=list(coins), symbols=list(symbols), markets_db=str(tmp / 'feed.db'), ledger_db=str(tmp / 'ledger.db'))


def seed_hours(feed, end, funding=-.00005):
    for hour in range(15):
        for minute in (0, 20, 59):
            put_perp(feed, mid=100 + hour * .2 + minute / 60, funding=funding, at=end - (15-hour)*3600 + minute*60)


@pytest.mark.parametrize('family,positive,negative', [
    ('opening_range', {'close': 103, 'previous': 100, 'upper': 102}, {'close': 101}),
    ('vwap', {'close': 103, 'previous': 100, 'reference': 101, 'prior_reference': 101}, {'close': 100}),
    ('ema', {'close': 103, 'previous': 100, 'reference': 101, 'prior_reference': 101, 'trend': 2}, {'trend': -1}),
    ('rsi', {'close': 99, 'previous': 98, 'reference': 101, 'rsi2': 5}, {'rsi2': 40}),
    ('donchian', {'close': 103, 'previous': 100, 'upper': 102}, {'close': 101}),
    ('funding', {'close': 103, 'previous': 100, 'funding_apr': -.35}, {'funding_apr': -.10}),
    ('gap_go', {'close': 103, 'previous': 102, 'opening': 102, 'prior_close': 100}, {'opening': 100}),
    ('gap_fill', {'close': 98, 'previous': 97, 'opening': 97, 'prior_close': 100}, {'close': 101}),
])
def test_rules_fire_and_reject_both_directions(family, positive, negative):
    f = S.Features(**positive)
    assert S.fires(family, 'long', f)
    assert not S.fires(family, 'long', replace(f, **negative))
    prices = ('close', 'previous', 'upper', 'lower', 'reference', 'prior_reference', 'opening', 'prior_close')
    mirror = {k: 200-getattr(f,k) for k in prices if getattr(f,k) is not None}
    if 'upper' in mirror:
        mirror['lower'] = mirror.pop('upper')
    mirror.update(trend=-f.trend, rsi2=100-f.rsi2, funding_apr=-f.funding_apr)
    assert S.fires(family, 'short', S.Features(**mirror))
    assert not S.fires(family, 'short', f)


def test_sampled_bars_exclude_future_and_forming_samples():
    samples = [(1, 10), (50, 11), (250, 12), (301, 99), (350, 100), (650, 200)]
    assert not R.sample_bars(samples[:3], 300, 300)
    bars = R.sample_bars(samples, 300, 350)
    assert [(b.end,b.high,b.close,b.n) for b in bars] == [(300,12,12,3)]


def test_restart_warms_through_a_feed_gap_using_native_history(dbs):
    feed, led, tmp = dbs
    end = 1800000000
    cfg = rules_cfg(tmp)
    for start, mid in ((end - 5 * 3600, 80), (end - 3600, 102)):
        for minute in (0, 20, 59):
            put_perp(feed, mid=mid + minute/60, funding=-.00005, at=start + minute*60)
    put_perp(feed, mid=104, funding=-.00005, at=end+1)
    cold = json.loads(R.tick(cfg, end+1))['strategies'][SID]
    assert cold['warming: 1/15 bars'] == 1
    with closing(H.writer(tmp / 'history.db')) as archive:
        archive.executemany('INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)', [
            ('hyperliquid', 'BTC', '1h', ts, ts + 3600, 100, 101, 99, 100, 10,
             'hyperliquid:candleSnapshot') for ts in range(end - 15*3600, end, 3600)
        ])
    assert json.loads(R.tick(cfg, end+2))['strategies'][SID] == {'filled': 1}
    pos = led.execute("SELECT proof_json FROM bk_positions WHERE strategy_id=?", (SID,)).fetchone()
    signal = json.loads(pos[0])['rule_signal']
    assert signal['native_warmup_bars'] == 14
    assert signal['bar_end'] == end
    assert signal['features']['close'] == pytest.approx(102 + 59/60)
    assert cold['native_history_incomplete: BTC'] == 1


def test_native_15m_uses_complete_same_coin_five_minute_bars_and_stops_at_a_hole(tmp_path):
    boundary = 1800000000
    rows = [
        ('hyperliquid', 'BTC', '5m', boundary + offset, boundary + offset + 300,
         100+i, 101+i, 99+i, 100.5+i, 10+i, 'hyperliquid:candleSnapshot')
        for i, offset in enumerate((-1800, -1200, -900, -600, -300, 0))
    ]
    rows.append(('hyperliquid', 'ETH', '5m', boundary-1500, boundary-1200, 200, 201, 199, 200, 1,
                 'hyperliquid:candleSnapshot'))
    rows.append(('hyperliquid', 'BTC', '5m', boundary-1500, boundary-1200, 200, 201, 199, 200, 1,
                 'office:mk_perp_ticks'))
    with closing(H.writer(tmp_path / 'history.db')) as archive:
        archive.executemany('INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)', rows)
        [bar] = R.native_perp_prefix(archive, 'BTC', 900, boundary, 2)
    assert (bar.start, bar.end) == (boundary-900, boundary)
    assert (bar.open, bar.high, bar.low, bar.close, bar.volume) == (102, 105, 101, 104.5, 39)


def test_service_fills_current_quote_and_respects_rails(dbs):
    feed, led, tmp = dbs
    end = 1800000000 // 3600 * 3600
    sid, cfg, funding = SID, rules_cfg(tmp, dict(R.DEFAULTS, perp_max_leverage=17)), -.00005
    seed_hours(feed, end)
    put_perp(feed, mid=104, funding=funding, at=end+1)
    assert json.loads(R.tick(cfg, end+1))['strategies'][sid] == {'filled': 1}
    pos = led.execute("SELECT * FROM bk_positions WHERE strategy_id=? AND book_id='perps-rules'", (sid,)).fetchone()
    proof = json.loads(pos['proof_json'])
    assert pos['margin'] == 20 and pos['leverage'] == 17
    assert proof['leverage_asked'] == proof['leverage_applied'] == 17
    assert pos['entry_price'] == pytest.approx(104 * 1.0002)
    assert pos['entry_fee'] == pytest.approx(340 * .00045)
    assert pos['liq_price'] < pos['sl_price'] < pos['entry_price'] < pos['tp_price']
    assert proof['rule_signal']['bar_end'] == end
    assert proof['rule_signal']['features']['funding_apr'] == pytest.approx(funding * 8760)
    assert json.loads(R.tick(cfg, end+2))['strategies'][sid] == {'position_open': 1}
    args = dict(strategy=sid, coin='BTC', side='long', margin_usd=20, leverage=2, sl_pct=1, tp_pct=2,
                thesis='Copy the catalog setup', disproof='One percent adverse move', exit_plan='Stop or target')
    assert B.place(led, feed, 'perps-perps_trader', 'perps', args, end+2, B.policy(),
                   role='perps_trader')['state'] == 'filled'
    assert B.place(led, feed, 'perps-perps_trader', 'perps', args, end+2, B.policy(),
                   role='perps_trader')['reason'] == 'strategy_position_open'
    B.manual_exit(led, feed, pos['pos_id'], 'perps-rules', 'test_exit', end+2, B.policy())
    assert led.execute('SELECT realized FROM bk_positions WHERE pos_id=?', (pos['pos_id'],)).fetchone()[0] < 0
    assert json.loads(R.tick(cfg, end+3))['strategies'][sid] == {'bar_already_filled': 1}
    for minute in (10, 30, 59):
        put_perp(feed, mid=104+minute/50, funding=funding, at=end+minute*60)
    put_perp(feed, mid=106, funding=funding, at=end+3601)
    led.execute("UPDATE bk_books SET halted=1 WHERE book_id='perps-rules'")
    assert json.loads(R.tick(cfg, end+3601))['strategies'][sid] == {'book_halted': 1}
    led.execute("UPDATE bk_books SET halted=0 WHERE book_id='perps-rules'")
    cash = led.execute("SELECT cash FROM bk_books WHERE book_id='perps-rules'").fetchone()[0]
    # Enough margin, but no room for the modeled entry fee.
    led.execute("UPDATE bk_books SET cash=20 WHERE book_id='perps-rules'")
    refused_before = led.execute("SELECT COUNT(*) FROM bk_events WHERE kind='refused'").fetchone()[0]
    for offset in (1, 31):
        assert json.loads(R.tick(cfg, end+3600+offset))['strategies'][sid] == {'book_full': 1}
    assert led.execute("SELECT COUNT(*) FROM bk_events WHERE kind='refused'").fetchone()[0] == refused_before
    led.execute("UPDATE bk_books SET cash=? WHERE book_id='perps-rules'", (cash,))
    assert json.loads(R.tick(cfg, end+3601))['strategies'][sid] == {'filled': 1}


def test_stock_minute_captures_only_closed_regular_bars():
    from sniper_office.markets.stocks import minute_rows

    quote = dict(symbol='SPY', regular_start=60, regular_end=300)
    prices = dict(open=[100]*5, high=[102]*5, low=[99]*5, close=[101]*5, volume=[12]*5)
    doc = {'chart': {'result': [{'timestamp': [0,60,120,180,240], 'indicators': {'quote': [prices]}}]}}
    rows = list(minute_rows(doc, quote, 181))
    assert [row[1] for row in rows] == [60, 120]
    assert rows[0][7:] == (12, 181)


def test_target_must_exceed_three_round_trips():
    bar = S.Bar(0, 900, 100, 100.15, 99.99, 100.05, 20)
    q = dict(price=100, funding=0, funding_h=1)
    assert R.plan('ema', 'perps', 'long', [bar]*15, None, q, R.B.policy()) is None


def test_stock_opening_range_fills_only_after_closed_trigger(dbs):
    feed, led, tmp = dbs
    sid = 'catalog-v1-stocks-opening_range-300-long'
    start = 1800000000
    cfg = rules_cfg(tmp, coins=(), symbols=('SPY',))
    def sample(at, price):
        put_stock(feed, sym='SPY', price=price, at=at, start=start, end=start+23400)
    for bar in range(16):
        for sec, price in [(1, 100), (80, 100.7), (271, 100.2 if bar < 15 else 101.5)]:
            sample(start+bar*300+sec, price)
    sample(start+4801, 101.75)
    assert json.loads(R.tick(cfg, start+1800))['strategies'][sid] != {'filled': 1}
    assert json.loads(R.tick(cfg, start+4801))['strategies'][sid] == {'filled': 1}
    pos = led.execute("SELECT * FROM bk_positions WHERE strategy_id=? AND book_id='stocks-rules'", (sid,)).fetchone()
    assert pos['leverage'] == json.loads(pos['proof_json'])['leverage_asked'] == 2
    assert pos['entry_price'] == pytest.approx(101.75 * 1.0002)
    assert pos['liq_price'] < pos['sl_price'] < pos['entry_price'] < pos['tp_price']
    assert pos['entry_fee'] == 0


def test_formation_excludes_future_and_funding_after_the_signal(dbs):
    feed, _, _ = dbs
    for at, funding in ((3540, -.00005), (3601, .00007)):
        put_perp(feed, at=at, funding=funding)
    bars = [S.Bar(0, 1800, 100, 101, 99, 100, 10), S.Bar(1800, 3600, 100, 103, 99, 102, 10)]
    data = R.signal_features(feed, 'funding', 'perps', 'BTC', bars, 1800)
    assert data.funding_apr == pytest.approx(-.00005 * 8760)

def test_rules_capacity_override_is_book_and_owner_scoped(dbs):
    _, led, _ = dbs
    R.seed(led, 1000)
    sid = next(iter(S.CATALOG))
    led.execute("UPDATE bk_strategies SET status='retired', kill_criterion='old' WHERE strategy_id=?", (sid,))
    R.seed(led, 1001)
    assert tuple(led.execute('SELECT status,kill_criterion FROM bk_strategies WHERE strategy_id=?', (sid,)).fetchone()) == ('retired', S.KILL)
    base = B.policy()
    for lane, book_id in S.BOOKS.items():
        rules_book = B.book(led, book_id, lane)
        seat_book = B.book(led, lane + '-seat', lane, role='perps_trader')
        assert B.entry_policy(rules_book, base)['max_open'] == 28
        assert not B.entry_policy(rules_book, base)['review_gate']
        assert B.entry_policy(seat_book, base) == base


def test_perps_current_closed_bar_outlives_fill_quote_window(dbs):
    feed, _, tmp = dbs
    end = 1800000000
    sid, cfg = SID, rules_cfg(tmp)
    seed_hours(feed, end)
    put_perp(feed, mid=104, funding=-.00005, at=end+140)
    row = json.loads(R.tick(cfg, end+150))['strategies'][sid]
    assert row == {'filled': 1}
    assert R.signal_bar_current('perps', end, end+3599, 3600, R.B.policy())
    assert not R.signal_bar_current('perps', end, end+3600, 3600, R.B.policy())
    assert not R.signal_bar_current('stocks', end, end+181, 3600, R.B.policy())


def test_each_tick_persists_every_rules_outcome_for_the_floor(dbs):
    feed, led, tmp = dbs
    cfg = rules_cfg(tmp, R.DEFAULTS)
    out = json.loads(R.tick(cfg, 1800000000))
    rows = dict((sid, (at, json.loads(o))) for sid, at, o in led.execute('SELECT strategy_id,at,outcome_json FROM bk_rule_state'))
    assert set(rows) == set(out['strategies']) == set(S.CATALOG) and all(at == 1800000000 and o == out['strategies'][sid] for sid, (at, o) in rows.items())


def test_no_entry_against_an_open_opposite_position(dbs):
    feed, led, tmp = dbs
    end = 1800000000 // 3600 * 3600
    sid, cfg = SID, rules_cfg(tmp, R.DEFAULTS)
    seed_hours(feed, end)
    put_perp(feed, mid=104, funding=-.00005, at=end+1)
    assert json.loads(R.tick(cfg, end+1))['strategies'][sid] == {'filled': 1}
    # Same coin now held short by another strategy: the long must not open beside it.
    led.execute("UPDATE bk_positions SET side='short', strategy_id='other-short' WHERE strategy_id=?", (sid,))
    assert json.loads(R.tick(cfg, end+2))['strategies'][sid] == {'opposite_side_open': 1}
