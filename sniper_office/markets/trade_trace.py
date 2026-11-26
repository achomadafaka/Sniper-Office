"""Read-only entry and trigger provenance for paper fills on the Office floor."""
from contextlib import ExitStack, closing
import json
import re
import sqlite3

from .common import ro


def _object(value):
    return value if isinstance(value, dict) else {}


def _decode(value):
    try:
        return _object(json.loads(value))
    except (TypeError, ValueError, RecursionError):
        return {}


def _text(value):
    return ' '.join(value.split())[:2000] if isinstance(value, str) else None


def _number(value):
    return value if type(value) in (int, float) and abs(value) <= 1e100 else None


def _one(conn, sql, args):
    if conn is not None:
        try:
            return conn.execute(sql, args).fetchone()
        except sqlite3.Error:
            pass
    return None


def _entry(office, order):
    network, mint, pool = (order.get(key) for key in ('network_id', 'mint', 'pool'))
    epoch, oid, at = (order.get(key) for key in ('epoch_id', 'order_id', 'requested_at'))
    select = """SELECT ticket_id,reason,detail_json FROM desk_paper_requests
                WHERE kind='order' AND network_id=? AND mint=? AND (pool IS ? OR (pool IS NULL AND ticket_id LIKE 'j7:%'))"""
    if epoch is not None:
        select += ' AND epoch_id=?'
    identity = (network, mint, pool) + ((epoch,) if epoch is not None else ())
    exact = _one(office, select + ' AND request_id=?', (*identity, oid))
    if exact is None:
        exact = _one(office, select + ' AND order_id=? ORDER BY request_id LIMIT 1', (*identity, oid))
    if exact is not None:
        return exact
    # Old rows without the saved request ID still need the same ledger epoch, pool and request cut.
    if epoch is not None and at is not None:
        return _one(office, select + ' AND at=? AND order_id IS NULL ORDER BY request_id LIMIT 1', (*identity, at))
    return None


def _pool_share(market, checks):
    base = _number(_object(market.get('reserves')).get('base'))
    supply = _object(checks.get('token_safety'))
    decimals, atomic = supply.get('decimals'), str(supply.get('supply_atomic', ''))
    if base is None or type(decimals) is not int or not 0 <= decimals <= 30 or not re.fullmatch(r'[0-9]{1,40}', atomic):
        return None
    total = int(atomic) / 10 ** decimals
    return round(100 * base / total, 4) if total > 0 and 0 <= base <= total else None


def _trigger(desk, j7, ticket_id, order):
    if not ticket_id:
        return None
    if ticket_id.startswith('j7:'):
        signal = _one(j7, 'SELECT signal_id,handle,side,usd FROM j7_signals WHERE ticket_id=? AND chain=? AND token=?',
                      (ticket_id, order.get('network_id'), order.get('mint')))
        if signal is not None:
            return dict(kind='j7', ticket_id=ticket_id, signal_id=signal[0], handle=_text(signal[1]),
                        side=_text(signal[2]), usd=_number(signal[3]))
        return dict(kind='unknown', ticket_id=ticket_id)

    row = _one(desk, """SELECT inputs_json FROM desk_tickets
                        WHERE ticket_id=? AND network_id=? AND mint=? AND pool IS ? AND stage='hard_filter' AND verdict='PASS'
                        ORDER BY id DESC LIMIT 1""",
               (ticket_id, order.get('network_id'), order.get('mint'), order.get('pool')))
    if row is None:
        return dict(kind='unknown', ticket_id=ticket_id)
    evidence = _object(_decode(row[0]).get('evidence'))
    market, checks = _object(evidence.get('market')), _object(evidence.get('checks'))
    flow = _object(checks.get('flow'))
    reserve = _number(_object(checks.get('liquidity')).get('quote_sol'))
    age = _number(market.get('pair_age_s'))
    if age is None:
        age = _number(_object(checks.get('chart')).get('age_s'))
    trigger = dict(kind='ticket', ticket_id=ticket_id, reserve_sol=reserve, share_pct=_pool_share(market, checks),
                   buys=_number(flow.get('buys_m5')), sells=_number(flow.get('sells_m5')), age_s=age)
    if order.get('network_id') == 'bsc':
        reserves = _object(market.get('reserves'))
        if str(reserves.get('quote_token', '')).lower() == '0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c':
            trigger['reserve_bnb'] = _number(reserves.get('quote'))
        trigger['share_pct'] = _number(_object(checks.get('holders')).get('pool_share_pct'))
    return trigger


def enrich_orders(rows, office_path, ticket_path, j7_path):
    """Extend the bounded order rows in place. Unavailable sources leave the order intact."""
    def reader(stack, path):
        if path is not None:
            try:
                return stack.enter_context(closing(ro(path)))
            except (OSError, sqlite3.Error):
                pass
        return None

    with ExitStack() as stack:
        office, desk, j7 = (reader(stack, path) for path in (office_path, ticket_path, j7_path))
        for order in rows:
            network, mint = order.get('network_id'), order.get('mint')
            if order.get('state') not in ('open', 'closed') or not isinstance(network, str) or not isinstance(mint, str):
                continue
            url = None
            if re.fullmatch(r'[a-z][a-z0-9-]{0,39}', network) and re.fullmatch(r'[A-Za-z0-9]{1,128}', mint):
                url = f'https://fomo.family/tokens/{network}/{mint}'
            request = _entry(office, order)
            ticket, reason, detail = request if request is not None else (None, order.get('reason'), None)
            detail = _decode(detail)
            plan, rails = _object(detail.get('plan')), _object(detail.get('rails'))
            order['trace'] = dict(url=url, reason=_text(reason), thesis=_text(plan.get('thesis')),
                                  disproof=_text(plan.get('disproof')), exit_plan=_text(plan.get('exit_plan')),
                                  sl_pct=_number(rails.get('sl_pct')), tp_pct=_number(rails.get('tp_pct')),
                                  trigger=_trigger(desk, j7, ticket, order))
            if network == 'bsc' and url is not None:
                pool = order.get('pool')
                pair = pool if isinstance(pool, str) and re.fullmatch(r'0x[0-9a-fA-F]{40}', pool) else mint
                if re.fullmatch(r'0x[0-9a-fA-F]{40}', pair):
                    order['trace']['dexscreener_url'] = f'https://dexscreener.com/bsc/{pair}'
