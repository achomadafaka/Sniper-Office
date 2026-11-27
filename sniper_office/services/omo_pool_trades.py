"""Bounded GeckoTerminal pool-trade evidence for Omo's required candidates."""
from datetime import datetime
import math
from threading import Event, Lock, Thread
from urllib.parse import quote

from ..desk import chains as CH, gt_shared as GS, market
from ..desk.feed import num

WINDOW_S = 3600
WAIT_S = 35.   # one shared pacing budget per cycle, including a 30 s provider cooldown
SOURCE = 'geckoterminal:pool_trades'
FIELD = 'pool_trades_60m'
BAD_ROW = 'trades_unreadable'
WRONG_TOKEN = 'trades_token_mismatch'


def _stamp(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _trade(row, mint):
    attrs = row.get('attributes') if isinstance(row, dict) else None
    if not isinstance(attrs, dict):
        return None, BAD_ROW
    sent, received = attrs.get('from_token_address'), attrs.get('to_token_address')
    if not CH.valid_address(sent) or not CH.valid_address(received) or CH.same_address(sent, received):
        return None, BAD_ROW
    bought, sold = CH.same_address(received, mint), CH.same_address(sent, mint)
    if not (bought or sold):
        return None, WRONG_TOKEN
    ident = row.get('id')
    stamp = _stamp(attrs.get('block_timestamp'))
    volume = attrs.get('volume_in_usd')
    if type(volume) not in (str, float, int) or (type(volume) is str and len(volume) > 80):
        return None, BAD_ROW
    try:
        usd = num(volume)
    except OverflowError:
        return None, BAD_ROW
    if not isinstance(ident, str) or not ident or len(ident) > 256 or stamp is None or usd is None or usd <= 0:
        return None, BAD_ROW
    return (ident, 'buy' if bought else 'sell', stamp, usd), None


def _summarize(rows, mint, now):
    seen, sample = set(), []
    unbound_n, bad_n, reaches_start = 0, 0, False
    start = now - WINDOW_S
    for raw in rows[:market.TRADE_CAP]:
        trade, why = _trade(raw, mint)
        if why == WRONG_TOKEN:
            unbound_n += 1
            continue
        if trade is None:
            bad_n += 1
            continue
        ident, side, at, usd = trade
        if at > now:
            bad_n += 1
            continue
        if ident in seen:
            continue
        seen.add(ident)
        reaches_start |= at < start
        if start <= at:
            sample.append((side, usd, at))
    if rows and not seen:
        return None, WRONG_TOKEN if unbound_n and not bad_n else BAD_ROW
    capped = len(rows) > market.TRADE_CAP or (len(rows) == market.TRADE_CAP and not reaches_start)
    reason = ('trade_list_capped_within_window' if capped else
              'trades_rows_unreadable' if bad_n else 'trades_rows_unbound' if unbound_n else None)
    sizes = {name: {'buy': [], 'sell': []} for name in ('retail', 'mid', 'whale')}
    sides = {'buy': [], 'sell': []}
    for side, usd, at in sample:
        name = 'retail' if usd < 100 else 'mid' if usd <= 1000 else 'whale'
        sizes[name][side].append(usd)
        sides[side].append((usd, at))
    try:
        totals = {name: {side: math.fsum(values) for side, values in groups.items()}
                  for name, groups in sizes.items()}
    except OverflowError:
        return None, 'trades_volume_unreadable'
    buckets = {name: {f'{side}_{key}': value for side, values in groups.items()
                      for key, value in (('n', len(values)), ('usd', round(totals[name][side], 2)))}
               for name, groups in sizes.items()}
    whale = totals['whale']
    return dict(window_s=WINDOW_S, listed_n=min(len(rows), market.TRADE_CAP), trades_n=len(sample),
                sample_limited=bool(reason), capped=capped, buckets=buckets,
                largest_buys=[dict(usd=round(usd, 2), age_s=round(now - at))
                              for usd, at in sorted(sides['buy'], reverse=True)[:3]],
                largest_sells=[dict(usd=round(usd, 2), age_s=round(now - at))
                               for usd, at in sorted(sides['sell'], reverse=True)[:3]],
                net_whale_usd=round(whale['buy'] - whale['sell'], 2)), reason


def read(network, pool, mint, now, *, get, cache_path=None, per_pool=None, wait_s=0., clock=None, stop=None,
         priority=GS.REQUIRED_TAPE):
    """Return one exact-pool tape snapshot under GeckoTerminal's shared pace."""
    unavailable = dict(source=SOURCE, state='unavailable')
    if not CH.valid_chain(network) or (chain := CH.gecko_network(network)) is None:
        return dict(unavailable, reason='trades_not_available_on_chain')
    if not (isinstance(pool, str) and market._addr_ok(network, pool)
            and isinstance(mint, str) and market._addr_ok(network, mint)):
        return dict(unavailable, reason='bad_pool_or_mint')
    pool = pool.lower() if CH.EVM_ADDRESS.fullmatch(pool) else pool
    url = f'https://api.geckoterminal.com/api/v2/networks/{chain}/pools/{quote(pool, safe="")}/trades'
    if per_pool is None or url not in per_pool:
        snapshot = GS.read(url, get, now=now, path=cache_path, wait_s=wait_s, clock=clock, stop=stop, priority=priority)
        if per_pool is not None:
            per_pool[url] = snapshot
    else:
        snapshot = per_pool[url]
    if clock is not None:
        now = clock()
    doc, reason, fetched_at, cached = snapshot
    rows = doc.get('data') if isinstance(doc, dict) else None
    if not isinstance(rows, list) or fetched_at is None or not 0 <= now - fetched_at:
        return dict(unavailable, reason=reason or BAD_ROW)
    tape, sample_reason = _summarize(rows, mint, now)
    if tape is None:
        return dict(unavailable, reason=sample_reason)
    age = now - fetched_at
    if cached and age > 0:
        tape.update(sample_limited=True, missing_tail_s=age)
        sample_reason = sample_reason or 'cached_window_missing_tail'
    return dict(tape, source=SOURCE, state='cached' if cached else 'fresh',
                fetched_at=fetched_at, age_s=round(age), reason=reason or sample_reason)


def _required(candidates):
    return [(i, row['network'], row.get('pool'), row['mint']) for i, row in enumerate(candidates)
            if row.get('required_verdict')]


def _read_batch(required, get, clock, *, stop=None):
    per_pool = {}
    deadline = clock() + WAIT_S
    for index, network, pool, mint in required:
        if stop is not None and stop.is_set():
            return
        now = clock()
        yield index, read(network, pool, mint, now, get=get, per_pool=per_pool,
                          wait_s=max(0., deadline - now), clock=clock, stop=stop)


def collect(candidates, get, clock):
    """Attach one observation per required pool, including a shared failure if it could not be read."""
    for index, tape in _read_batch(_required(candidates), get, clock):
        row = candidates[index]
        market_fields = row.get('market')
        if not isinstance(market_fields, dict):
            market_fields = row['market'] = {}
        market_fields[FIELD] = tape


class TapeRead:
    """Collect required tape alongside other evidence and freeze the result without joining the worker."""

    def __init__(self, candidates, get, clock):
        self._results = [None] * len(candidates)
        self._stop = Event()
        self._lock = Lock()
        required = _required(candidates)
        if required:
            Thread(target=self._run, args=(required, get, clock), name='omo-pool-tape', daemon=True).start()

    def _run(self, required, get, clock):
        def safe_get(url):
            try:
                doc, reason = get(url)
                return doc, reason
            except Exception:
                return None, 'trades_read_failed'

        for index, tape in _read_batch(required, safe_get, clock, stop=self._stop):
            with self._lock:
                if self._stop.is_set():
                    return
                self._results[index] = tape

    def finish(self):
        """Cancel pending slots and snapshot tapes in the original candidate order."""
        self._stop.set()
        with self._lock:
            return self._results.copy()
