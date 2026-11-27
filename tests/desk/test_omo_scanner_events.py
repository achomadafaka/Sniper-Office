import json
import sqlite3
from datetime import datetime, timezone

from sniper_office.services import omo_events as E

MINT, POOL = 'So11111111111111111111111111111111111111112', 'CWMVqwRdVsTRubXjSUkzzKtgJ3nxcfyLy8471A7YdhNk'


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def desk(tmp_path, rows):
    path = tmp_path / 'desk.db'
    c = sqlite3.connect(path)
    c.execute('CREATE TABLE desk_tickets(id INTEGER PRIMARY KEY, ticket_id TEXT, network_id TEXT, mint TEXT, pool TEXT, stage TEXT, verdict TEXT, reason TEXT, ts TEXT, inputs_json TEXT)')
    c.executemany('INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,ts,inputs_json) VALUES(?,?,?,?,?,?,?,?)', rows)
    c.commit(); c.close()
    return path


def test_a_scanner_pass_wakes_omo_after_a_short_settle_and_carries_its_ticket(tmp_path):
    now = 1_800_000_000.
    path = desk(tmp_path, [
        ('office:feed:pass', 'solana', MINT, POOL, 'hard_filter', 'PASS', iso(now - 3), json.dumps(dict(evidence=dict(source='office:feed')))),
        ('office:feed:skip', 'solana', MINT, POOL, 'hard_filter', 'SKIP', iso(now - 3), '{}'),
        ('office:feed:omo', 'solana', MINT, POOL, 'hard_filter', 'PASS', iso(now - 3), json.dumps(dict(evidence=dict(source='omo_screen')))),
    ])
    conn = sqlite3.connect(':memory:')
    q = E.Queue(conn, now - 100)
    q.local({}, dict(desk_db=str(path)), now)
    assert q.due(now + 2, heartbeat=300) == []                    # settling
    (event,) = q.due(now + E.SCANNER_DEBOUNCE_S, heartbeat=300)   # 5 s, not the 60 s event debounce
    assert event['kind'] == 'scanner' and event['ticket_id'] == 'office:feed:pass' and event['pool'] == POOL
    assert E.SCANNER_DEBOUNCE_S < E.DEBOUNCE_S


def test_only_collector_tickets_on_known_chains_wake_omo(tmp_path):
    now = 1_800_000_000.
    ok = json.dumps(dict(evidence=dict(source='office:feed')))
    path = desk(tmp_path, [
        ('office:feed:abc', 'solana', MINT, POOL, 'hard_filter', 'PASS', iso(now - 3), ok),
        ('unrelated:ticket', 'solana', MINT, POOL, 'hard_filter', 'PASS', iso(now - 3), '{}'),
        ('office:feed:zz', 'madeupchain', MINT, POOL, 'hard_filter', 'PASS', iso(now - 3), ok),
    ])
    with sqlite3.connect(path) as c:
        assert [t for t, _ in E._scanner_passes(c, now - 100, now)] == ['office:feed:abc']
