"""Report metrics and chronological window boundaries."""

from math import sqrt
from statistics import fmean, median, stdev


def windows(boundaries, train, test):
    """Yield adjacent train and test half-open intervals, rolling by test length."""
    if train < 1 or test < 1 or any(a >= b for a, b in zip(boundaries, boundaries[1:])):
        raise ValueError("invalid chronological window boundaries")
    for left in range(0, len(boundaries) - train - test, test):
        middle, right = left + train, left + train + test
        yield (boundaries[left], boundaries[middle]), (boundaries[middle], boundaries[right])


def metrics(trades, curve, starting_cash):
    realized = [t["realized"] for t in trades]
    returns = [t["realized"] / t["margin"] for t in trades]
    costs = [t["entry_fee"] + t["exit_fee"] + t["funding_paid"] + t.get("slippage_cost", 0)
             for t in trades]
    gross = sum(max(0, net + cost) for net, cost in zip(realized, costs))
    wins = sum(x for x in realized if x > 0)
    losses = -sum(x for x in realized if x < 0)

    daily = {}
    peak, drawdown = starting_cash, 0
    active, elapsed = 0, 0
    for point in curve:
        equity = point["equity"]
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        daily[point["at"] // 86400] = equity
    for previous, point in zip(curve, curve[1:]):
        span = point["at"] - previous["at"]
        active += span if previous["open"] else 0
        elapsed += span

    days = sorted(daily)
    changes = [daily[b] / daily[a] - 1 for a, b in zip(days, days[1:])
               if b == a + 1 and daily[a] > 0]
    vol = stdev(changes) if len(changes) > 1 else 0
    downside = sqrt(fmean(min(0, ret) ** 2 for ret in changes)) if changes else 0
    mean = fmean(changes) if changes else 0
    return {
        "n": len(trades),
        "win_rate": sum(x > 0 for x in realized) / len(trades) if trades else None,
        "mean_return": fmean(returns) if returns else None,
        "median_return": median(returns) if returns else None,
        "mean_cost_return": fmean(cost / t["margin"] for cost, t in zip(costs, trades)) if trades else None,
        "profit_factor": wins / losses if losses else None,
        "sharpe": sqrt(365) * mean / vol if vol else None,
        "sortino": sqrt(365) * mean / downside if len(changes) > 1 and downside else None,
        "max_drawdown": drawdown,
        "exposure": active / elapsed if elapsed else None,
        "cost_share_of_gross": sum(costs) / gross if gross else None,
    }


def eligible(stats, min_n):
    """Require positive net results that cover mean modeled costs in the holdout."""
    return (min_n >= 1 and stats["n"] >= min_n and stats["mean_return"] is not None
            and stats["mean_return"] > max(0, stats["mean_cost_return"]))
