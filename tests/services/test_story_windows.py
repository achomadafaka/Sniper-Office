import sqlite3

from sniper_office.services import narrative as N, story_windows as SW


def test_open_story_windows_with_their_matched_launches(tmp_path):
    path = str(tmp_path / 'n.db')
    with sqlite3.connect(path) as c:
        c.executescript(N.DDL)
        c.execute("INSERT INTO guesses VALUES('g1','v1','story',100,100,700,'story:trump','Trump headline',20,'[\"TRUMP\"]','[\"trump\"]','news1','story_watch')")
        c.execute("INSERT INTO guesses VALUES('g0','v1','story',10,10,50,'story:old','Old',20,'[]','[]','news0','story_watch')")
        c.execute("INSERT INTO guesses VALUES('m1','v1','model',100,100,700,'meme','x',20,'[]','[]','run','model')")
        c.execute("INSERT INTO launches VALUES('solana','MINT1','Trump Coin','TRUMPC',160,'pumpfun')")
        c.execute("INSERT INTO launches VALUES('solana','MINT2','Nope','NOPE',170,'pumpfun')")
        c.execute("INSERT INTO matches(network_id,mint,source,guess_id,match_kind,guesser_state,matcher_version_hash,matched_at,guess_age_s) VALUES('solana','MINT1','story','g1','fuzzy','ok','h',161,60)")
        c.execute("INSERT INTO matches(network_id,mint,source,guess_id,match_kind,guesser_state,matcher_version_hash,matched_at,guess_age_s) VALUES('solana','MINT2','story','g1','none','ok','h',171,70)")
    doc = SW.windows(path, now=300)
    assert doc['state'] == 'known' and [w['news_id'] for w in doc['rows']] == ['news1']
    w = doc['rows'][0]
    assert w == dict(news_id='news1', title='Trump headline', name='trump', watch_started_at=100., watch_until=700., remaining_s=400,
                     launches=[dict(network_id='solana', mint='MINT1', name='Trump Coin', symbol='TRUMPC', seen_at=160., latency_s=60., match_kind='fuzzy')])
    assert SW.windows(str(tmp_path / 'missing.db'), now=1)['state'] == 'unknown'
