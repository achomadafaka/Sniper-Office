import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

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


def _ticket(desk, ticket, at, mint=MINT, source='scanner', verdict='PASS', network='solana', checks=None):
    evidence = dict(source=source)
    if checks is not None:
        evidence['checks'] = checks
    with closing(sqlite3.connect(desk)) as conn:
        conn.execute("INSERT INTO desk_tickets(ticket_id,network_id,mint,pool,stage,verdict,reason,ts,inputs_json) VALUES(?,?,?,?,?,?,?,?,?)",
                     (ticket, network, mint, 'Po' + 'b' * 40, 'hard_filter', verdict, 'ok', _ts(at), json.dumps(dict(evidence=evidence))))
        conn.commit()


def _order(calls):
    def order(seat, ticket, reason, **plan):
        calls.append((seat.actor, ticket))
        return dict(content=[dict(text=json.dumps(dict(state='queued', request_id='r-' + ticket)))])
    return order


def test_scalp_is_an_order_role():
    assert 'scalp' in P.ORDER_ROLES and 'scalp' not in P.TPSL_ROLES


@pytest.mark.parametrize('book,origin,lp_status,blocked', [
    ('scalp-1', 'creator_pool', 'unknown', True),
    ('scalp-1', 'creator_pool', None, True),
    ('scalp-1', 'creator_pool', 'kill', True),
    ('scalp-1', 'creator_pool', 'pass', False),
    ('scalp-1', 'launchpad_migrated', 'unknown', False),
    ('other-book', 'creator_pool', 'unknown', False),
])
def test_creator_without_proven_lp_is_refused_only_in_scalp_book(tmp_path, book, origin, lp_status, blocked):
    cfg, desk = _setup(tmp_path)
    cfg['ledger_epoch'] = book
    checks = {'pool_origin': {'status': 'pass', 'reason': origin}}
    if lp_status is not None:
        checks['lp'] = dict(status=lp_status, reason='lp_pool_mismatch' if lp_status == 'unknown' else 'test')
    with closing(sqlite3.connect(':memory:')) as conn:
        S.poll(conn, cfg, clock=lambda: NOW)
        _ticket(desk, 'fresh', NOW - 10, checks=checks)
        [result] = S.poll(conn, cfg, clock=lambda: NOW)
        detail = json.loads(conn.execute('SELECT detail_json FROM scalp_receipts').fetchone()[0])
    with closing(sqlite3.connect(cfg['office_db'])) as office:
        queue_size = office.execute("SELECT count(*) FROM desk_paper_requests WHERE kind='order'").fetchone()[0]
    if blocked:
        assert result['outcome'] == 'refused' and result['reason'] == 'scalp_gate:creator_pool_lp_unproven'
        assert detail['pool_origin'] == 'creator_pool' and detail['lp_status'] == (lp_status or 'unknown')
        assert detail['lp_reason'] == checks.get('lp', {}).get('reason')
        assert queue_size == 0
    else:
        assert result['outcome'] == 'queued' and queue_size == 1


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


def test_crash_replay_receipts_the_existing_request_not_a_stale_skip(tmp_path):
    cfg, desk = _setup(tmp_path)
    calls = []
    with closing(sqlite3.connect(':memory:')) as conn:
        S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))
        _ticket(desk, 'fresh', NOW - 500)   # came back after downtime: ticket is past max age
        with closing(sqlite3.connect(cfg['office_db'])) as office:   # the order was queued before the crash
            office.execute('CREATE TABLE desk_paper_requests(request_id TEXT, kind TEXT, epoch_id TEXT, actor_id TEXT, network_id TEXT, mint TEXT)')
            office.execute("INSERT INTO desk_paper_requests VALUES('r-fresh','order','office-v2','sc','solana',?)", (MINT,))
            office.commit()
        got, = S.poll(conn, cfg, clock=lambda: NOW, order=_order(calls))
        assert (got['outcome'], got['reason']) == ('duplicate', 'coin_already_requested')
        with closing(sqlite3.connect(cfg['office_db'])) as office:
            assert office.execute('SELECT COUNT(*) FROM desk_paper_requests').fetchone()[0] == 1
    assert calls == []


def test_replay_against_real_paper_db_leaves_one_request_row(tmp_path):
    cfg, desk = _setup(tmp_path)
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps(dict(policy=dict(enabled=True, clip_usd=10.0, max_concurrent=5, sl_pct=15.0, tp_pct=20.0, max_hold_s=3600.0))))
    cfg.update(book_policy=str(policy), ledger_epoch='scalp-1', review_gate=False)
    with closing(sqlite3.connect(':memory:')) as conn:
        S.poll(conn, cfg, clock=lambda: NOW)
        _ticket(desk, 'fresh', NOW - 10)
        first, = S.poll(conn, cfg, clock=lambda: NOW)
        assert first['outcome'] == 'queued'
        with conn:   # crash before the receipt committed: rewind the cursor and drop the receipt
            conn.execute("UPDATE scalp_state SET v=0 WHERE k='last_row'")
            conn.execute('DELETE FROM scalp_receipts')
        replay, = S.poll(conn, cfg, clock=lambda: NOW + 600)   # back after the ticket went stale
        assert (replay['outcome'], replay['reason']) == ('duplicate', 'coin_already_requested')
        seat = S._seat(cfg, lambda: NOW)
        direct = json.loads(P.paper_order(seat, 'fresh', 'again', thesis='t', disproof='d', exit_plan='e')['content'][0]['text'])
        assert direct['state'] == 'duplicate'
    with closing(sqlite3.connect(cfg['office_db'])) as office:
        assert office.execute("SELECT COUNT(*) FROM desk_paper_requests WHERE kind='order'").fetchone()[0] == 1
