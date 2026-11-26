from io import StringIO

from sniper_office.services import bybit_history as H, bybit_replay as R


def test_poll_excludes_boundary_trade_and_seeds_open_from_previous_close():
    data = StringIO("timestamp,symbol,price,size\n"
                    "0.5,BTCUSDT,101,1\n"
                    "9.999,BTCUSDT,102,2\n"
                    "10,BTCUSDT,103,3\n"
                    "60,BTCUSDT,105,1\n")
    first, second, next_minute = H.polls(H.buckets(data, 0), {-60: 100, 0: 103})
    assert (first["poll_at"], first["open"], first["close"], first["volume"]) == (10, 100, 102, 3)
    assert (second["close"], second["volume"]) == (103, 6)
    assert (next_minute["candle_start"], next_minute["open"]) == (60, 103)


def test_exit_stop_precedes_target_within_a_bucket_and_gaps_use_open():
    assert R.exit_trigger(100, 105, 96, 98, 104) == (98, 'stop_loss')
    assert R.exit_trigger(96, 105, 95, 98, 104) == (96, 'stop_loss')


def test_prefilter_only_skips_a_fresh_completed_nonrising_pair():
    assert R.rising_close_prefilter(102, 101, 3600, 7200, 7210)["skip_quote_and_funding"]
    assert not R.rising_close_prefilter(101, 102, 3600, 7200, 7210)["skip_quote_and_funding"]
    assert R.rising_close_prefilter(102, 101, 0, 7200, 7210)["state"] == "unknown"
    assert R.rising_close_prefilter(102, 101, 3600, 7200, 10800)["state"] == "unknown"
    assert R.rising_close_prefilter(102, 101, 3600, 7200, 7199)["state"] == "unknown"


def test_replay_books_taker_spread_and_settled_funding_and_refuses_gap(tmp_path):
    from contextlib import closing
    import pytest
    from sniper_office.services import replay_history

    start = 28740
    end = 28860
    with closing(replay_history.writer(tmp_path / 'history.db')) as db:
        db.executescript(H.SCHEMA)
        for at in range(start - 14 * 60, end, 60):
            db.execute('INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       ('bybit', 'BTCUSDT', '1m', at, at + 60, 100, 104, 98, 100, 1, 'fixture'))
        db.execute('INSERT INTO funding VALUES (?,?,?,?,?)',
                   ('bybit', 'BTCUSDT', 28800000, .001, 'fixture'))
        for at in range(start, end, 10):
            px = 98 if at < 28810 else 104
            db.execute('INSERT INTO bybit_trade_buckets VALUES (?,?,?,?,?,?,?,?,?)',
                       (at, px, px, px, px, 1, 1, at + .1, at + .1))
        doc = R.replay(db, start, end, spread_bps=4, fee_bps=5.5)
        trade, = doc['trades']
        assert trade['entry_at'] == pytest.approx(start + 10.1)
        assert trade['entry_price'] == pytest.approx(98 * 1.0002)
        assert trade['exit_price'] == pytest.approx(104 * .9998)
        assert trade['funding_paid'] == pytest.approx(98 * trade['qty'] * .001)
        assert trade['entry_fee'] == pytest.approx(.055)
        assert trade['exit_fee'] == pytest.approx(trade['exit_price'] * trade['qty'] * .00055)
        db.execute('DELETE FROM bybit_trade_buckets WHERE start=?', (start,))
        assert R.replay(db, start, end)['reason'] == 'incomplete_bybit_coverage'
