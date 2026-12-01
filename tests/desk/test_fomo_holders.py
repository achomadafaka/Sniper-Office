"""Shape-only fixtures. Values are invented; keys match the captured FOMO hodlers/top response."""
from sniper_office.desk import fomo_reader as FR

MINT = 'H3xb2N5B9MJeBr6GyphFEqMVASsgTKBJx9DoaY92pump'
SOL = 1399811149
UID = '290f3fcc-5b4c-55b3-aa1d-c8fc320a9138'


def _entry(holders):
    return dict(tokenAddress=MINT, networkId=SOL, totalHolders=42, topHolders=holders)


def _row(uid=UID, handle='example_trader', **extra):
    row = dict(user=dict(id=uid, userHandle=handle, displayName='Ex'), humanAmount=1000.5, value=250.0,
               price=0.25, costBasis=200.0, pnl=50.0, realizedPnl=10.0, unrealizedPnl=40.0,
               averageEntryPrice=0.2, averageHoldTimeSeconds=3600, isDev=False, isExternallyReceived=False)
    row.update(extra)
    return row


def test_allowlist_accepts_built_holders_url_only():
    assert FR._allowed_request(FR._holders_url(MINT, SOL), None)
    assert FR._allowed_request(FR._holders_url(MINT[:-1] + 'A', SOL), None)  # another exact mint is a valid read
    assert not FR._allowed_request(FR.API + FR.HODLERS_TOP + '?tokens=[ {"address":"%s","networkId":%d} ]' % (MINT, SOL), None)
    assert not FR._allowed_request(FR._holders_url(MINT, SOL) + '&limit=5', None)
    assert not FR._allowed_request(FR.API + FR.HODLERS_TOP + '?tokens=[{"address":"x","networkId":1}]', None)


def test_parses_known_holders_and_keeps_unlinked():
    doc = FR.holders_from_doc(_entry([_row(), _row(uid=None, handle=None)]), MINT, 'solana', 100, ())
    assert doc['state'] == 'known' and doc['total_holders'] == 42
    assert doc['holders'][0]['user_id'] == UID and doc['holders'][0]['handle'] == 'example_trader'
    assert doc['holders'][1]['user_id'] is None and doc['holders'][1]['value_usd'] == 250.0


def test_mint_mismatch_is_unknown():
    doc = FR.holders_from_doc(dict(_entry([_row()]), tokenAddress='So11111111111111111111111111111111111111112'),
                              MINT, 'solana', 100, ())
    assert doc == dict(state='unknown', reason='mint_unverified')


def test_refused_before_any_provider_call():
    reader = FR.Reader('/nonexistent/fomo.env', '/nonexistent/seals.db')
    assert reader.holders_for_investor('not-a-mint', 'solana', 100)['state'] == 'refused'
    assert reader.holders_for_investor(MINT, 'nope', 100)['reason'] == 'unsupported_network'


def test_trades_allowlist_is_exact():
    assert FR._allowed_request(FR._trades_url(UID, MINT), None)
    assert not FR._allowed_request(FR._trades_url(UID, MINT) + '&limit=5', None)
    assert not FR._allowed_request(FR.API + FR.TRADES + '?userId=%s&orderBy=closedAt&tokenAddress=bad' % UID, None)


def test_trader_trades_parse_open_and_closed_with_untrusted_thesis():
    page = dict(closedCount=1, hasNextPage=False,
                activeTrades=[dict(comment=dict(comment='Holding for the launch', createdAt='2026-11-30T10:00:00Z'),
                                   swaps=[{}], transfers=[], verified=True, type='swap',
                                   trade=dict(id='t1', avgEntryPrice=0.2, totalCostBasis=200.0, unrealizedPnlUsd=40.0,
                                              createdAt='2026-11-30T09:00:00Z', closedAt=None))],
                closedTrades=[dict(comment=None, swaps=[], transfers=[], verified=False, type='swap',
                                   trade=dict(id='t2', avgEntryPrice=0.1, avgExitPrice=0.3, realizedPnlUsd=90.0,
                                              createdAt='2026-11-28T09:00:00Z', closedAt='2026-11-29T09:00:00Z'))])
    doc = FR.trader_trades_from_doc(page, UID, MINT, 1796131937, ())
    assert doc['state'] == 'known' and doc['closed_count'] == 1 and not doc['has_more']
    assert doc['active'][0]['state'] == 'open' and doc['active'][0]['thesis_untrusted'] == 'Holding for the launch'
    assert doc['closed'][0]['state'] == 'closed' and doc['closed'][0]['realized_pnl_usd'] == 90.0
    assert doc['closed'][0]['thesis_untrusted'] is None
