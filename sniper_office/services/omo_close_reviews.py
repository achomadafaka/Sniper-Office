"""Evidence and write receipts for Omo's paper close reviews."""
from contextlib import closing
from functools import partial
import json
import math
import sqlite3

from ..desk import chains, paper
from ..ledger_voids import active_orders, order_columns
from .omo_book import BOOK

MAX_BATCH = 4
MAX_FACT_BYTES = 4096
INPUT_FIELD = 'close_review_facts'


def _text(value, limit):
    if isinstance(value, str):
        return value.strip().encode(errors='replace')[:limit].decode(errors='ignore') or None
    return None


def _object(raw):
    try:
        doc = json.loads(raw or '{}')
    except (ValueError, TypeError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _same(a, b):
    return a is None and b is None or chains.same_address(a, b)


def _reviewable_close(encoding, raw_id, spend, proceeds, fees, filled_at, closed_at):
    if raw_id is None or not all(map(_finite, (spend, proceeds, fees, filled_at, closed_at))):
        return False
    try:
        order_id = raw_id.decode(encoding)
    except UnicodeDecodeError:
        return False
    return 0 < len(order_id) <= 128 and order_id == order_id.strip() and _finite(proceeds - spend - fees)


def _entry_plans(seat, rows):
    by_id = {row['order_id']: row for row in rows}
    if not by_id:
        return {}
    try:
        with closing(paper.ro(seat.db_path)) as conn:
            requests = conn.execute(
                f"""SELECT request_id,network_id,mint,pool,substr(detail_json,1,8192)
                    FROM desk_paper_requests WHERE kind='order'
                    AND request_id IN ({','.join('?' for _ in by_id)})""", tuple(by_id)).fetchall()
    except (OSError, sqlite3.Error):
        return {}
    plans = {}
    for order_id, network, mint, pool, raw in requests:
        row = by_id[order_id]
        detail = _object(raw)
        plan = detail.get('plan')
        if (isinstance(plan, dict) and detail.get('book_id', BOOK) == BOOK
                and row['network_id'] == network and _same(row['mint'], mint) and _same(row['pool'], pool)):
            plans[order_id] = plan
    return plans


def _pending(conn, now):
    conn.row_factory = sqlite3.Row
    encoding = conn.execute('PRAGMA encoding').fetchone()[0]
    conn.create_function('reviewable_close', 6, partial(_reviewable_close, encoding), deterministic=True)
    have_reviews = conn.execute("SELECT 1 FROM sqlite_master WHERE name='order_reviews'").fetchone()
    unreviewed = 'AND NOT EXISTS(SELECT 1 FROM order_reviews r WHERE r.order_id=o.order_id)' if have_reviews else ''
    columns = order_columns(conn)
    network = 'o.network_id' if 'network_id' in columns else 'NULL'
    proof = 'substr(o.exit_proof,1,8192)' if 'exit_proof' in columns else 'NULL'
    return conn.execute(
        f"""SELECT o.order_id,{network} AS network_id,o.mint,o.pool,o.filled_at,o.closed_at,
                   o.spend_usd,o.exit_usd,IFNULL(o.costs_usd,0) AS fees_usd,o.exit_reason,o.exit_fill_kind,
                   {proof} AS proof,COUNT(*) OVER () AS pending
            FROM orders o
            WHERE o.book_id=? AND o.state='closed' AND {active_orders(conn)} {unreviewed}
              AND o.filled_at>0 AND o.closed_at BETWEEN o.filled_at AND ?
              AND typeof(o.spend_usd) IN ('real','integer') AND o.spend_usd>0
              AND typeof(o.exit_usd) IN ('real','integer') AND o.exit_usd>=0
              AND typeof(IFNULL(o.costs_usd,0)) IN ('real','integer') AND IFNULL(o.costs_usd,0)>=0
              AND typeof(o.order_id)='text'
              AND reviewable_close(CAST(o.order_id AS BLOB),o.spend_usd,o.exit_usd,IFNULL(o.costs_usd,0),o.filled_at,o.closed_at)
            ORDER BY o.exit_usd-o.spend_usd-IFNULL(o.costs_usd,0)<0 DESC,o.closed_at,o.order_id LIMIT ?""",
        (BOOK, now, MAX_BATCH)).fetchall()


def prepare(seat_factory, now, *, edge_history=None):
    """Take a bounded snapshot. The current loss gate's pending losses go first."""
    receipt = dict(state='unknown', pending=None, selected=0, sent=0, recorded=0, missing=0, results=[])
    try:
        seat = seat_factory()
        if seat is None or paper.book_id(seat) != BOOK:
            return None, [], dict(receipt, reason='paper_identity_unavailable')
        path = paper.path_of(seat, 'ledger_db')
        if path is None:
            return None, [], dict(receipt, reason='ledger_config_unknown')
        with closing(paper.ro(path)) as conn, conn:
            conn.execute('BEGIN')
            rows = _pending(conn, now)
    except (OSError, sqlite3.Error):
        return None, [], dict(receipt, reason='ledger_unreadable')
    plans = _entry_plans(seat, rows)
    facts = []
    for row in rows:
        order_id = row['order_id']
        spend, proceeds, fees = row['spend_usd'], row['exit_usd'], row['fees_usd']
        net = proceeds - spend - fees
        proof = _object(row['proof'])
        exit_proof = {key: _text(proof.get(key), 96) for key in ('state', 'source', 'rail', 'unpriced_reason')
                      if isinstance(proof.get(key), str)}
        for key in ('exit_at', 'price_usd', 'liquidity_usd'):
            if _finite(proof.get(key)):
                exit_proof[key] = proof[key]
        plan = plans.get(order_id, {})
        fact = dict(order_id=order_id, network=_text(row['network_id'], 32),
                    mint=_text(row['mint'], 160), pool=_text(row['pool'], 160),
                    filled_at=row['filled_at'], closed_at=row['closed_at'], spend_usd=spend,
                    exit_usd=proceeds, fees_usd=fees, net_usd=net, exit_reason=_text(row['exit_reason'], 96),
                    exit_fill_kind=_text(row['exit_fill_kind'], 96), exit_proof=exit_proof or None,
                    entry_thesis=_text(plan.get('thesis'), 240), entry_disproof=_text(plan.get('disproof'), 160))
        if len(json.dumps([*facts, fact], ensure_ascii=False, separators=(',', ':')).encode()) > MAX_FACT_BYTES:
            break
        facts.append(fact)
    if edge_history is not None:
        for fact in facts:
            history = edge_history(fact['order_id'], fact['filled_at'])
            if not history['review_count']:
                continue
            lost, acted = history['first_lost_at'], history['exit_requested_at']
            delay = round(acted - lost, 1) if lost is not None and acted is not None and acted >= lost else None
            fact['edge_history'] = dict(history, first_exit_after_loss_s=delay)
            if len(json.dumps(facts, ensure_ascii=False, separators=(',', ':')).encode()) > MAX_FACT_BYTES:
                fact.pop('edge_history')
    return seat, facts, dict(receipt, state='known', pending=rows[0]['pending'] if rows else 0,
                             selected=len(facts), missing=len(facts))


def parse(value, requested_ids):
    """Accept feedback for supplied IDs only, independently of the normal verdict."""
    reviews = {}
    for row in value[:2 * MAX_BATCH] if isinstance(value, list) else ():
        if not isinstance(row, dict):
            continue
        order_id, cause, change = row.get('order_id'), row.get('cause'), row.get('change')
        if (type(order_id) is str and order_id in requested_ids and order_id not in reviews
                and all(type(text) is str and text.strip() and len(text.strip()) <= 600 for text in (cause, change))):
            answer = (cause.strip(), change.strip())
            if tuple(_text(text, 600) for text in answer) == answer:
                reviews[order_id] = answer
    return reviews


def record(seat, facts, replies):
    """Revalidate each close through the authenticated, first-write-wins paper tool."""
    results = []
    for row in facts:
        order_id = row['order_id']
        if order_id not in replies:
            continue
        try:
            reply = paper.order_review(seat, order_id, *replies[order_id], expected_closed_at=row['closed_at'])
            response = json.loads(reply['content'][0]['text'])
            state, reason = response['state'], response.get('reason')
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError):
            state, reason = 'unknown', 'order_review_unavailable'
        results.append(dict(order_id=order_id, state=state, reason=reason))
    return dict(sent=len(facts), results=results, missing=len(facts) - len(results),
                recorded=sum(row['state'] == 'recorded' for row in results))
