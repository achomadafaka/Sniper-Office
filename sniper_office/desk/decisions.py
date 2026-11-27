"""Coin-desk decisions for the floor, read-only: every order decision keyed by ticket_id (sealed refusals, queued requests and their ledger outcome),
and the recent J7 copy signals joined to them by ticket. No nonce or preimage leaves here: a refusal shows its reason only, which the seat already saw.
Each source that is missing or unreadable reads unknown with its reason; nothing here raises to the page."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from . import chains as CH
from ..ledger_voids import void_fields
from .seals import readonly

LIMIT = 200


def _ro(path):
    if not path or not Path(path).is_file():
        raise FileNotFoundError(path)
    return readonly(path)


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
                fields = void_fields(conn, alias='')
                for i in range(0, len(ids), 500):
                    part = ids[i:i + 500]
                    marks = ','.join('?' * len(part))
                    for rid, state, voided_at, void_reason, voided_by in conn.execute(
                            f'SELECT order_id,state,{fields} FROM orders WHERE order_id IN ({marks})', part):
                        if voided_at is not None:
                            states[rid] = ('voided', None, dict(voided_at=voided_at, void_reason=void_reason, voided_by=voided_by))
                        else:
                            states[rid] = (state, None, {})
                    for rid, outcome, reason in conn.execute('SELECT request_id,outcome,reason FROM request_outcomes WHERE request_id IN (%s)' % marks, part):
                        states.setdefault(rid, (outcome, reason, {}))
        except (OSError, sqlite3.Error):
            ledger_state = 'unknown'
    out = {}
    for rid, actor, at, ticket, detail in raw[:limit]:
        try:
            sealed = isinstance(json.loads(detail or '{}').get('seal'), dict)
        except (TypeError, ValueError, AttributeError):
            sealed = False
        state, reason, void = states.get(rid, ('pending' if ledgers and ledger_state == 'known' else None, None, {}))   # no ledger read: unknown, not pending
        out.setdefault(ticket, dict(ticket_id=ticket, at=at, decision='ordered', reason=reason, order_state=state, sealed=sealed, actor_id=actor, **void))
    return out, 'known' if ledger_state == 'known' or not ledgers else 'partial', len(raw) > limit


def _tickets(desk_db, merged, now, limit):
    """Newest scanner tickets with the numbers the rug rails read, a public chart link and this desk's decision on them."""
    from . import rugrails as RR
    try:
        with closing(_ro(desk_db)) as conn:
            raw = conn.execute('SELECT ticket_id,network_id,mint,pool,verdict,reason,ts,inputs_json FROM desk_tickets ORDER BY id DESC LIMIT ?', (limit + 1,)).fetchall()
    except (OSError, sqlite3.Error) as exc:
        return dict(state='unknown', reason='desk_unavailable:' + type(exc).__name__, rows=[], limited=False)
    rows = []
    for tid, net, mint, pool, verdict, reason, ts, inputs in raw[:limit]:
        try:
            ev = (json.loads(inputs or '{}') or {}).get('evidence') or {}
        except (TypeError, ValueError):
            ev = {}
        n = RR.rug_numbers(ev, None, now) if isinstance(ev, dict) else {}
        holders = ((ev.get('checks') or {}).get('holders') or {}) if isinstance(ev, dict) else {}
        try:
            at = datetime.fromisoformat(ts).timestamp()
        except (TypeError, ValueError):
            at = None
        d = merged.get(tid) or {}
        rows.append(dict(ticket_id=tid, network_id=net, mint=mint, pool=pool, verdict=verdict, reason=reason, at=at,
                         liquidity_usd=n.get('liquidity_usd'), pool_share_pct=round(n['pool_share_pct'], 2) if n.get('pool_share_pct') is not None else None,
                         holder_count=int(n['holders']) if n.get('holders') is not None else None, holder_count_at=holders.get('fetched_at') if n.get('holders') is not None and isinstance(holders.get('fetched_at'), (int, float)) else None,
                         link=CH.fomo_url(net, mint) or ('https://dexscreener.com/%s/%s' % (net, pool or mint) if net and (pool or mint) else None),
                         decision=d.get('decision'), decision_reason=d.get('reason'), order_state=d.get('order_state')))
    return dict(state='known', rows=rows, limited=len(raw) > limit)


def _tiers(conn, tickets):
    out = {}
    for i in range(0, len(tickets), 500):
        part = tickets[i:i + 500]
        for tid, inputs in conn.execute('SELECT ticket_id,inputs_json FROM desk_tickets WHERE ticket_id IN (%s)' % ','.join('?' * len(part)), part):
            try:
                out[tid] = ((json.loads(inputs) or {}).get('evidence') or {}).get('trader', {}).get('tier')
            except (TypeError, ValueError, AttributeError):
                pass
    return out


def page(*, office_db, ledgers, seals_path, j7_db, now, roles=None, limit=LIMIT, desk_db=None):
    roles = roles or {}
    sealed, seal_state, cut1 = _sealed(seals_path, limit)
    asked, ask_state, cut2 = _requested(office_db, ledgers, limit)
    merged = dict(asked, **sealed)       # a sealed refusal wins: it never became a request
    by_signal = {}
    try:
        from . import skips
        with closing(_ro(office_db)) as conn:
            for actor, at, tid, sid, kind, why in skips.rows(conn, limit):   # a recorded skip shows only where no order or refusal exists
                row = dict(ticket_id=tid, signal_id=sid, at=at, decision='skipped' if kind == 'skip' else 'watching', reason=why, order_state=None, sealed=False, actor_id=actor)
                if tid and tid not in merged:
                    merged[tid] = row
                elif sid and not tid:
                    by_signal.setdefault(sid, row)
    except (OSError, sqlite3.Error):
        pass
    rows = sorted(merged.values(), key=lambda r: r['at'] or 0, reverse=True)[:limit]
    for r in rows:
        r['seat'] = roles.get(r.pop('actor_id'), None)
    state = 'known' if seal_state in ('known', 'absent') and ask_state == 'known' else 'partial' if rows else 'unknown'
    decisions = dict(state=state, rows=rows, limited=cut1 or cut2, sources=dict(seals=seal_state, requests=ask_state))
    try:
        with closing(_ro(j7_db)) as conn:
            sig = conn.execute("SELECT signal_id,ticket_id,handle,trader_id,side,usd,symbol,token,chain,trade_at,recv_at FROM j7_signals WHERE side='buy' ORDER BY recv_at DESC LIMIT ?", (limit + 1,)).fetchall()
            tiers = _tiers(conn, [x[1] for x in sig[:limit] if x[1]])
        copy = dict(state='known', limited=len(sig) > limit, rows=[dict(signal_id=s, ticket_id=t, handle=h, trader_id=u, side=sd, usd=usd, symbol=sym, token=tok, chain=ch, trade_at=ta, recv_at=ra,
                                                                          age_s=round(now - (ta or ra)) if (ta or ra) else None,
                                                                          tier=tiers.get(t),
                                                                          decision=merged[t]['decision'] if t in merged else by_signal[s]['decision'] if s in by_signal else None,
                                                                          reason=merged[t]['reason'] if t in merged else by_signal[s]['reason'] if s in by_signal else None,
                                                                          seat=merged[t].get('seat') if t in merged else roles.get(by_signal[s]['actor_id']) if s in by_signal else None,
                                                                          order_state=merged[t]['order_state'] if t in merged else None)
                                                                     for s, t, h, u, sd, usd, sym, tok, ch, ta, ra in sig[:limit]])
    except (OSError, sqlite3.Error) as exc:
        copy = dict(state='unknown', reason='j7_unavailable:' + type(exc).__name__, rows=[], limited=False)
    tickets = _tickets(desk_db, merged, now, limit) if desk_db else dict(state='unknown', reason='desk_db_not_configured', rows=[], limited=False)
    return dict(as_of=now, decisions=decisions, copy=copy, tickets=tickets)
