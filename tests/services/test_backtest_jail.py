import time

import pytest

from sniper_office.backtest import Bar
from sniper_office.services.replay_jail import Jail, ReplayFailed


def test_worker_has_no_network_or_host_history():
    code = b"""
import socket
from pathlib import Path
class Strategy:
    def __init__(self, params): pass
    def on_bar(self, ctx):
        assert not Path('/home/bigpapi').exists()
        assert not Path('/opt/history.db').exists()
        try:
            socket.socket().connect(('1.1.1.1', 443))
        except OSError:
            return {'A': 'close'}
        raise AssertionError('network available')
"""
    with Jail(code, {}) as worker:
        assert worker.on_bar(10, ()) == {"A": "close"}


def test_worker_timeout_kills_run():
    code = b"""
class Strategy:
    def __init__(self, params): pass
    def on_bar(self, ctx):
        while True: pass
"""
    start = time.monotonic()
    with pytest.raises(ReplayFailed, match="time limit"), Jail(code, {}, timeout=0.6) as worker:
        worker.on_bar(10, ())
    assert time.monotonic() - start < 4


def test_worker_context_carries_position_state():
    code = b"""
class Strategy:
    def __init__(self, params): pass
    def on_bar(self, ctx):
        return {sym: 'close' for sym, rows in ctx.positions.items() if any(p['side'] == 'short' for p in rows)}
"""
    with Jail(code, {}) as worker:
        assert worker.on_bar(10, (), {"A": [{"side": "short"}], "B": [{"side": "long"}]}) == {"A": "close"}
        assert worker.on_bar(20, ()) == {}


def test_worker_receives_every_bar_field_in_order():
    code = b"""
class Strategy:
    def __init__(self, params): pass
    def on_bar(self, ctx):
        assert ctx.at == 300
        assert tuple((b.symbol, b.start, b.end, b.open, b.high, b.low, b.close, b.volume) for b in ctx.bars) == (
            ('A', 0, 300, 100, 103, 97, 99, 5), ('B', 0, 300, 30, 31, 29, 30, 2))
        return {'B': 'close'}
"""
    bars = (Bar('A', 0, 300, 100, 103, 97, 99, 5), Bar('B', 0, 300, 30, 31, 29, 30, 2))
    with Jail(code, {}) as worker:
        assert worker.on_bar(300, bars) == {'B': 'close'}
