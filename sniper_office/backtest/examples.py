"""Workspace starting points for completed-bar strategies."""

from collections import defaultdict, deque


class Momentum:
    """Enter when the long and short close-to-close windows agree.

    Copy with `from sniper_office.backtest.examples import Momentum as Strategy`.
    """

    direction = 1

    def __init__(self, params):
        self.lookback = int(params.get("lookback", 24))
        self.trigger = float(params.get("trigger", 0.01))
        self.margin = float(params.get("margin_usd", 25))
        if not 4 <= self.lookback <= 500 or self.trigger <= 0 or self.margin <= 0:
            raise ValueError("invalid momentum parameters")
        self.closes = defaultdict(lambda: deque(maxlen=self.lookback))
        self.previous = {}

    def on_bar(self, ctx):
        orders = {}
        for bar in ctx.bars:
            prices = self.closes[bar.symbol]
            prices.append(bar.close)
            if len(prices) < self.lookback:
                continue
            change = bar.close / prices[0] - 1
            short = bar.close / prices[-4] - 1
            signal = ((1 if change > 0 else -1) * self.direction
                      if abs(change) >= self.trigger and change * short > 0 else 0)
            before = self.previous.get(bar.symbol, 0)
            self.previous[bar.symbol] = signal
            if before and signal != before:
                orders[bar.symbol] = "close"
                self.previous[bar.symbol] = 0
            elif signal and not before:
                orders[bar.symbol] = dict(side="long" if signal > 0 else "short",
                                          margin_usd=self.margin, leverage=1, sl_pct=2, tp_pct=5)
        return orders


class Reversal(Momentum):
    """Bar-only countertrend example with the same causal inputs."""

    direction = -1
