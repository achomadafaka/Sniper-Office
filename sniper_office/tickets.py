"""Untrusted agent requests, filed once and kept durable.

Only host adapters supply lease fences. Model arguments must never supply identity,
source, role or a fence. No transport is opened here.
"""
import hashlib
import json
import math

from . import store


def _guard(check):
    if not callable(check):raise TypeError('trusted_fence_required')
    if check() is False:raise PermissionError('stale_generation')


def _text(value):
    if not isinstance(value,str) or not value.strip():raise ValueError('nonempty_text_required')
    return value.strip()


def _clock(value):
    if value is not None and (type(value) not in (float,int) or not math.isfinite(value)):
        raise ValueError('clock_unknown')
    return value


def _ensure(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS office_tickets_pending ON tickets(json_extract(payload_json,'$.outbox_pending'),id)")


def get_ticket(conn,ticket_id):
    row=conn.execute('SELECT payload_json FROM tickets WHERE id=?',(ticket_id,)).fetchone()
    return None if row is None else json.loads(row[0])


def file_ticket(conn,*,author,problem,expected_impact,evidence_refs,done_when,guard,known_at=None):
    author,problem,done_when=map(_text,(author,problem,done_when))
    if expected_impact is not None and (type(expected_impact) not in (float,int) or not math.isfinite(expected_impact)):
        raise ValueError('invalid_expected_impact')
    if not isinstance(evidence_refs,list) or not evidence_refs:
        raise ValueError('evidence_required')
    refs=sorted({_text(ref) for ref in evidence_refs})
    normalized=' '.join(problem.split()).casefold()
    ticket_id='office-ticket-'+hashlib.sha256(store.canonical_json({'problem':normalized,'evidence':refs})).hexdigest()
    ticket=dict(ticket_id=ticket_id,author=author,problem=problem,expected_impact=expected_impact,
                evidence_refs=refs,done_when=done_when,known_at=_clock(known_at),state='proposed',
                untrusted_office_request=True,history=[],effects=[],last_event_number=-1,outbox_pending=False)
    with store.write_transaction(conn):
        _guard(guard);_ensure(conn)
        if get_ticket(conn,ticket_id) is None:
            conn.execute('INSERT INTO tickets VALUES(?,?)',(ticket_id,store.canonical_json(ticket).decode('utf-8')))
    return ticket_id
