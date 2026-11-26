import pytest

from sniper_office.markets import api, router
from conftest import NOW


@pytest.mark.parametrize('title', [
    'Trending News: Bitcoin gains on the internet',
    'Musk Escapes Scandal on Spotify Podcast',
    'BBC News calls the internet viral',
    'Viral meme called “Trending News”',
])
def test_generic_markers_do_not_route_memes(title):
    assert 'memes' not in router.classify(dict(title=title))['rooms']


def test_candidates_use_latest_seat_verdict_and_rank_after_filtering(dbs):
    feed, _, _ = dbs

    def story(key, title):
        feed.execute('INSERT INTO mk_news(news_id,source,url,title,fetched_at) VALUES(?,?,?,?,?)',
                     (key, 'bbc_world', 'https://example.test', title, NOW))

    def route(key, classifier, score, name=None, ticker=None, reason='Candidate', at=NOW):
        feed.execute("""INSERT INTO mk_routes(news_id,room,score,reason,classifier,meme_name,meme_ticker,routed_at)
                        VALUES(?,'memes',?,?,?,?,?,?)""", (key, score, reason, classifier, name, ticker, at))

    for i in range(7):
        key = str(i)
        story(key, 'Hippo escapes zoo')
        route(key, 'rules', 90, 'Hippo', 'HIPPO')
    route('0', 'seat:narrative', 20, 'Tracked Hippo', 'TRACK')
    route('1', 'seat:narrative', 99, 'Old Hippo', 'OLD', at=NOW - 1)
    route('1', 'seat:newsdesk', 85, 'Zoo Break', 'ZOO',
          'The clip has a simple visual hook. publisher1795667340 fetch1795667400')
    route('2', 'seat:narrative', 90, reason='This is not a meme.')
    story('junk', 'Trending News on the internet')
    route('junk', 'rules', 100, 'Trending News', 'TRENDING')
    story('unnamed', 'Musk on a podcast')
    route('unnamed', 'seat:newsdesk', 99)

    rows = api.meme_candidates(feed, NOW)
    assert [row['news_id'] for row in rows] == ['1', '3', '4', '5', '6']
    assert (rows[0]['name'], rows[0]['ticker'], rows[0]['score']) == ('Zoo Break', 'ZOO', 85)
    assert rows[0]['why'] == 'The clip has a simple visual hook.'
    assert '1795667340' in rows[0]['why_full']
    assert all(row['name'] and row['ticker'] is None for row in rows[1:])


def test_story_leads_rank_entities_and_source_coverage_without_coin_claims(dbs):
    from sniper_office.markets.meme_leads import story_leads

    feed, _, _ = dbs
    for key, title, source, age, dup in [
        ('generic', 'Trending News on the internet', 'wire', 0, None),
        ('named', 'Viral meme called “Rocket Banana” by Elon Musk', 'wire', 0, None),
        ('one', 'Donald Trump announces a surprise', 'wire', 7200, None),
        ('two', 'Elon Musk teases a podcast', 'wire', 7200, None),
        ('copy', 'Elon Musk teases a podcast', 'other', 300, 'two'),
        ('same', 'Elon Musk teases a podcast', 'wire', 100, 'two'),
        ('weak', 'Musk discusses a podcast', 'wire', 7200, None),
        ('veto', 'Taylor Swift announces a podcast', 'wire', 0, None),
        ('stale', 'Jeff Bezos discusses a podcast', 'wire', 90000, None),
    ]:
        feed.execute("""INSERT INTO mk_news(news_id,title,source,url,fetched_at,dup_of)
                        VALUES(?,?,?,'https://example.test',?,?)""", (key, title, source, NOW-age, dup))
    feed.execute("""INSERT INTO mk_routes(news_id,room,score,reason,classifier,routed_at)
                    VALUES('veto','memes',15,'Not a meme','seat:scout',?)""", (NOW,))
    rows = story_leads(feed, NOW)
    assert [r['news_id'] for r in rows] == ['two', 'one', 'weak']
    assert rows[0]['source_count'] == 2 and rows[0]['age_s'] == 7200
    assert rows[0]['entity'] == 'Elon Musk'
    assert all(not {'mint', 'ticker', 'name'} & r.keys() for r in rows)
