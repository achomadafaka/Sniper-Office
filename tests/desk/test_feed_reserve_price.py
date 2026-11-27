from sniper_office.desk import feed as F


def pair(price_usd, price_native, base, quote, dex='pumpswap', labels=None):
    return dict(dexId=dex, labels=labels or [], priceUsd=str(price_usd), priceNative=str(price_native),
                liquidity=dict(usd=1000., base=base, quote=quote))


def test_a_drained_constant_product_pool_is_priced_from_its_reserves():
    # DaF5 on 2026-11-27: provider 5.846e-08 SOL, reserves 15.8866 SOL / 559,357,692 tokens = 2.84e-08 SOL (2.1x apart)
    price, basis, claimed = F.reserve_checked_price(pair(4.336e-06, 5.846e-08, 559357692., 15.8866))
    assert basis == 'reserves' and claimed == 4.336e-06
    assert abs(price - 15.8866 / 559357692. * (4.336e-06 / 5.846e-08)) < 1e-18 and price < 2.2e-06


def test_a_healthy_pool_and_any_concentrated_pool_keep_the_provider_price():
    assert F.reserve_checked_price(pair(1.0e-05, 1.0e-07, 1e9, 105.)) == (1.0e-05, 'provider', 1.0e-05)       # 5% apart
    stale = (1.0e-05, 1.0e-07, 1e9, 30.)                                                                   # 3.3x apart
    assert F.reserve_checked_price(pair(*stale, dex='uniswap', labels=['v3']))[1] == 'provider'
    assert F.reserve_checked_price(pair(*stale, dex='raydium', labels=['CLMM']))[1] == 'provider'
    assert F.reserve_checked_price(pair(*stale, dex='meteora', labels=['DLMM']))[1] == 'provider'
    assert F.reserve_checked_price(pair(*stale, dex='pancakeswap', labels=['v2']))[1] == 'reserves'
    assert F.reserve_checked_price(pair(*stale, dex='raydium', labels=['CPMM']))[1] == 'reserves'
    assert F.reserve_checked_price(pair(1e-05, None, 1e9, 30.))[1] == 'provider'                           # no native price
    assert F.reserve_checked_price(pair(None, 1e-07, 1e9, 30.)) == (None, None, None)
    assert F.reserve_checked_price(pair(1e-05, 1e-07, 1e9, 0.)) == (0.0, 'reserves', 1e-05)              # quote side gone
