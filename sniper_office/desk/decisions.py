"""Coin-desk decisions for the floor, read-only: every order decision keyed by ticket_id (sealed refusals, queued requests and their ledger outcome),
and the recent J7 copy signals joined to them by ticket. No nonce or preimage leaves here: a refusal shows its reason only, which the seat already saw.
Each source that is missing or unreadable reads unknown with its reason; nothing here raises to the page."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

LIMIT = 200


def _ro(path):
    if not path or not Path(path).is_file():
        raise FileNotFoundError(path)
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)


def _sealed(path, limit):
    """{ticket_id: row} from refused seals; ('absent'|'known'|'unknown', limited)."""
    if not path or not Path(path).is_file():
        return {}, 'absent', False
    try:
        with closing(_ro(path)) as conn:
            raw = conn.execute('SELECT preimage FROM seals ORDER BY seq DESC LIMIT ?', (limit + 1,)).fetchall()
    except sqlite3.Error:
        return {}, 'unknown', False
    out = {}
    for (pre,) in raw[:limit]:
        try:
            body = json.loads(pre)
        except (TypeError, ValueError):
            continue
        req = body.get('request') if isinstance(body, dict) else None
        if not isinstance(req, dict) or body.get('verdict') != 'refused' or not isinstance(req.get('ticket_id'), str):
            continue
        out.setdefault(req['ticket_id'], dict(ticket_id=req['ticket_id'], at=float(req['at']) if isinstance(req.get('at'), (int, float)) else None, decision='refused',
                                              reason=str(body.get('outcome_reason') or '')[:200] or None, order_state=None, sealed=True, actor_id=req.get('actor_id')))
    return out, 'known', len(raw) > limit


def _requested(office_db, ledgers, limit):
    """{ticket_id: row} from queued order requests with the ledger's order state or terminal outcome."""
    try:
        with closing(_ro(office_db)) as conn:
            raw = conn.execute("SELECT request_id,actor_id,at,ticket_id,detail_json FROM desk_paper_requests WHERE kind='order' AND ticket_id IS NOT NULL ORDER BY at DESC LIMIT ?", (limit + 1,)).fetchall()
    except (OSError, sqlite3.Error):
        return {}, 'unknown', False
    states, ledger_state = {}, 'known'
    ids = [r[0] for r in raw[:limit]]
    for path in ledgers:
        try:
            with closing(_ro(path)) as conn:
                for i in range(0, len(ids), 500):
                    part = ids[i:i + 500]
                    marks = ','.join('?' * len(part))
                    for rid, state in conn.execute('SELECT order_id,state FROM orders WHERE order_id IN (%s)' % marks, part):
                        states[rid] = (state, None)
                    for rid, outcome, reason in conn.execute('SELECT request_id,outcome,reason FROM request_outcomes WHERE request_id IN (%s)' % marks, part):
                        states.setdefault(rid, (outcome, reason))
        except (OSError, sqlite3.Error):
            ledger_state = 'unknown'
    out = {}
    for rid, actor, at, ticket, detail in raw[:limit]:
        try:
            sealed = isinstance(json.loads(detail or '{}').get('seal'), dict)
        except (TypeError, ValueError, AttributeError):
            sealed = False
        state, reason = states.get(rid, ('pending' if ledger_state == 'known' else None, None))
        out.setdefault(ticket, dict(ticket_id=ticket, at=at, decision='ordered', reason=reason, order_state=state, sealed=sealed, actor_id=actor))
    return out, 'known' if ledger_state == 'known' or not ledgers else 'partial', len(raw) > limit


def page(*, office_db, ledgers, seals_path, j7_db, now, roles=None, limit=LIMIT):
    roles = roles or {}
    sealed, seal_state, cut1 = _sealed(seals_path, limit)
    asked, ask_state, cut2 = _requested(office_db, ledgers, limit)
    merged = dict(asked, **sealed)       # a sealed refusal wins: it never became a request
    rows = sorted(merged.values(), key=lambda r: r['at'] or 0, reverse=True)[:limit]
    for r in rows:
        r['seat'] = roles.get(r.pop('actor_id'), None)
    state = 'known' if seal_state in ('known', 'absent') and ask_state == 'known' else 'partial' if rows else 'unknown'
    decisions = dict(state=state, rows=rows, limited=cut1 or cut2, sources=dict(seals=seal_state, requests=ask_state))
    try:
        with closing(_ro(j7_db)) as conn:
            sig = conn.execute("SELECT signal_id,ticket_id,handle,trader_id,side,usd,symbol,token,chain,trade_at,recv_at FROM j7_signals WHERE side='buy' ORDER BY recv_at DESC LIMIT ?", (limit + 1,)).fetchall()
        copy = dict(state='known', limited=len(sig) > limit, rows=[dict(signal_id=s, ticket_id=t, handle=h, trader_id=u, side=sd, usd=usd, symbol=sym, token=tok, chain=ch, trade_at=ta, recv_at=ra,
                                                                          age_s=round(now - (ta or ra)) if (ta or ra) else None,
                                                                          decision=merged[t]['decision'] if t in merged else None, reason=merged[t]['reason'] if t in merged else None,
                                                                          order_state=merged[t]['order_state'] if t in merged else None)
                                                                     for s, t, h, u, sd, usd, sym, tok, ch, ta, ra in sig[:limit]])
    except (OSError, sqlite3.Error) as exc:
        copy = dict(state='unknown', reason='j7_unavailable:' + type(exc).__name__, rows=[], limited=False)
    return dict(as_of=now, decisions=decisions, copy=copy)
