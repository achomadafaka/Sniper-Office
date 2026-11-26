"""A seat's structured skip: the decision not to order a ticket or copy a signal, with its reason, so the floor can show it beside the ticket or signal.
Orders and refusals are recorded by the order path already; this covers the decisions that leave no order. One row per seat and item, a later call replaces it."""
import re
import time
from contextlib import closing

from . import paper as P

SCHEMA = ('CREATE TABLE IF NOT EXISTS desk_skips(actor_id TEXT NOT NULL,epoch_id TEXT NOT NULL,item TEXT NOT NULL,ticket_id TEXT,signal_id TEXT,decision TEXT NOT NULL,'
          'reason TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(actor_id,epoch_id,item))')
DECISIONS = ('skip', 'watch')
TICKET_ID = re.compile(r'[A-Za-z0-9:_.-]{1,256}\Z')
SIGNAL_ID = re.compile(r'[A-Za-z0-9:_.-]{1,80}\Z')


def decision_record(tools, decision, reason, ticket_id=None, signal_id=None):
    if P.role_of(tools) not in P.ORDER_ROLES:
        return P.refused('role_cannot_record_decisions')
    if decision not in DECISIONS:
        return P.refused('decision_invalid', decisions=list(DECISIONS), note='an order records itself; this is for skip or watch')
    ids = [(value, pattern) for value, pattern in ((ticket_id, TICKET_ID), (signal_id, SIGNAL_ID))
           if value is not None]
    if not ids or not all(isinstance(value, str) and pattern.fullmatch(value) for value, pattern in ids):
        return P.refused('ticket_or_signal_required')
    if not isinstance(reason, str) or not reason.strip():
        return P.refused('reason_required')
    at = tools.clock() if callable(getattr(tools, 'clock', None)) else time.time()
    item = 'ticket:' + ticket_id if ticket_id else 'signal:' + signal_id
    with closing(P.own(tools)) as conn, conn:
        conn.execute(SCHEMA)
        conn.execute('INSERT OR REPLACE INTO desk_skips VALUES(?,?,?,?,?,?,?,?)', (tools.actor, tools.epoch, item, ticket_id, signal_id, decision, reason.strip()[:300], at))
    return P.out(dict(state='recorded', item=item, decision=decision, at=at))


def rows(conn, limit):
    """[(actor_id, at, ticket_id, signal_id, decision, reason)] newest first; [] when the table does not exist yet."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='desk_skips'").fetchone():
        return []
    return conn.execute('SELECT actor_id,at,ticket_id,signal_id,decision,reason FROM desk_skips ORDER BY at DESC LIMIT ?', (limit,)).fetchall()
