from sniper_office.backtest import Bar, replay


def bar(symbol, start, end, price):
    return Bar(symbol, start, end, price, price + 1, price - 1, price, 100)


def run(bars, orders):
    fills = []
    seen = []

    def on_bar(at, completed):
        seen.append((at, tuple(item.symbol for item in completed)))
        return orders.get(at, {})

    replay(bars, on_bar, lambda at, symbol, price, order: fills.append(
        (at, symbol, price, order)
    ))
    return fills, seen


def test_next_open_is_symbol_local_and_same_boundary_is_causal():
    bars = [bar("A", 0, 5, 10), bar("B", 1, 7, 20),
            bar("A", 5, 10, 11), bar("B", 9, 15, 23)]
    assert run(bars, {5: {"A": 2, "B": -3}}) == (
        [(5, "A", 11, 2), (9, "B", 23, -3)],
        [(5, ("A",)), (7, ("B",)), (10, ("A",)), (15, ("B",))],
    )


def test_appending_future_bars_does_not_change_earlier_events():
    bars = [bar("A", 0, 5, 10), bar("A", 5, 10, 11)]
    orders = {5: {"A": 1}, 10: {"A": -1}}
    prior_fills, prior_bars = run(bars, orders)
    fills, completed = run(bars + [bar("A", 10, 15, 100)], orders)
    assert fills[:len(prior_fills)] == prior_fills
    assert completed[:len(prior_bars)] == prior_bars
    assert fills[-1] == (10, "A", 100, -1)


def test_order_waits_until_a_bar_opens_after_the_decision():
    bars = [bar("A", 0, 5, 10), bar("B", 2, 7, 20), bar("B", 8, 14, 21)]
    assert run(bars, {5: {"B": 1}})[0] == [(8, "B", 21, 1)]
