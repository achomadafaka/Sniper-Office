import sqlite3

from test_desk_plugin import call, desk, seat, ticket


def test_omo_feed_includes_market_cap_kills_and_unverified_tickets(tmp_path, monkeypatch):
    path = desk(tmp_path / 'd.db', [ticket('pass', 3), ticket('low', 2), ticket('gap', 1)])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE desk_tickets SET verdict='SKIP',reason='kill:mcap:mcap_safety' WHERE ticket_id='low'")
        conn.execute("UPDATE desk_tickets SET verdict='SKIP',reason='rug_check_unknown:top10_pct' WHERE ticket_id='gap'")
    t = seat(tmp_path, monkeypatch, role='omo', cfg=dict(desk_db=path))
    _, doc = call(t, 'feed_list')
    assert [(r['ticket_id'], r['status'], r['prefilter_reason']) for r in doc['items']] == [
        ('gap', 'unverified', 'rug_check_unknown:top10_pct'),
        ('low', 'skip', 'kill:mcap:mcap_safety'), ('pass', 'pass', 'pass')]
    _, older = call(t, 'feed_list', before=3)
    assert [r['ticket_id'] for r in older['items']] == ['low', 'pass']
    scout = seat(tmp_path, monkeypatch, role='scout', cfg=dict(desk_db=path))
    assert [r['ticket_id'] for r in call(scout, 'feed_list')[1]['items']] == ['pass']


def test_omo_feed_paginates_past_output_cap_without_omitting_tickets(tmp_path, monkeypatch):
    path = desk(tmp_path / 'd.db', [ticket(str(i), 5) for i in range(75)])
    t = seat(tmp_path, monkeypatch, role='omo', cfg=dict(desk_db=path))
    ids, before = [], None
    for _ in range(10):
        _, page = call(t, 'feed_list', **({'before': before} if before is not None else {}))
        ids.extend(r['ticket_id'] for r in page['items'])
        before = page['next_before']
        if before is None:
            break
    assert ids == [str(i) for i in reversed(range(75))]
