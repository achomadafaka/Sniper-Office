"""Rules-only scalp book (scalp-1): one paper entry per fresh scanner PASS ticket, no model calls.

Polls desk.db for hard_filter PASS tickets newer than the last seen row and orders each through the
desk paper path (P.paper_order) as the scalp roster seat. That path keeps the book's rug rails and
one-entry-per-coin rule; the book policy (clip_usd, max_concurrent, sl_pct/tp_pct, max_hold_s) sizes
and exits the position in the filler. Every ticket read leaves one receipt (queued, refused, skipped)
so the book can be scored. Ships disabled: enabled must be true in the config.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import logging
from pathlib import Path
import sqlite3
import time
from ..desk import chains as CH, paper as P

LOG = logging.getLogger(__name__)
ROLE = 'scalp'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS scalp_state(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scalp_receipts(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, ticket_row INTEGER NOT NULL,
  ticket_id TEXT NOT NULL, network_id TEXT, mint TEXT, ticket_age_s REAL, outcome TEXT NOT NULL, reason TEXT, detail_json TEXT);
CREATE INDEX IF NOT EXISTS scalp_receipts_at ON scalp_receipts(at);
'''
NOT_SCANNER = ('omo_screen', 'j7')


def _seat(cfg, clock):
    with closing(P.ro(cfg['office_db'])) as conn:
        row = conn.execute('SELECT epoch_id,incarnation FROM office_v2_roster WHERE actor_id=? AND role=? AND sealed=0',
                           (cfg['actor'], ROLE)).fetchone()
    return P._HostSeat(cfg, cfg['actor'], row[0], row[1], clock, None) if row else None


def _skip_source(raw):
    """None for a scanner ticket; a skip reason otherwise. Unreadable inputs fail closed."""
    try:
        evidence = json.loads(raw).get('evidence') or {}
        copied = evidence.get('source') in NOT_SCANNER or (evidence.get('discovery') or {}).get('source') in NOT_SCANNER
    except (AttributeError, ValueError, TypeError):
        return 'ticket_inputs_unreadable'
    return 'not_scanner_ticket' if copied else None


def _requested(cfg, seat, network, mint):
    """The scalp seat's existing order request for this coin, or None (checked before the age rule so a crash replay
    receipts the order that exists instead of a stale skip)."""
    if seat is None:
        return None
    try:
        with closing(P.ro(cfg['office_db'])) as conn:
            row = conn.execute("SELECT request_id FROM desk_paper_requests WHERE kind='order' AND epoch_id=? AND actor_id=? AND network_id IS ? AND mint=? LIMIT 1",
                               (seat.epoch, seat.actor, network, mint)).fetchone()
    except sqlite3.OperationalError:   # no request table yet: nothing ordered
        return None
    return row[0] if row else None


def _entries_today(conn, now):
    midnight = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return conn.execute("SELECT COUNT(*) FROM scalp_receipts WHERE outcome='queued' AND at>=?", (midnight,)).fetchone()[0]


def poll(conn, cfg, *, clock=time.time, order=P.paper_order):
    """One pass. Returns the receipts written. The cursor and each receipt commit together, so a restart resumes
    after the last receipted row; an order placed just before a crash is answered duplicate on the replay."""
    conn.executescript(SCHEMA)
    if cfg.get('enabled') is not True:
        return []
    last = conn.execute("SELECT v FROM scalp_state WHERE k='last_row'").fetchone()
    with closing(P.ro(cfg['desk_db'])) as desk:
        if last is None:   # first start: only tickets from now on, no backfill
            top = desk.execute('SELECT COALESCE(MAX(id),0) FROM desk_tickets').fetchone()[0]
            with conn:
                conn.execute("INSERT INTO scalp_state(k,v) VALUES('last_row',?)", (top,))
            return []
        rows = desk.execute('''SELECT id,ticket_id,network_id,mint,ts,substr(inputs_json,1,65536) FROM desk_tickets
                               WHERE id>? AND stage='hard_filter' AND verdict='PASS' AND pool IS NOT NULL
                               ORDER BY id LIMIT 200''', (last[0],)).fetchall()
    seat = _seat(cfg, clock) if rows else None
    out = []
    for row_id, ticket, network, mint, stamp, raw in rows:
        now = clock()
        at = P._stamp(stamp)
        age = None if at is None else now - at
        outcome, reason, detail = 'skipped', None, None
        reason = _skip_source(raw)
        prior = None if reason else _requested(cfg, seat, network, mint)
        if reason:
            pass
        elif prior:
            outcome, reason, detail = 'duplicate', 'coin_already_requested', dict(request_id=prior)
        elif age is None or not 0 <= age <= cfg['max_ticket_age_s']:
            reason = 'ticket_stale'
        elif CH.chain_of(network, network) not in cfg['networks']:
            reason = 'network_not_enabled'
        elif _entries_today(conn, now) >= cfg['daily_entry_cap']:
            reason = 'daily_entry_cap'
        elif seat is None:
            reason = 'scalp_seat_missing'
        else:
            try:
                result = order(seat, ticket, 'scalp rules: fresh scanner PASS',
                               thesis='fresh scanner PASS ticket; rules-only scalp entry',
                               disproof='book stop loss or max hold',
                               exit_plan='book take profit, stop loss and max hold (scalp-1 policy)')
                doc = json.loads(result['content'][0]['text'])
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                doc = dict(state='unknown', reason='order_failed:' + type(exc).__name__)
            outcome, reason, detail = doc.get('state') or 'unknown', doc.get('reason'), doc
        receipt = (now, row_id, ticket, network, mint, age, outcome, reason, json.dumps(detail, sort_keys=True, default=str)[:4000] if detail else None)
        with conn:
            conn.execute('''INSERT INTO scalp_receipts(at,ticket_row,ticket_id,network_id,mint,ticket_age_s,outcome,reason,detail_json)
                            VALUES(?,?,?,?,?,?,?,?,?)''', receipt)
            conn.execute("UPDATE scalp_state SET v=? WHERE k='last_row'", (row_id,))
        out.append(dict(ticket_id=ticket, outcome=outcome, reason=reason))
    return out


def check(cfg):
    for key in ('scalp_db', 'desk_db', 'office_db', 'ledger_db', 'book_policy', 'actor', 'ledger_epoch'):
        if not isinstance(cfg.get(key), str) or not cfg[key]:
            raise ValueError('missing_' + key)
    if type(cfg.get('max_ticket_age_s')) not in (int, float) or not 0 < cfg['max_ticket_age_s'] <= 600:
        raise ValueError('invalid_max_ticket_age_s')
    if type(cfg.get('daily_entry_cap')) is not int or not 0 <= cfg['daily_entry_cap'] <= 500:
        raise ValueError('invalid_daily_entry_cap')
    if not isinstance(cfg.get('networks'), list) or not cfg['networks']:
        raise ValueError('invalid_networks')
    if type(cfg.get('poll_s')) is not int or not 2 <= cfg['poll_s'] <= 300:
        raise ValueError('invalid_poll_s')
    return cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    cfg = check(json.loads(Path(args.config).read_text()))
    path = Path(cfg['scalp_db'])
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(path, timeout=5)) as conn:
            while True:
                try:
                    for receipt in poll(conn, cfg):
                        LOG.info('scalp %s', receipt)
                except (OSError, sqlite3.Error) as exc:
                    LOG.warning('scalp poll failed: %s', exc)
                if args.once:
                    return
                time.sleep(cfg['poll_s'])


if __name__ == '__main__':
    main()
