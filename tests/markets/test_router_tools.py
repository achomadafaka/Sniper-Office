"""Router classification, seat tools, wake sources and the floor read API."""
import json
import re
import sqlite3
from pathlib import Path

import pytest

from conftest import COND, NO, NOW, PLAN, YES, put_market, put_perp, put_quote, put_stock
import sniper_office.markets as M
from sniper_office.markets import api, books as B, common as C, router as R, tools as T, wakes as WK
from sniper_office.plugins import Host


def rooms(title, source='x', summary='', markets=()):
    return R.classify(dict(source=source, title=title, summary=summary), markets)


@pytest.mark.parametrize('title,source,room', [
    ('Nvidia beats earnings estimates, raises guidance; shares jump', 'cnbc_top', 'stocks'),
    ('Bitcoin ETF sees record inflows', 'coindesk', 'crypto'),
    ('Fed signals rate cut as inflation cools', 'bbc_world', 'perps'),
    ('Senate votes to confirm new Supreme Court nominee', 'npr_news', 'polymarket'),
    ('Celtics beat Heat in NBA playoff opener', 'espn_top', 'sports'),
    ('Viral hippo escapes zoo and the internet renames it', 'bbc_world', 'memes'),
])
def test_router_rooms(title, source, room):
    r = rooms(title, source)
    assert room in r['rooms'] and 0 < r['rooms'][room]['score'] <= 100 and r['rooms'][room]['reason']


def test_router_other_and_threshold_and_meme_fields():
    r = rooms('Local council debates parking')
    assert list(r['rooms']) == ['other'] and r['meme'] is None
    m = rooms('Viral hippo escapes zoo and the internet renames it')['meme']
    assert m['name'] == 'Hippo Escapes' and m['ticker'] is None and m['markers']
    assert R.meme_proposal('Quarterly results unchanged') is None


def test_router_source_prior_alone_is_below_the_route_threshold():
    r = rooms('Local council debates parking', source='espn_top')       # a sports source with no sports words: prior 20 < 30
    assert list(r['rooms']) == ['other']
    assert 'sports' in rooms('Local council debates the NBA playoffs', source='espn_top')['rooms']


def test_router_market_overlap_and_places():
    docs = [('c%d' % i, 'Will team%d win the title%d?' % (i, i)) for i in range(10)] + [('cf', 'Will Iran close the Strait of Hormuz before July?')]
    r = rooms('Iran threatens to close the Strait of Hormuz', markets=docs)
    assert r['markets'] == ['cf'] and r['rooms']['polymarket']['score'] >= 50
    assert {p[0] for p in r['places']} == {'IR'}
    assert rooms('Nothing common here at all', markets=docs)['markets'] == []


class FakeTools:
    def __init__(self, tmp, role='pm_trader', **cfg):
        self.db_path, self.actor, self.epoch, self.incarnation = str(tmp / 'office.db'), 'ag_0123456789abcdef', 'ep', 1
        o = sqlite3.connect(self.db_path)
        o.execute('CREATE TABLE IF NOT EXISTS office_v2_roster(actor_id,epoch_id,role,sealed,incarnation)')
        o.execute('DELETE FROM office_v2_roster'); o.execute("INSERT INTO office_v2_roster VALUES(?,?,?,?,?)", (self.actor, 'ep', role, 0, 1)); o.commit(); o.close()
        self.cfg = dict(role=role, markets_db=str(tmp / 'feed.db'), markets_ledger_db=str(tmp / 'ledger.db'), **cfg)
        self.now = NOW
        self.clock = lambda: self.now


def call(name, tools, **kw):
    h = {t[1]: t[5] for t in T.TOOLS}[name]
    r = h(tools, **kw)
    return json.loads(r['content'][0]['text']), r['isError']


def test_rules_close_review_is_assigned_and_receipts_require_the_owner(dbs):
    _, led, tmp = dbs
    led.execute("INSERT INTO bk_books VALUES('perps-rules','perps',NULL,'rules',100,100,1,0)")
    led.execute("""INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,
                    leverage,margin,notional,status,exit_at,exit_reason,strategy_id)
                   VALUES('pos_hype','perps-rules','perps','hyperliquid:HYPE','short',1,25,1,1,25,25,
                          'closed',2,'stop_loss','catalog-v1-perps-ema-900-short')""")
    trader = FakeTools(tmp, role='perps_trader')
    call('lesson_add', trader, pos_id='pos_hype', cause='peer cause', change='peer change')
    read, err = call('close_review_read', trader, pos_id='pos_hype')
    assert not err and read['book_role'] == 'rules' and read['review_owner'] == 'coach'
    assert read['receipt'] is None and read['review_state'] == 'pending'
    assert read['strategy_id'] == 'catalog-v1-perps-ema-900-short'
    book, _ = call('office_books', trader)
    assert book['books'][0]['latest_closes'][0]['pos_id'] == 'pos_hype'
    coach = FakeTools(tmp, role='coach')
    filed, err = call('lesson_add', coach, pos_id='pos_hype', cause='cause', change='change')
    assert not err and filed['receipt']['role'] == 'rules'
    read, err = call('close_review_read', coach, pos_id='pos_hype')
    assert not err and read['review_state'] == 'filed' and read['receipt'] == filed['receipt']
    missing, err = call('close_review_read', coach, pos_id='missing')
    assert err and missing['reason'] == 'pos_unknown_or_open'


def test_tool_groups_and_registration():
    h = Host({})
    M.register(h)
    groups = {}
    for name, t in h.tools.items():
        groups.setdefault(t.group, []).append(name)
    assert set(groups) == {'polymarket', 'perps', 'stocks', 'news', 'office'}
    for need in ('pm_order', 'pm_exit', 'pm_book', 'pm_markets', 'pm_market', 'perp_order', 'perp_book', 'perp_markets', 'stock_order', 'stock_quotes', 'story_list', 'story_route', 'meme_list', 'pm_trackers'):
        assert need in h.tools
    for name in ('pm_order', 'perp_order', 'stock_order'):
        assert {'thesis', 'disproof', 'exit_plan'} <= set(h.tools[name].required) and any(k in h.tools[name].required for k in ('tp_price', 'tp_pct'))
    assert not any(n in ('shell', 'browse') for n in h.tools) and len(h.wake_sources) == 1


def test_order_flow_through_tools_pm(dbs):
    feed, led, tmp = dbs
    put_market(feed); put_quote(feed, YES, 0.48, 0.50)
    t = FakeTools(tmp)
    d, err = call('pm_markets', t, query='fed')
    assert not err and d['markets'][0]['condition_id'] == COND and d['markets'][0]['yes_ask'] == 0.5
    d, err = call('pm_market', t, condition_id=COND)
    assert d['tokens']['YES']['age_s'] == 0 and d['fee']['rate'] == 0.05 and d['question']
    d, err = call('pm_order', t, condition_id=COND, side='YES', usd=100, tp_price=0.7, sl_price=0.3, thesis='', disproof='x', exit_plan='y')
    assert err and d['reason'] == 'plan_missing'
    d, err = call('pm_order', t, condition_id=COND, side='YES', usd=100, tp_price=0.7, sl_price=0.3, strategy='pm-news-scalp', **PLAN)
    assert not err and d['state'] == 'filled' and d['book_id'] == 'pm-pm_trader'
    book, _ = call('pm_book', t)
    assert book['open'][0]['live']['unrealized'] < 0 and book['state'] == 'known' and book['open'][0]['thesis'] == PLAN['thesis']
    d, err = call('pm_exit', t, pos_id=d['pos_id'], reason='test')
    assert d['state'] == 'closed'
    assert call('pm_exit', t, pos_id='nope', reason='x')[1]


def test_tools_refuse_a_seat_not_in_the_roster_and_unconfigured(dbs):
    feed, led, tmp = dbs
    t = FakeTools(tmp)
    t.incarnation = 9
    assert call('pm_book', t) == ({'state': 'refused', 'reason': 'seat_not_in_epoch'}, True)
    t = FakeTools(tmp)
    del t.cfg['markets_db']
    d, err = call('pm_book', t)
    assert err and d['reason'] == 'markets_config_unknown'


def test_perp_and_stock_tools(dbs):
    feed, led, tmp = dbs
    put_perp(feed); put_stock(feed)
    t = FakeTools(tmp, role='perps_trader')
    d, _ = call('perp_markets', t)
    assert d['markets'][0]['coin'] == 'BTC' and d['markets'][0]['funding_apr_pct'] == pytest.approx(0.0001 * 8760 * 100, rel=1e-3)
    d, err = call('perp_order', t, coin='BTC', side='short', margin_usd=100, leverage=3, tp_pct=4, sl_pct=2, strategy='perps-level-break', **PLAN)
    assert d['state'] == 'filled' and call('perp_book', t)[0]['open'][0]['liq_price'] > 100
    d, _ = call('perp_market', t, coin='BTC')
    assert d['state'] == 'known' and call('perp_market', t, coin='NOPE')[1]
    d, _ = call('stock_quotes', t)
    assert d['quotes'][0]['symbol'] == 'NVDA' and d['quotes'][0]['session_open'] is True
    d, err = call('stock_order', t, symbol='NVDA', side='long', margin_usd=50, leverage=2, tp_pct=3, sl_pct=1, strategy='stock-level-break', **PLAN)
    assert d['state'] == 'filled' and call('stock_book', t)[0]['lane'] == 'stocks'
    assert call('perp_strategies', t)[0]['strategies'] and call('stock_strategy_register', t, hypothesis='a', entry_rule='b', exit_rule='c', kill_criterion='d')[0]['state'] == 'registered'


@pytest.mark.parametrize(('tool', 'field'), [('perp_market', 'candles_1h'), ('perp_candles', 'candles')])
def test_perp_hourly_reads_use_exact_completed_archive_rows_when_the_recorder_is_empty(dbs, tool, field):
    from sniper_office.services.replay_history import writer

    feed, _, tmp = dbs
    put_perp(feed, coin='WLFI', mid=.016)
    cut = int(NOW) // 3600 * 3600
    archive = writer(tmp / 'history.db')
    try:
        archive.executemany('INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)', [
            (venue, coin, interval, start, end, .015, .019, .014, .017, 10, source)
            for venue, coin, interval, start, end, source in [
                ('hyperliquid', 'WLFI', '1h', cut - 8 * 3600, cut - 7 * 3600, 'hyperliquid:candleSnapshot'),
                ('hyperliquid', 'WLFI', '1h', cut - 6 * 3600, cut - 5 * 3600, 'hyperliquid:candleSnapshot'),
                ('hyperliquid', 'WLFI', '1h', cut, cut + 3600, 'hyperliquid:candleSnapshot'),
                ('hyperliquid', 'WLFI', '1h', cut - 3600, cut - 60, 'hyperliquid:candleSnapshot'),
                ('hyperliquid', 'WLFI', '1h', cut - 2 * 3600, cut - 3600, 'office:assembled'),
                ('hyperliquid', 'WLFI', '5m', cut - 300, cut, 'hyperliquid:candleSnapshot'),
                ('hyperliquid', 'BTC', '1h', cut - 3600, cut, 'hyperliquid:candleSnapshot'),
                ('bybit', 'WLFI', '1h', cut - 3600, cut, 'hyperliquid:candleSnapshot'),
            ]
        ])
    finally:
        archive.close()

    data, error = call(tool, FakeTools(tmp, role='perps_trader'), coin='WLFI')
    assert not error
    assert [row['start_ts'] for row in data[field]] == [cut - 8 * 3600, cut - 6 * 3600]
    assert [row['age_s'] for row in data[field]] == [NOW - cut + 7 * 3600, NOW - cut + 5 * 3600]
    assert data['candle_coverage'] == {
        'source': 'native_archive', 'latest_close': cut - 5 * 3600, 'latest_age_s': NOW - cut + 5 * 3600,
        'stale': True, 'missing_hours': 1,
    }
    assert 'perp_bars' in data['candle_note']


def test_perp_hourly_reads_keep_the_recorder_and_leave_an_open_bar_out(dbs):
    feed, _, tmp = dbs
    put_perp(feed, coin='WLFI', mid=.016)
    cut = int(NOW) // 3600 * 3600
    feed.executemany("INSERT INTO mk_perp_candles VALUES('WLFI','1h',?,'ok',.015,.019,.014,.017,10,?,'hl',?)",
                     [(t, NOW, NOW) for t in (cut - 3600, cut)])
    data, error = call('perp_market', FakeTools(tmp, role='perps_trader'), coin='WLFI')
    assert not error
    assert [row['start_ts'] for row in data['candles_1h']] == [cut - 3600]
    assert data['candle_coverage']['source'] == 'forward_recorder'
    assert data['candle_coverage']['stale'] is False
    assert not (tmp / 'history.db').exists()


def seed_stories(feed):
    for i, (title, room, score) in enumerate([('Nvidia earnings beat', 'stocks', 80.), ('Fed cuts rates', 'perps', 70.), ('Hippo escapes', 'memes', 60.), ('Minor stock note', 'stocks', 40.)]):
        feed.execute('INSERT INTO mk_news VALUES(?,?,?,?,?,?,?,?,?)', ('n%d' % i, 'cnbc_top', 'https://ex.example/%d' % i, title, '', None, NOW - 60 * i, title.lower(), None))
        feed.execute('INSERT INTO mk_routes(news_id,room,score,reason,classifier,meme_name,meme_ticker,routed_at) VALUES(?,?,?,?,?,?,?,?)', ('n%d' % i, room, score, 'kw', 'rules', 'Hippo' if room == 'memes' else None, 'HIPPO' if room == 'memes' else None, NOW))
    feed.execute("INSERT INTO mk_story_places VALUES('n1','US','United States',39,-98,'rules',?)", (NOW,))


def test_story_tools(dbs):
    feed, led, tmp = dbs
    seed_stories(feed)
    t = FakeTools(tmp, role='newsdesk')
    d, _ = call('story_list', t, room='stocks')
    assert [s['news_id'] for s in d['stories']] == ['n0', 'n3'] and d['stories'][0]['published'] is None and d['stories'][0]['fetched_at'] == NOW
    assert [s['news_id'] for s in call('story_list', t, room='stocks', min_score=50)[0]['stories']] == ['n0']
    assert call('story_list', t, room='bogus')[1]
    assert call('meme_list', t)[0]['candidates'][0]['meme'] == dict(name='Hippo Escapes', ticker=None)
    feed.execute("UPDATE mk_news SET title='Elon Musk discusses a podcast' WHERE news_id='n3'")
    lead = call('meme_list', t)[0]['story_leads'][0]
    assert lead['news_id'] == 'n3' and lead['entity'] == 'Elon Musk' and 'ticker' not in lead
    assert not call('story_route', t, news_id='n2', room='memes', note='The clip has a visual hook.',
                    meme_name='Zoo Break', meme_ticker='$zoo')[1]
    assert api.meme_candidates(feed, NOW)[0]['ticker'] == 'ZOO'
    assert call('story_route', t, news_id='n3', room='crypto', note='mentions a token')[0]['reason'] == 'room_or_note_missing'       # crypto is no longer a live room
    assert call('story_route', t, news_id='n3', room='perps', note='mentions a token')[0]['classifier'] == 'seat:newsdesk'
    assert 'n3' in [s['news_id'] for s in call('story_list', t, room='perps')[0]['stories']]
    assert call('story_route', t, news_id='n3', room='crypto', note='')[1] and call('story_route', t, news_id='zz', room='crypto', note='x')[1]
    assert call('story_place', t, news_id='n0', codes=['IR', 'XX'])[0]['placed'] == ['IR'] and call('story_place', t, news_id='n0', codes=['XX'])[1]
    call('story_debate', t, news_id='n0', text='bull case', stance='for')
    assert call('story_read', t, news_id='n0')[0]['debate'][0]['text'] == 'bull case'
    assert call('story_debates', t, news_id='n0')[0]['turns'][0]['role'] == 'newsdesk'


def test_news_call_lab_scores_against_control(dbs):
    feed, led, tmp = dbs
    put_market(feed); put_quote(feed, YES, 0.48, 0.50); put_quote(feed, NO, 0.50, 0.52)
    t = FakeTools(tmp, role='pm_trader')
    d, err = call('news_call', t, condition_id=COND, side='YES', expected_move_cents=5, horizon='1h', confidence=3, mechanism='new fact', reason='r')
    assert not err and d['entry_ask'] == 0.5 and d['control_ask'] == 0.52
    assert call('news_call', t, condition_id=COND, side='MAYBE', expected_move_cents=5, horizon='1h', confidence=3, mechanism='m', reason='r')[1]
    pending = T.call_scores(feed, led, NOW + 10)[0]
    assert pending['marks']['15m']['state'] == 'pending'
    put_quote(feed, YES, 0.60, 0.62, at=NOW + 900); put_quote(feed, NO, 0.38, 0.40, at=NOW + 900)
    s = T.call_scores(feed, led, NOW + 1000)[0]['marks']
    fee = lambda p: 0.05 * p * (1 - p)
    assert s['15m']['state'] == 'scored' and s['15m']['call_pp'] == pytest.approx((0.60 - 0.50 - fee(0.5) - fee(0.6)) * 100, abs=0.01)
    assert s['15m']['control_pp'] == pytest.approx((0.38 - 0.52 - fee(0.52) - fee(0.38)) * 100, abs=0.01) and s['1h']['state'] == 'pending'
    assert T.call_scores(feed, led, NOW + 90000)[0]['marks']['6h']['state'] == 'censored'            # no stored bid near that horizon: censored, not zero
    put_market(feed, closed=1, resolved=1.0, accepting=0)
    assert T.call_scores(feed, led, NOW + 90000)[0]['resolved_pp'] == pytest.approx((1 - 0.5 - fee(0.5)) * 100, abs=0.01)


def test_explorer_coach_video_tools(dbs):
    feed, led, tmp = dbs
    put_market(feed); put_quote(feed, YES, 0.48, 0.50)
    t = FakeTools(tmp, role='explorer')
    d, _ = call('explorer_note', t, topic='central banks', why_this='fresh', leads=[dict(condition_id=COND, side='YES', note='cheap'), dict(condition_id='bad', side='YES')])
    assert d['leads_recorded'] == 1
    put_market(feed, closed=1, resolved=1.0, accepting=0)
    lead = call('explorer_notes', t)[0]['leads'][0]
    assert lead['price_at'] == 0.5 and lead['resolved_pp'] == 50.0
    call('lesson_add', t, lesson='size down after a stop', for_role='pm_trader')
    assert call('lessons_read', FakeTools(tmp, role='pm_trader'))[0]['lessons'][0]['lesson'].startswith('size down')
    call('skill_save', t, skill='fade', steps='1. read 2. size', why='v1'); call('skill_save', t, skill='fade', steps='1. read 2. check 3. size', why='v2')
    sk = call('skills_read', t)[0]
    assert sk['current'][0]['why'] == 'v2' and sk['history_n'] == 2
    assert call('video_rule_add', t, rule_text='buy the opening range break', source_url='http://not-https.example/v')[1]
    assert call('video_rule_add', t, rule_text='buy the opening range break', source_url='https://video.example/v')[0]['state'] == 'recorded' and call('video_rules', t)[0]['rules'][0]['status'] == 'testing'
    assert call('review_add', t, review='desk is overtrading', priorities='fewer orders')[0]['state'] == 'recorded'


def test_video_rule_without_verified_settings_records_blocker(dbs):
    _, ledger, tmp = dbs
    tools = FakeTools(tmp, role='researcher')
    reason = 'The video does not state the exit SMA length.'
    result, error = call('video_rule_add', tools, rule_text='Bollinger breakout',
                         blocked_reason=reason, source_url='https://video.example/v')
    assert not error
    [item] = api.video_lab(ledger)['rules']
    assert item['rule_id'] == result['rule_id']
    assert item['status'] == 'blocked'
    assert item['replay'] == {'reason': reason}


def test_researcher_can_block_its_pending_rule_in_place(dbs):
    _, ledger, tmp = dbs
    researcher = FakeTools(tmp, role='researcher')
    result, _ = call('video_rule_add', researcher, rule_text='BTC breakout')
    rule_id = result['rule_id']
    reason = 'No native market history covers the source dates.'
    assert call('video_rule_block', FakeTools(tmp, role='coach'),
                rule_id=rule_id, reason=reason)[1]
    researcher = FakeTools(tmp, role='researcher')
    assert not call('video_rule_block', researcher, rule_id=rule_id, reason=reason)[1]
    [item] = api.video_lab(ledger)['rules']
    assert (item['rule_id'], item['status'], item['replay']) == (rule_id, 'blocked', {'reason': reason})
    assert call('video_rule_block', researcher, rule_id=rule_id, reason='Different reason')[1]


class FakeSeat:
    def __init__(self, tmp, role, **cfg):
        self.office = sqlite3.connect(tmp / 'seat.db', isolation_level=None)
        self.cfg = dict(role=role, markets_db=str(tmp / 'feed.db'), markets_ledger_db=str(tmp / 'ledger.db'), **cfg)
        self.state, self.now = {}, NOW + 120
        self.clock = lambda: self.now
        self.actor = 'ag_x'


def test_story_wake_rate_limited_once_per_story_and_room_scoped(dbs):
    feed, led, tmp = dbs
    seed_stories(feed)
    s = FakeSeat(tmp, 'stocks_trader', story_rooms=['stocks'], story_wake_min_s=300)
    w = WK.source(s, False)
    assert w['type'] == 'story' and 'Nvidia earnings beat' in w['prompt'] and 'n0' in w['prompt'] and not w['urgent']
    assert WK.source(s, False) is None                                  # rate limited
    s.now += 301
    assert WK.source(s, False) is None                                  # n3 scored 40 < 60: no wake; n0 already done
    assert WK.source(FakeSeat(tmp, 'x', story_rooms=['sports']), False) is None
    m = FakeSeat(tmp, 'meme_scout', story_rooms=['memes'], story_wake_min_score=50)
    assert 'HIPPO' in WK.source(m, False)['prompt']
    assert WK.source(FakeSeat(tmp, 'y'), False) is None and WK.source(s, True) is None


def test_position_closed_alert_and_candle_wakes(dbs):
    feed, led, tmp = dbs
    put_perp(feed)
    t = FakeTools(tmp, role='perps_trader')
    pid = call('perp_order', t, coin='BTC', side='long', margin_usd=100, leverage=5, tp_pct=20, sl_pct=10, strategy='perps-level-break', **PLAN)[0]['pos_id']
    s = FakeSeat(tmp, 'perps_trader', book_lanes=['perps'], alert_loss_pct=10, candle_wakes_pct=1.0)
    s.now = NOW + 10
    put_perp(feed, mid=98.0, at=NOW + 10)          # about -10% of margin at 5x on a 2% move
    a = WK.source(s, True)
    assert a['type'] == 'position_alert' and a['urgent'] and pid in a['prompt'] and 'loss' in a['prompt']
    assert WK.source(s, True) is None                                    # once per trigger
    put_perp(feed, mid=96.0, at=NOW + 20); s.now = NOW + 20
    B.engine_tick(led, feed, NOW + 20, B.policy())                       # 4% adverse x5 = 20% of margin; the engine closes nothing yet (stop 10%)
    put_perp(feed, mid=89.0, at=NOW + 30); s.now = NOW + 30
    assert B.engine_tick(led, feed, NOW + 30, B.policy()) == {'stop_loss': 1}
    c = WK.source(s, False)
    assert c['type'] == 'position_closed' and 'stop_loss' in c['prompt'] and 'thesis=the data says so' in c['prompt'] and WK.source(s, False) is None
    start = (int(NOW) // 3600) * 3600
    feed.execute("INSERT INTO mk_perp_candles VALUES('BTC','1h',?,'ok',100,103,99,102.5,5,?,'hl',?)", (start, NOW, NOW + 20))
    cw = WK.source(s, False)
    assert cw['type'] == 'candle_move' and '2.50%' in cw['prompt'] and WK.source(s, False) is None


def test_api_shapes_for_the_floor_rooms(dbs):
    feed, led, tmp = dbs
    seed_stories(feed); put_market(feed); put_quote(feed, YES, 0.48, 0.50); put_perp(feed)
    feed.execute("INSERT INTO mk_news VALUES('d','bbc','u','Nvidia earnings beat',NULL,NULL,?,?,'n0')", (NOW, 'nvidia earnings beat'))
    C.status(feed, 'news', True, 'ok', NOW)
    pol = B.policy()
    assert B.place(led, feed, 'pm-a', 'polymarket', dict(condition_id=COND, side='YES', usd=50, tp_price=.7, sl_price=.3, news_id='n1', strategy='pm-news-scalp', **PLAN), NOW, pol)['state'] == 'filled'
    call('story_debate', FakeTools(tmp, role='pm_critic'), news_id='n1', text='bear case')
    nr = api.newsroom(feed, led, NOW + 5, pol)
    assert {'wire', 'calls', 'news_calls', 'debates', 'memes', 'feeds', 'room_counts'} <= set(nr)
    assert [w['news_id'] for w in nr['wire']][0] == 'n0' and nr['wire'][0]['also_from'] == ['bbc'] and nr['calls'][0]['news_id'] == 'n1' and nr['debates']['n1'][0]['text'] == 'bear case' and nr['memes'][0]['ticker'] is None
    sit = api.situation(feed, NOW + 5)
    assert sit['places'][0]['code'] == 'US' and sit['stories'][0]['title'] == 'Fed cuts rates' and 'perps' in sit['stories'][0]['rooms']
    assert api.ST.results(led)['strategies'] and api.paper_labs(feed, led, NOW + 5, pol)['books'][0]['book_id'] == 'pm-a'
    ctl = api.control(feed, led, NOW + 5, pol)
    assert ctl['books'][0]['halted'] is False and ctl['universe']['pm_markets'] == 1 and ctl['feeds'][0]['feed'] == 'news'
    assert api.book_halt(led, 'pm-a', True, 'operator', NOW)['halted'] is True and api.book_halt(led, 'nope', True, 'operator', NOW)['reason'] == 'book_unknown'
    assert B.place(led, feed, 'pm-a', 'polymarket', dict(condition_id=COND, side='YES', usd=50, tp_price=.7, sl_price=.3, strategy='pm-news-scalp', **PLAN), NOW, pol)['reason'] == 'book_halted'
    assert api.coach(led)['lessons'] == [] and api.explorer(feed, led, NOW)['notes'] == [] and api.video_lab(led)['rules'] == [] and api.sports(feed, NOW)['games'] == []
    json.dumps([nr, sit, ctl])      # all of it is plain JSON


def test_panels_register_on_a_host(dbs):
    feed, led, tmp = dbs
    seed_stories(feed)
    h = Host(dict(markets_db=str(tmp / 'feed.db'), markets_ledger_db=str(tmp / 'ledger.db')))
    api.register_panels(h)
    assert set(h.panels) == {'markets_books', 'markets_feeds', 'markets_stories'}
    doc = h.panels['markets_stories'][1](NOW)
    assert doc['shape'] == 'table' and len(doc['rows']) == 4
    assert api.register_panels(Host({})) is None


def test_seatgen_copies_runtime_keys_keeps_actors_and_denies_order_tools(tmp_path):
    from sniper_office.markets import seatgen
    head = dict(actor='ag_aaaaaaaaaaaaaaaa', epoch='ep1', generation=1, family='codex', model='gpt-6.1-sol', codex_auth='/x/auth.json', codex_sha256='abc', office_db='/srv/o/run/data/office.db', role='head',
                desk_db='/srv/o/run/data/desk.db', ticket_wakes=True, data_sources='/srv/o/run/config/data_sources.json')
    (tmp_path / 'head.json').write_text(json.dumps(head))
    assert seatgen.main(['--head', str(tmp_path / 'head.json'), '--out-dir', str(tmp_path / 'out')]) == 0
    first = {r: json.loads((tmp_path / 'out' / ('seat_%s.json' % r)).read_text()) for r in seatgen.SEATS}
    seatgen.main(['--head', str(tmp_path / 'head.json'), '--out-dir', str(tmp_path / 'out')])
    for r, cfg in first.items():
        again = json.loads((tmp_path / 'out' / ('seat_%s.json' % r)).read_text())
        assert again['actor'] == cfg['actor'] and cfg['actor'].startswith('ag_') and len(cfg['actor']) == 19 and int(cfg['actor'][3:], 16) >= 0
        assert (cfg['family'], cfg['model'], cfg['codex_auth'], cfg['codex_sha256']) == ('codex', 'gpt-6.1-sol', '/x/auth.json', 'abc') and 'desk_db' not in cfg and 'ticket_wakes' not in cfg
        assert cfg['plugins'] == ['sniper_office.desk', 'sniper_office.markets'] and cfg['role'] == r and cfg['prompt_file'].endswith('/prompts/%s.md' % r)
    assert len({c['actor'] for c in first.values()}) == len(first)
    assert 'pm_order' not in first['pm_trader']['denied_tools'] and 'perp_order' in first['pm_trader']['denied_tools']
    assert set(first['pm_critic']['denied_tools']) == {'pm_order', 'pm_exit', 'perp_order', 'perp_exit', 'stock_order', 'stock_exit'} and set(first['coach']['denied_tools']) == set(first['pm_critic']['denied_tools'])
    assert first['perps_trader']['book_lanes'] == ['perps'] and first['meme_scout']['story_rooms'] == ['memes'] and 'book_lanes' not in first['newsdesk']
    for r in seatgen.SEATS:
        assert (Path(M.__file__).parent / 'prompts' / ('%s.md' % r)).read_text().startswith('Paper only.')
    h = Host({})
    M.register(h)
    for cfg in first.values():       # every tool a seat is denied, and every group it names, exists
        assert set(cfg['denied_tools']) <= set(h.tools) and set(cfg['tool_groups']) - {'brain'} <= {t.group for t in h.tools.values()}


def test_written_strategies_cover_each_lane_and_the_prompts_name_real_tools():
    from sniper_office.markets import strategies as ST
    for lane, n in (('polymarket', 8), ('perps', 3), ('stocks', 2)):
        assert len(ST.options(lane)) >= n
    h = Host({})
    M.register(h)
    names = set(h.tools) | {'mail_read', 'mail_send', 'db_read', 'brain_read', 'brain_note', 'web_search', 'browse', 'shell', 'sleep', 'request', 'notify_operator'}
    for f in (Path(M.__file__).parent / 'prompts').glob('*.md'):
        called = set(re.findall(r'`([a-z_]+)\(', f.read_text()))
        assert called <= names, (f.name, called - names)


def test_pm_trackers_tool(dbs):
    feed, led, tmp = dbs
    feed.execute("INSERT INTO mk_pm_trackers VALUES('w1','elonmusk','Elon Musk # tweets',?,?,1,234,273,'[[\"a\",5],[\"b\",7]]','l','xtracker',?)", (NOW - 86400, NOW + 7200, NOW - 30))
    feed.execute("INSERT INTO mk_pm_trackers VALUES('w0','elonmusk','old',?,?,0,410,null,'[]','l','xtracker',?)", (NOW - 9 * 86400, NOW - 2 * 86400, NOW - 99))
    d, err = call('pm_trackers', FakeTools(tmp), handle='elonmusk', hours=1)
    assert not err and [w['tracking_id'] for w in d['windows']] == ['w1', 'w0']
    assert d['windows'][0]['hourly'] == [['b', 7]] and d['windows'][0]['hours_left'] == 2.0 and d['windows'][1]['total'] == 410 and 'pace' not in d['windows'][1]


def test_office_books_with_no_book_yet_is_known_and_empty_not_unknown(dbs):
    feed, led, tmp = dbs
    d, err = call('office_books', FakeTools(tmp))
    assert not err and d['state'] == 'known' and d['books'] == [] and 'first fill' in d['note']


def test_office_books_reads_every_book(dbs):
    feed, led, tmp = dbs
    led.execute("INSERT INTO bk_books(book_id,lane,actor_id,role,start_cash,cash,created_at,halted) VALUES('b1','perps','a','perps_trader',1000,997,1,0)")
    led.execute("INSERT INTO bk_positions(pos_id,book_id,lane,instrument,side,qty,entry_price,entry_at,leverage,margin,notional,status,realized,exit_at,exit_reason) VALUES('p1','b1','perps','hl:BTC','long',1,1,1,2,50,100,'closed',-2.5,5,'stop_loss')")
    d, err = call('office_books', FakeTools(tmp))
    assert not err and d['books'][0]['realized'] == -2.5 and d['books'][0]['latest_closes'][0]['exit_reason'] == 'stop_loss' and d['books'][0]['wins'] == 0


def test_perp_bars_are_closed_hyperliquid_candles_oldest_first_with_costs_and_unknown_when_the_venue_fails(dbs, fake):
    # The researcher asked for 201+ contiguous completed BTC perp bars per interval for rule back-tests.
    feed, led, tmp = dbs
    span = 300
    start = int(NOW) // span * span - 300 * span
    candles = [dict(t=(start + i * span) * 1000, T=(start + (i + 1) * span) * 1000 - 1, s='BTC', i='5m', o='1', h='2', l='0.5', c='1.5', v='3', n=4) for i in range(301)]   # the last one is still open
    fake.routes['https://api.hyperliquid.xyz/info'] = ('candleSnapshot', candles)
    d, err = call('perp_bars', FakeTools(tmp), coin='BTC', interval='5m', n=250)
    assert not err and d['state'] == 'known' and d['bar_timezone'] == 'UTC' and d['columns'] == ['start_ts', 'open', 'high', 'low', 'close', 'volume', 'trades']
    assert len(d['rows']) == 250 and d['rows'][-1][0] == start + 299 * span and d['rows'][0][0] < d['rows'][-1][0] and d['contiguous'] is True
    assert d['costs']['fee_bps'] is not None and 'funding' in d['costs']['note']
    assert call('perp_bars', FakeTools(tmp), coin='BTC', interval='7m')[0]['reason'] == 'interval_unsupported'
    fake.routes['https://api.hyperliquid.xyz/info'] = ('candleSnapshot', OSError('down'))
    assert call('perp_bars', FakeTools(tmp), coin='BTC', interval='1h')[0]['state'] == 'unknown'


def test_video_transcript_pages_timestamped_caption_lines_and_refuses_bad_ids(dbs, monkeypatch):
    # The researcher could only see a video's title and description, not the spoken rule text.
    feed, led, tmp = dbs
    events = [dict(tStartMs=0, dDurationMs=9e6)] + [dict(tStartMs=i * 4000, segs=[dict(utf8='rule %d says buy when RSI under 30' % i)]) for i in range(2000)]
    runs = []

    def fake_run(vid, folder):
        runs.append(vid)
        (folder / (vid + '.en.json3')).write_text(json.dumps(dict(events=events)))
        return None
    monkeypatch.setattr(T, '_fetch_captions', fake_run)
    d, err = call('video_transcript', FakeTools(tmp), video_id='sm4CHgiNiog')
    assert not err and d['state'] == 'known' and d['lines'][0] == '[00:00] rule 0 says buy when RSI under 30' and d['total_lines'] == 2000 and d['next_offset']
    d2, _ = call('video_transcript', FakeTools(tmp), video_id='sm4CHgiNiog', offset=d['next_offset'])
    assert d2['lines'][0].startswith('[%s]' % T._mmss(d['next_offset'] * 4)) and runs == ['sm4CHgiNiog']          # cached: fetched once
    assert call('video_transcript', FakeTools(tmp), video_id='../etc/passwd')[0]['reason'] == 'video_id_invalid'
    monkeypatch.setattr(T, '_fetch_captions', lambda vid, folder: 'rate_limited')
    d = call('video_transcript', FakeTools(tmp), video_id='CSXghGU-YPg')[0]
    assert d['reason'] == 'rate_limited' and d['retry_after_s'] == 900


def test_futures_bars_give_closed_es_bars_build_4h_from_full_hours_and_say_there_is_no_paper_lane(dbs, fake):
    feed, led, tmp = dbs
    h0 = int(NOW) // 14400 * 14400 - 300 * 3600
    ts = [h0 + i * 3600 for i in range(301)]                     # the last hour is still open
    q = dict(open=[1.0] * 301, high=[float(i) for i in range(301)], low=[0.5] * 301, close=[1.5] * 301, volume=[10] * 301)
    chart = dict(chart=dict(error=None, result=[dict(meta=dict(symbol='ES=F', instrumentType='FUTURE', exchangeTimezoneName='America/New_York'), timestamp=ts, indicators=dict(quote=[q]))]))
    fake.routes['https://query1.finance.yahoo.com/v8/finance/chart/ES%3DF'] = chart
    d, err = call('futures_bars', FakeTools(tmp), symbol='ES=F', interval='1h', n=250)
    assert not err and d['state'] == 'known' and len(d['rows']) == 250 and d['rows'][-1][0] == ts[-2] and d['instrument_type'] == 'FUTURE'
    assert 'CME Globex' in d['session'] and d['paper_lane'] is None
    d4, _ = call('futures_bars', FakeTools(tmp), symbol='ES=F', interval='4h', n=300)
    assert all(r[0] % 14400 == 0 for r in d4['rows']) and d4['rows'][0][2] == 3.0 and d4['rows'][0][6] == 4 and d4['aggregated_from'] == '1h'      # high of its 4 hours
    assert call('futures_bars', FakeTools(tmp), symbol='ES=F;rm', interval='1h')[0]['reason'] == 'symbol_invalid'


def test_tracker_history_pages_closed_windows_of_comparable_length_with_hourly_counts(dbs):
    # pm_trader asked for timestamped hourly counts from comparable closed windows, paginated, to calibrate post-count calls.
    feed, led, tmp = dbs
    hourly = lambda n: json.dumps([['2026-11-%02dT%02d:00:00.000Z' % (1 + h // 24, h % 24), h % 5] for h in range(n)])
    for i in range(6):     # six closed 48 h windows, newest first by end
        end = NOW - 86400 * (i + 1)
        feed.execute("INSERT INTO mk_pm_trackers VALUES(?,?,?,?,?,0,?,null,?,'l','xtracker',?)", ('c%d' % i, 'elonmusk', 'Elon # tweets %d' % i, end - 48 * 3600, end, 100 + i, hourly(48 if i != 2 else 40), NOW))
    feed.execute("INSERT INTO mk_pm_trackers VALUES('wk','elonmusk','week',?,?,0,500,null,?,'l','xtracker',?)", (NOW - 9 * 86400, NOW - 2 * 86400, hourly(168), NOW))
    feed.execute("INSERT INTO mk_pm_trackers VALUES('open','elonmusk','open',?,?,1,9,9,?,'l','xtracker',?)", (NOW - 3600, NOW + 86400, hourly(1), NOW))
    d, err = call('tracker_history', FakeTools(tmp), handle='elonmusk', window_h=48, page=0)
    assert not err and d['state'] == 'known' and d['comparable_n'] == 6 and [w['tracking_id'] for w in d['windows']][:2] == ['c0', 'c1']
    w = d['windows'][0]
    assert w['hours'] == 48 and w['hourly'][0] == ['2026-11-01T00:00:00.000Z', 0] and w['final_total'] == 100 and w['complete'] is True
    assert next(x for x in d['windows'] + call('tracker_history', FakeTools(tmp), handle='elonmusk', window_h=48, page=1)[0]['windows'] if x['tracking_id'] == 'c2')['complete'] is False
    pages = [call('tracker_history', FakeTools(tmp), handle='elonmusk', window_h=48, page=p)[0] for p in range(d['pages'])]
    assert sum(len(p['windows']) for p in pages) == 6 and all(len(json.dumps(p)) < 16000 for p in pages)
    assert call('tracker_history', FakeTools(tmp), handle='elonmusk', window_h=168)[0]['comparable_n'] == 1


@pytest.mark.parametrize('role,sid', [
    ('pm_trader', 'pm-news-scalp'),
    ('perps_trader', 'perps-level-break'),
    ('stocks_trader', 'stock-level-break'),
])
def test_strategy_results_returns_exact_id_for_each_trader(dbs, role, sid):
    _, _, tmp = dbs
    tools = FakeTools(tmp, role=role)
    doc, err = call('strategy_results', tools, strategy_id=sid)
    assert not err and doc['state'] == 'known'
    assert doc['strategy']['strategy_id'] == sid and doc['strategy']['settled_n'] == 0
    missing, err = call('strategy_results', tools, strategy_id='no-such-id')
    assert err and missing['reason'] == 'strategy_unknown'


def test_strategy_results_retains_registered_summary_and_open_counts(dbs):
    feed, _, tmp = dbs
    put_perp(feed)
    tools = FakeTools(tmp, role='perps_trader')
    registered, err = call('perp_strategy_register', tools, hypothesis='test pullback', entry_rule='paper',
                           exit_rule='rails', kill_criterion='negative mean', min_n=20, kill_mean_lt=0)
    assert not err
    sid = registered['strategy_id']
    filled, err = call('perp_order', tools, coin='BTC', side='long', margin_usd=20, leverage=2,
                       tp_pct=4, sl_pct=2, strategy=sid, **PLAN)
    assert not err and filled['state'] == 'filled'
    doc, err = call('strategy_results', tools, strategy_id=sid)
    assert not err
    row = doc['strategy']
    assert (row['owner'], row['min_n'], row['kill_mean_lt'], row['open_n'], row['settled_n']) == ('perps_trader', 20, 0, 1, 0)


def test_captions_never_ask_for_a_machine_translation(tmp_path, monkeypatch):
    # 0Hgw5sI1puo: with auto subs on, 'en' meant a translation of its Ukrainian auto track (lang=uk&tlang=en), which YouTube answers 429.
    # The English original is 'en-orig'. Uploaded English first; then only the original automatic track.
    import subprocess
    calls = []

    def run(argv, **k):
        calls.append(argv)
        if '--write-auto-subs' in argv:
            (tmp_path / 'vid00000000.en-orig.json3').write_text('{}')
        return subprocess.CompletedProcess(argv, 0, '', '')
    monkeypatch.setattr(subprocess, 'run', run)
    assert T._fetch_captions('vid00000000', tmp_path) is None
    manual, auto = calls
    assert '--write-subs' in manual and '--write-auto-subs' not in manual
    assert '--write-auto-subs' in auto and '--write-subs' not in auto and auto[auto.index('--sub-langs') + 1] == 'en-orig'
    calls.clear(); (tmp_path / 'vid00000000.en-orig.json3').unlink()
    (tmp_path / 'x').mkdir()
    monkeypatch.setattr(subprocess, 'run', lambda argv, **k: calls.append(argv) or (tmp_path / 'x' / 'vid00000000.en.json3').write_text('{}') or subprocess.CompletedProcess(argv, 0, '', ''))
    assert T._fetch_captions('vid00000000', tmp_path / 'x') is None and len(calls) == 1          # uploaded captions found: no automatic request
