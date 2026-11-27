"""Operator read view for local paper seals, requests and outcomes."""
from contextlib import ExitStack, closing
from pathlib import Path
import re
import sqlite3

from . import chains, omo_clip, seals
from ..ledger_voids import VOID_COLUMNS, order_columns, void_fields

REQUEST_KEYS = ('request_id', 'kind', 'epoch_id', 'actor_id', 'at', 'ticket_id', 'network_id',
                'mint', 'pool', 'order_id', 'reason', 'detail_json')
FILL_KEYS = ('order_id', 'book_id', 'state', 'requested_at', 'filled_at', 'entry_price_usd',
             'spend_usd', 'costs_usd', 'closed_at', 'exit_usd', 'exit_reason', 'exit_fill_kind')
OUTCOME_KEYS = ('outcome', 'reason', 'at')
MAX_CURSOR = 2**63 - 1


def _open(stack, path):
    try:
        return stack.enter_context(closing(seals.readonly(path)))
    except (OSError, sqlite3.Error, TypeError):
        return None


def _single(conn, table, keys, key, rid):
    """(value, source readable). No rows can be distinguished from query failure."""
    if conn is None:
        return None, False
    try:
        columns = ','.join(keys)
        if table == 'orders':
            columns += ',' + void_fields(conn)
            keys += tuple(name for name, _ in VOID_COLUMNS)
            if 'fill_proof' in order_columns(conn):
                columns += (f", CASE WHEN book_id='{omo_clip.BOOK}' "
                            f"THEN substr(CAST(fill_proof AS BLOB),1,{omo_clip.PROOF_BYTES + 1}) END")
                keys += ('_fill_proof',)
        row = conn.execute(f'SELECT {columns} FROM {table} WHERE {key}=?', (rid,)).fetchone()
    except sqlite3.Error:
        return None, False
    return dict(zip(keys, row)) if row is not None else None, True


def _receipt(ledgers, table, fields, key, rid):
    values = [_single(conn, table, fields, key, rid) for conn in ledgers]
    found = [row for row, _ in values if row is not None]
    if len(found) > 1:
        return dict(state='unknown', reason='ledger_receipt_conflict')
    if found:
        row = found[0]
        if table == 'orders':
            state = row.pop('state')
            row['order_state'] = 'voided' if row['voided_at'] is not None else state
            sizing = omo_clip.proof_sizing(row.pop('_fill_proof', None))
            if sizing is not None:
                row['sizing'] = sizing
        return dict(state='known', **row)
    if not values or not all(ok for _, ok in values):
        return dict(state='unknown', reason='paper_ledger_unavailable')
    return dict(state='absent')


def _fomo(network, mint):
    if not chains.valid_chain(network) or not chains.valid_address(mint):
        return dict(state='unknown', reason='identity_unavailable', url=None)
    url = chains.fomo_url(network, mint)
    return dict(state='unknown', reason='login_required' if url else 'unsupported_network', url=url)


def _row(conn, office, ledgers, raw):
    seq, rid, version, digest, nonce, encoded = raw
    local, body = seals.inspect_record(rid, version, digest, nonce, encoded)
    decision = body['request'] if body else {}
    detail = decision.get('detail')
    refused = body is not None and body['verdict'] == 'refused'
    request, readable = _single(office, 'desk_paper_requests', REQUEST_KEYS, 'request_id', rid)
    verify = dict(local, scope='local_record')
    if body is not None and not refused:
        if request is not None:
            verify = dict(seals.verify_request(conn, request), scope='record_and_request')
        else:
            verify = dict(state='unavailable', reason='request_missing' if readable else 'office_store_unavailable',
                          scope='local_record')
    fill = _receipt(ledgers, 'orders', FILL_KEYS, 'order_id', rid)
    if refused:
        outcome = dict(state='known', outcome='refused', reason=body['outcome_reason'], at=decision['at'], source='decision')
    else:
        outcome = _receipt(ledgers, 'request_outcomes', OUTCOME_KEYS, 'request_id', rid)
        if outcome['state'] == 'absent' and request is not None:
            outcome = dict(state='pending')
        elif outcome['state'] == 'absent' and body is not None and readable:
            outcome = dict(state='not_queued')
    return dict(decision_id=seq, request_id=None if refused or (request is None and readable and fill['state'] != 'known') else rid,
                book_id=detail.get('book_id') if isinstance(detail, dict) else None, at=decision.get('at'),
                network_id=decision.get('network_id'), mint=decision.get('mint'), pool=decision.get('pool'),
                seal=dict(version=version, sha256=digest, nonce=nonce if body is not None else None,
                          preimage=body, canonical_preimage=encoded if body is not None else None, verification=verify),
                fill=fill, outcome=outcome, fomo=_fomo(decision.get('network_id'), decision.get('mint')))


def page(path, office_path, ledger_paths, *, before=None, limit=20, book_id=None):
    """Newest sealed decisions first, paged by the immutable decision sequence."""
    if type(limit) is not int or not 1 <= limit <= 50 or before is not None and (
            type(before) is not int or not 1 <= before <= MAX_CURSOR):
        raise ValueError('proof_page_invalid')
    if book_id is not None and (not isinstance(book_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', book_id)):
        raise ValueError('proof_book_invalid')
    with ExitStack() as stack:
        conn = _open(stack, path)
        if conn is None:
            if before is None:
                # The first sealed decision creates the store. Keep a missing
                # first page distinct from an existing store we cannot read.
                try:
                    Path(path).lstat()
                except FileNotFoundError:
                    return dict(state='known', rows=[], next_before=None)
                except (OSError, TypeError):
                    pass
            return dict(state='unknown', reason='seal_store_unavailable', rows=[], next_before=None)
        try:
            clauses, args = [], []
            if before is not None:
                clauses.append('seq<?')
                args.append(before)
            if book_id is not None:
                # The host seals the book ID separately from the shared Office epoch.
                clauses.append("CASE WHEN json_valid(preimage) THEN json_extract(preimage, '$.request.detail.book_id') END = ?")
                args.append(book_id)
            where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
            raw = conn.execute('SELECT seq,request_id,version,sha256,nonce,preimage FROM seals'
                               + where + ' ORDER BY seq DESC LIMIT ?', (*args, limit + 1)).fetchall()
        except sqlite3.Error:
            return dict(state='unknown', reason='seal_store_unavailable', rows=[], next_before=None)
        if not raw:
            return dict(state='known', rows=[], next_before=None)
        office = _open(stack, office_path)
        ledgers = [_open(stack, p) for p in dict.fromkeys(ledger_paths)]
        rows = [_row(conn, office, ledgers, entry) for entry in raw[:limit]]
        return dict(state='known', rows=rows, next_before=raw[limit - 1][0] if len(raw) > limit else None)
