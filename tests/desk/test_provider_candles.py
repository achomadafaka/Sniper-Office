from sniper_office.desk import provider_candles as PC

MINT = 'So11111111111111111111111111111111111111112'
COIN = '7Y2CVbnqZRvR5RUvEJ9RQ73fZEfv7ybNcysytAepump'
POOL = 'CWMVqwRdVsTRubXjSUkzzKtgJ3nxcfyLy8471A7YdhNk'


def doc(rows, base=MINT, quote=COIN):
    return dict(data=dict(attributes=dict(ohlcv_list=rows)), meta=dict(base=dict(address=base), quote=dict(address=quote)))


def test_closed_candles_for_the_coin_on_either_side_and_stale_reuse_on_429():
    PC._CACHE.clear()
    now = 10_000
    rows = [[9_600, 1, 2, 0.5, 1.5, 10], [9_900, 1.5, 1.6, 1.4, 1.5, 5], [9_700, 1, 1, 1, 1, 1]]   # 9_900 still open at tf 300
    got, why = PC.pool_candles('solana', POOL, COIN, 300, now, get=lambda url: (doc(rows), None))
    assert why is None and [c['t'] for c in got] == [9_600, 9_700]
    got, why = PC.pool_candles('solana', POOL, COIN, 300, now + 120, get=lambda url: (None, 'rate_limited'))
    assert why is None and len(got) == 2                       # last good read within STALE_OK_S
    PC._CACHE.clear()
    assert PC.pool_candles('solana', POOL, COIN, 300, now, get=lambda url: (None, 'rate_limited')) == ([], 'rate_limited')


def test_wrong_token_is_refused_and_marks_fill_only_missing_periods():
    PC._CACHE.clear()
    other = 'DYaVkxH4PbCDVXJcTAhBS7kj7CiqFHMKHyifCHFsmoon'
    assert PC.pool_candles('solana', POOL, COIN, 300, 10_000, get=lambda url: (doc([[9_600, 1, 1, 1, 1, 1]], quote=other), None)) == ([], 'ohlcv_token_mismatch')
    merged = PC.merge([dict(t=0, c=1)], [dict(t=0, c=9), dict(t=300, c=2)], 300)
    assert [(c['t'], c['c']) for c in merged] == [(0, 1), (300, 2)]
