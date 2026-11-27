from contextlib import closing
import json
import sqlite3

from sniper_office.services import omo_events as E


def test_debounce_groups_new_events_across_restarts(tmp_path):
    path = tmp_path / 'journal.db'
    with closing(sqlite3.connect(path)) as conn:
        q = E.Queue(conn, 1000)
        assert q.due(1050, None) == []
        with q.conn:
            q._insert('j7', 'signal-1', {'mint': 'first'}, 1060, 'pending')
        with q.conn:
            q._insert('story', 'story-1', {'mint': 'second'}, 1090, 'pending')
        assert q.due(1119, None) == []
    with closing(sqlite3.connect(path)) as conn:
        q = E.Queue(conn, 1120)
        triggers = q.due(1120, None)
        assert [t['kind'] for t in triggers] == ['j7', 'story']
        with conn:
            E.consume(conn, triggers, 1120)
        with q.conn:
            q._insert('j7', 'signal-1', {'mint': 'repeat'}, 1150, 'pending')
        assert q.due(1200, None) == []
        assert q.due(1300, 180) == [dict(kind='heartbeat')]


def test_dex_baseline_transient_read_and_filter(tmp_path):
    from test_omo_screen import NOW, pair

    old, new, dead = ('0x' + letter * 40 for letter in 'abc')
    tokens = [old]
    available = [False]
    urls = []

    def get(url):
        urls.append(url)
        if '/token-profiles/' in url or '/token-boosts/' in url:
            return [dict(chainId='base', tokenAddress=mint) for mint in tokens], None
        if not available[0]:
            return None, 'rate_limited'
        return dict(pairs=[pair(mint=new), pair(mint=dead, liquidity=100)]), None

    with closing(sqlite3.connect(tmp_path / 'queue.db')) as conn:
        q = E.Queue(conn, NOW)
        q.dex(get, ['base'], NOW)
        assert not any('/tokens/' in url for url in urls)
        tokens.extend([new, dead])
        q.dex(get, ['base'], NOW + 30)
        assert not q.due(NOW + 120, None)
        available[0] = True
        q.dex(get, ['base'], NOW + 60)
        assert not q.due(NOW + 119, None)
        trigger, = q.due(NOW + 120, None)
        assert trigger['kind'] == 'dex' and trigger['mint'] == new
        with conn:
            E.consume(conn, [trigger], NOW + 120)
        q.dex(get, ['base'], NOW + 150)
        assert not q.due(NOW + 250, None)


def test_local_signals_require_new_armed_or_watch_buys_and_a_real_story_match(tmp_path):
    j7, story, journal = (tmp_path / name for name in ('j7.db', 'story.db', 'journal.db'))
    with closing(sqlite3.connect(j7)) as conn, conn:
        conn.executescript('''
          CREATE TABLE desk_tickets(ticket_id,stage,verdict,inputs_json);
          CREATE TABLE j7_signals(signal_id,ticket_id,chain,token,symbol,side,recv_at);
        ''')
        conn.executemany("INSERT INTO desk_tickets VALUES(?,'hard_filter','PASS',?)", [
            (tier, '{"evidence":{"trader":{"tier":"%s"}}}' % tier) for tier in ('armed', 'watch', 'other')])
        conn.executemany("INSERT INTO j7_signals VALUES(?,?,'base','token','COIN',?,?)", [
            ('a', 'armed', 'buy', 1001), ('b', 'watch', 'buy', 1002),
            ('c', 'other', 'buy', 1003), ('d', 'watch', 'sell', 1004), ('e', 'watch', 'buy', 999),
        ])
    with closing(sqlite3.connect(story)) as conn, conn:
        conn.executescript('''
          CREATE TABLE guesses(guess_id,run_id);
          CREATE TABLE matches(network_id,mint,guess_id,matched_at,source,guesser_state,match_kind);
          INSERT INTO guesses VALUES('story','news');
          INSERT INTO matches VALUES('base','first','story',1003,'story','ok','exact');
          INSERT INTO matches VALUES('base','second','story',1004,'story','stale','fuzzy');
        ''')
    with closing(sqlite3.connect(journal)) as conn:
        q = E.Queue(conn, 1000)
        q.local(dict(narrative_db=story), dict(j7_db=j7), 1010)
        q.local(dict(narrative_db=story), dict(j7_db=j7), 1040)
        triggers = q.due(1070, None)
        assert [ev['event_key'] for ev in triggers if ev['kind'] == 'j7'] == ['a', 'b']
        assert [ev['news_id'] for ev in triggers if ev['kind'] == 'story'] == ['news']

        from sniper_office.services import omo_pipeline as P
        calls = []

        def reason(system, package):
            calls.append(package['triggers'])
            return dict(text='{"verdicts":[],"fomo":0}')

        P.cycle(conn, gather=lambda now: dict(candidates=[]), reason=reason,
                place=None, clock=lambda: 1070, triggers=triggers)
        assert calls == [triggers]
        assert P.recent(journal)['cycles'][0]['triggers'] == triggers
        assert q.due(1200, None) == []


def test_restart_requeues_only_fresh_aborted_triggers_once(tmp_path):
    from sniper_office.services import omo_pipeline as P

    with closing(sqlite3.connect(tmp_path / 'events.db')) as conn:
        q = E.Queue(conn, 1000)
        conn.executescript(P.SCHEMA)
        with q.conn:
            q._insert('j7', 'fresh', {'at': 1490}, 1490, 'pending')
        with q.conn:
            q._insert('j7', 'old', {'at': 1100}, 1100, 'pending')
        triggers = q.due(1550, None)
        with conn:
            E.consume(conn, triggers, 1550)
            doc = dict(id=1, at=1550, state='running', triggers=triggers)
            conn.execute('INSERT INTO cycles VALUES(?,?,?)', (1, 1550, json.dumps(doc)))
        assert P.abort_interrupted(conn, 1700) == 1
        assert E.requeue_aborted(conn, 1700) == 1
        assert E.requeue_aborted(conn, 1701) == 0
        assert [t['event_key'] for t in q.due(1700, None)] == ['fresh']
