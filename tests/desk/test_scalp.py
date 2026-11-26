import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from sniper_office.desk import paper as P
from sniper_office.services import scalp as S

NOW = 1_800_000_000.0
MINT = 'So' + 'a' * 40


def _ts(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def _setup(tmp_path, roster=True):
    desk, office = tmp_path / 'desk.db', tmp_path / 'office.db'
    with closing(sqlite3.connect(desk)) as conn:
        conn.execute('''CREATE TABLE desk_tickets(id INTEGER PRIMARY KEY, ticket_id TEXT NOT NULL, network_id TEXT NOT NULL, mint TEXT NOT NULL,
                        pool TEXT, stage TEXT NOT NULL, verdict TEXT NOT NULL, reason TEXT NOT NULL, ts TEXT NOT NULL, inputs_json TEXT NOT NULL)''')
        conn.commit()
    with closing(sqlite3.connect(office)) as conn:
        conn.execute('CREATE TABLE office_v2_roster(actor_id TEXT, epoch_id TEXT, role TEXT, generation INT, incarnation INT, sealed INT, updated_at REAL)')
        if roster:
            conn.execute("INSERT INTO office_v2_roster VALUES('sc','office-v2','scalp',1,1,0,0)")
        conn.commit()
    cfg = dict(enabled=True, desk_db=str(desk), office_db=str(office), actor='sc', networks=['solana'],
               max_ticket_age_s=120, daily_entry_cap=2)
    return cfg, desk


def _ticket(desk, ticket, at, mint=MINT, source='scanner', verdict='PASS', network='solana'):
    with closing(sqlite3.connect(desk)) as conn:
        conn.execute("INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json) VALUES(?,?,?,?,?,?,?,?,?)",
                     (ticket, network, mint, 'Po' + 'b' * 40, 'hard_filter', verdict, 'ok', _ts(at), json.dumps(dict(evidence=dict(source=source)))))
        conn.commit()


def _order(calls):
    def order(seat, ticket, reason, **plan):
        calls.append((seat.actor, ticket))
        return dict(content=[dict(text=json.dumps(dict(state='queued', request_id='r-' + ticket)))])
    return order


def test_scalp_is_an_order_role():
    assert 'scalp' in P.ORDER_ROLES and 'scalp' not in P.TPSL_ROLES


def test_disabled_and_first_start_place_nothing(tmp_path):
    cfg, desk = _setup(tmp_path)
    _ticket(desk, 'old', NOW - 5)
    calls = []
    with closing(sqlite3.connect(':memory:')) as conn:
        assert S.poll(conn, dict(cfg, enabled=False), clock=lambda: NOW, order=_order(calls)) == []
        assert S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls)) == []   # cursor set at the top: no backfill
        assert S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls)) == []
    assert calls == []


def test_fresh_scanner_pass_orders_once_and_skips_are_receipted(tmp_path):
    cfg, desk = _setup(tmp_path)
    calls = []
    with closing(sqlite3.connect(':memory:')) as conn:
        S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))
        _ticket(desk, 'fresh', NOW - 10)
        _ticket(desk, 'stale', NOW - 500, mint='So' + 'c' * 40)
        _ticket(desk, 'copy', NOW - 10, mint='So' + 'd' * 40, source='j7')
        _ticket(desk, 'fail', NOW - 10, verdict='FAIL')
        _ticket(desk, 'evm', NOW - 10, mint='0x' + 'e' * 40, network='base')
        _ticket(desk, 'second', NOW - 10, mint='So' + 'f' * 40)
        _ticket(desk, 'capped', NOW - 10, mint='So' + 'g' * 40)
        got = S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))
        assert [(r['ticket_id'], r['outcome'], r['reason']) for r in got] == [
            ('fresh', 'queued', None), ('stale', 'skipped', 'ticket_stale'), ('copy', 'skipped', 'not_scanner_ticket'),
            ('evm', 'skipped', 'network_not_enabled'), ('second', 'queued', None), ('capped', 'skipped', 'daily_entry_cap')]
        assert S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls)) == []   # restart-safe cursor: nothing twice
        assert conn.execute('SELECT COUNT(*) FROM scalp_receipts').fetchone()[0] == 6
    assert calls == [('sc', 'fresh'), ('sc', 'second')]


def test_missing_roster_seat_is_a_receipted_skip(tmp_path):
    cfg, desk = _setup(tmp_path, roster=False)
    calls = []
    with closing(sqlite3.connect(':memory:')) as conn:
        S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))
        _ticket(desk, 'fresh', NOW - 10)
        assert S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))[0]['reason'] == 'scalp_seat_missing'
    assert calls == []


def test_unreadable_ticket_inputs_fail_closed(tmp_path):
    cfg, desk = _setup(tmp_path)
    calls = []
    with closing(sqlite3.connect(':memory:')) as conn:
        S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))
        _ticket(desk, 'bad', NOW - 10)
        with closing(sqlite3.connect(desk)) as d:
            d.execute("UPDATE desk_tickets SET inputs_json='{truncated' WHERE ticket_id='bad'")
            d.commit()
        assert S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))[0]['reason'] == 'ticket_inputs_unreadable'
    assert calls == []
