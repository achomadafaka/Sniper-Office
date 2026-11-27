"""Shrink-only paper sizing from the settled omo-1 ledger."""
from decimal import Decimal, ROUND_DOWN
import json

from .feed import finite

BOOK = 'omo-1'
CLIP_CAP_USD = 25
SAMPLE_LIMIT = 60
SCAN_LIMIT = 600
CONFIDENCE_SAMPLES = 12
VERSION = 'omo_closed_ledger_v1'
UNAVAILABLE = 'omo_sizing_unavailable'
PROOF_BYTES = 16 * 1024
PROOF_NUMBERS = ('as_of', 'base_clip_usd', 'clip_cap_usd', 'derived_clip_usd', 'applied_clip_usd',
                 'fee_bps', 'daily_loss_limit_usd', 'realized_today_usd', 'daily_loss_remaining_usd',
                 'sample_n', 'skipped_invalid', 'wins', 'flats', 'losses', 'win_rate', 'avg_win_pct',
                 'avg_loss_pct', 'expectancy_pct', 'factor')


def _valid_order_id(value):
    return isinstance(value, str) and value.isascii() and value.isprintable() and 1 <= len(value) <= 128


def _sample(conn, now):
    rows = conn.execute('''SELECT order_id,filled_at,closed_at,spend_usd,exit_usd,costs_usd
                           FROM orders WHERE book_id=? AND state='closed' AND voided_at IS NULL AND closed_at<=?
                           ORDER BY closed_at DESC,order_id DESC LIMIT ?''', (BOOK, now, SCAN_LIMIT + 1))
    sample = []
    examined = 0
    for examined, (order_id, filled, closed, spend, gross, costs) in enumerate(rows, start=1):
        if examined > SCAN_LIMIT:
            return None  # The unexamined history may contain usable closes.
        if not _valid_order_id(order_id) or not all(finite(v) for v in (filled, closed, spend, gross, costs)):
            continue
        if not 0 <= filled <= closed or spend <= 0 or gross < 0 or costs < 0:
            continue
        base, proceeds, fees = (Decimal(str(v)) for v in (spend, gross, costs))
        pnl = (proceeds - base - fees) * 100 / base
        if pnl.is_finite() and finite(float(pnl)):
            sample.append((order_id, pnl))
            if len(sample) == SAMPLE_LIMIT:
                break
    return sample, examined - len(sample)


def realized_today(conn, now):
    # Use the existing signed-cashflow basis. An incomplete settlement cannot establish loss capacity.
    realized, closes, complete = conn.execute('''
        SELECT SUM(net), COUNT(*), SUM(complete) FROM (
            SELECT SUM(c.usd) AS net,
                SUM(CASE WHEN c.kind='entry' AND c.usd<0 THEN 1 ELSE 0 END)=1 AND
                SUM(CASE WHEN c.kind='exit' AND c.usd>=0 THEN 1 ELSE 0 END)=1 AND
                COUNT(c.id)=SUM(CASE WHEN typeof(c.usd) IN ('integer','real')
                                      AND ABS(c.usd)<=1.7976931348623157e308 THEN 1 ELSE 0 END) AS complete
            FROM orders o LEFT JOIN cashflows c ON c.order_id=o.order_id AND c.at<=?
            WHERE o.book_id=? AND o.state='closed' AND o.voided_at IS NULL AND o.closed_at BETWEEN ? AND ?
            GROUP BY o.order_id
        )''', (now, BOOK, now - now % 86400, now)).fetchone()
    if not closes:
        return 0.
    return realized if complete == closes and finite(realized) else None


def sizing(conn, now, *, configured, daily_loss, fee_bps):
    """Return a deterministic, cent-rounded clip and proof, or a defer reason."""
    if not all(finite(v) for v in (configured, daily_loss, fee_bps)):
        return None, UNAVAILABLE
    if configured <= 0 or daily_loss <= 0 or not 0 <= fee_bps <= 10_000:
        return None, UNAVAILABLE
    realized = realized_today(conn, now)
    if realized is None:
        return None, UNAVAILABLE
    if realized <= -daily_loss:
        return None, 'daily_loss_halted'
    history = _sample(conn, now)
    if history is None:
        return None, UNAVAILABLE
    sample, skipped = history
    wins = [pct for _, pct in sample if pct > 0]
    nonwins = [pct for _, pct in sample if pct <= 0]  # The source calibration includes flats in the loss mean.
    n = len(sample)
    expectancy = sum(pct for _, pct in sample) / n if n else Decimal(0)
    # Vendor learn.server.ts discounts negative expectancy until 12 observed closes. Never boost the clip.
    confidence = Decimal(min(n, CONFIDENCE_SAMPLES)) / CONFIDENCE_SAMPLES
    factor = 1 + max(Decimal('-0.4'), min(Decimal(0), expectancy / 25)) * confidence
    base, daily_cap, fee_rate = (Decimal(str(v)) for v in (configured, daily_loss, fee_bps))
    cap = min(base, Decimal(CLIP_CAP_USD))
    remaining = max(Decimal(0), daily_cap + min(Decimal(0), Decimal(str(realized))))
    derived = base * factor
    after_fee = remaining / (1 + fee_rate / 10_000)
    applied = min(cap, derived, after_fee).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    if applied <= 0:
        return None, 'omo_daily_loss_capacity' if after_fee < Decimal('0.01') else UNAVAILABLE
    flats = nonwins.count(0)
    proof = dict(version=VERSION, as_of=now, base_clip_usd=configured, clip_cap_usd=float(cap),
                 derived_clip_usd=float(derived), applied_clip_usd=float(applied), fee_bps=fee_bps,
                 daily_loss_limit_usd=daily_loss, realized_today_usd=realized, daily_loss_remaining_usd=float(remaining),
                 factor=float(factor), sample_order_ids=[order_id for order_id, _ in sample],
                 sample_n=n, skipped_invalid=skipped, wins=len(wins), flats=flats,
                 losses=len(nonwins) - flats, win_rate=len(wins) / n if n else 0.,
                 avg_win_pct=float(sum(wins) / len(wins)) if wins else 0.,
                 avg_loss_pct=float(sum(nonwins) / len(nonwins)) if nonwins else 0., expectancy_pct=float(expectancy))
    return proof, None


def proof_sizing(raw):
    """Expose the bounded sizing proof without changing whether a fill receipt is readable."""
    if not isinstance(raw, bytes) or len(raw) > PROOF_BYTES:
        return None
    try:
        proof = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        return None
    sizing = proof.get('sizing') if isinstance(proof, dict) else None
    if not isinstance(sizing, dict) or sizing.get('version') != VERSION:
        return None
    sample = sizing.get('sample_order_ids')
    if not isinstance(sample, list) or len(sample) > SAMPLE_LIMIT or not all(_valid_order_id(i) for i in sample):
        return None
    if type(sizing.get('sample_n')) is not int or sizing['sample_n'] != len(sample):
        return None
    numbers = {field: sizing[field] for field in PROOF_NUMBERS if field in sizing}
    try:
        if not all(finite(value) for value in numbers.values()):
            return None
    except OverflowError:
        return None
    return dict(version=VERSION, sample_order_ids=sample, **numbers)
