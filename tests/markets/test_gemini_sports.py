from datetime import datetime, timezone

import pytest

from sniper_office.markets import api, gemini_sports as G, sports as S
from test_sports_edges import add_market, game


NOW = datetime(2026, 11, 26, 17, tzinfo=timezone.utc).timestamp()


def fixture(ticker='EPL-2611262000-CRY-PLZ-M'):
    contracts = []
    for symbol, label, bid, ask in [('CRY', 'Crystal Palace', .26, .28), ('PLZ', 'Plzen', .43, .45), ('D', 'Tie', .28, .30)]:
        contracts.append(dict(ticker=symbol, label=label, status='active', marketState='open', instrumentSymbol='GEMI-'+ticker+'-'+symbol,
                              prices=dict(bestBid=str(bid), bestAsk=str(ask), buy=dict(no=str(round(1-bid, 2)))),
                              createdAt='2026-11-20T00:00:00Z', termsAndConditionsUrl='https://assets.gemini.com/terms.pdf'))
    return dict(ticker=ticker, status='active', sportsMarket=dict(sport='soccer', type='moneyline',
                                                                subject='contest', scope={'type': 'regulation'}), contracts=contracts)


def test_private_reference_and_cross_gap_uses_opposite_sides_and_both_fees(fake, dbs):
    feed, _, path = dbs
    fake.routes = {S.ESPN % 'soccer/eng.1': dict(events=[game()]),
                   G.EVENTS: dict(data=[fixture()], pagination=dict(total=1))}
    S.tick(dict(markets_db=path/'feed.db', leagues=['soccer/eng.1']), NOW, clock=lambda: 0)
    G.tick(dict(markets_db=path/'feed.db', sports=['soccer']), NOW, clock=lambda: 0)
    add_market(feed, 'p', 'Will FC Plzen win on 2026-11-26?', yes=.32, no=.69)
    public = api.sports(feed, NOW+5)
    private = api.sports(feed, NOW+5, internal=True)
    assert 'gemini' not in public and 'cross_venue' not in public
    assert public['edges'][0]['bookmaker_n'] == 1
    model = next(r for r in private['edges'] if r['side']=='YES')
    assert model['bookmaker_n'] == 2 and model['bookmaker_only_n'] == 1
    assert model['fair'] == pytest.approx((3/7 + .44)/2)
    pairs = {r['pm_side']:r for r in private['cross_venue']}
    yes = pairs['YES']
    assert yes['gemini_side'] == 'NO' and yes['gemini_ask'] == pytest.approx(.57)
    assert yes['gemini_fee'] == pytest.approx(.02)
    assert yes['gap_pp'] == pytest.approx(100*(1-.32-.57-yes['pm_fee']-yes['gemini_fee']))
    assert pairs['NO']['gemini_side'] == 'YES' and not yes['qualifies']
    assert api.sports(feed, NOW+121, internal=True)['cross_venue'] == []


def test_request_spacing_and_pagination(fake, dbs):
    feed, _, path = dbs
    fake.routes = {G.EVENTS: dict(data=[fixture()], pagination=dict(total=2))}
    sleeps = []
    G.tick(dict(markets_db=path/'feed.db', sports=['soccer','basketball'], page_size=1, max_pages=2), NOW,
           sleep=sleeps.append, clock=lambda: 0)
    assert sleeps == [10,10,10]
    assert [url.split('offset=')[-1] for url, _ in fake.calls] == ['0','1','0','1']
    assert len(G.games(feed, NOW+5)) == 1


def test_floor_private_gate_and_trader_tool_projection(fake, dbs):
    import json
    from test_floor import R
    from test_router_tools import FakeTools, call

    feed, _, path = dbs
    fake.routes = {S.ESPN % 'soccer/eng.1': dict(events=[game()]),
                   G.EVENTS: dict(data=[fixture()], pagination=dict(total=1))}
    G.tick(dict(markets_db=path/'feed.db', sports=['soccer']), NOW, clock=lambda: 0)
    S.tick(dict(markets_db=path/'feed.db', leagues=['soccer/eng.1']), NOW, clock=lambda: 0)
    add_market(feed, 'p', 'Will FC Plzen win on 2026-11-26?', yes=.32, no=.69)
    args = (path/'feed.db', path/'ledger.db')
    for host in ('127.0.0.1', '0.0.0.0', None):
        gets, _ = R.routes(dict(host=host, office_db=str(path/'office.db')), dict(markets=args[0], markets_ledger=args[1]))
        rooms = gets['/api/office/markets']({'internal': ['true']}, NOW+5)['rooms']
        assert 'sports' not in rooms and 'cross_venue' not in json.dumps(rooms) and 'gemini' not in rooms.get('control', {})      # the Floor no longer carries the sports room

    for role, count in [('pm_trader', 2), ('newsdesk', 1)]:
        tools = FakeTools(path, role=role)
        tools.now = NOW+5
        payload, error = call('sports_games', tools)
        assert not error
        assert payload['edges'][0]['bookmaker_n'] == count
        assert {'fair', 'gap_pp', 'cost_hurdle_pp', 'qualifies', 'low_trust_reasons'} <= payload['edges'][0].keys()
        assert not any(key in json.dumps(payload) for key in ['gemini_ask','gemini_symbol','cross_venue'])


def test_missing_draw_and_non_moneyline_never_contribute(fake, dbs):
    feed, _, path = dbs
    partial = fixture()
    partial['contracts'].pop()
    props = fixture('EPL-2611262000-CRY-PLZ-M-1HM')
    fake.routes = {G.EVENTS: dict(data=[partial, props], pagination=dict(total=2))}
    G.tick(dict(markets_db=path/'feed.db', sports=['soccer']), NOW, clock=lambda: 0)
    games = G.games(feed, NOW+5)
    assert len(games) == 1 and G.reference(games[0]) is None
    assert G.fee(.10) == .01 and G.fee(.5) == .02
