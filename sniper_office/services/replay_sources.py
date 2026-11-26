"""Allowlisted, bounded read-only projections of original research archives."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import time

from .replay_history import reader


@dataclass(frozen=True)
class Source:
    filename: str
    query: str
    coordinates: str


SOURCES = {
    "squeeze_marks": Source(
        "hl_squeeze_tape.db",
        "SELECT ts_ms,mark_px,mid_px,oracle_px,premium,funding,open_interest,impact_bid,impact_ask "
        "FROM hl_squeeze_marks WHERE coin=? AND ts_ms>=? AND ts_ms<? ORDER BY ts_ms LIMIT 61",
        "milliseconds",
    ),
    "runner_path": Source(
        "runner_signals.db",
        "SELECT ts,price,mcap_usd FROM runner_tracks WHERE signal_id=? AND ts>=? AND ts<? "
        "ORDER BY ts LIMIT 61",
        "seconds",
    ),
    "pool_tape": Source(
        "memecoin_ticks.db",
        "SELECT observed_at,block_no,tx_sig,log_index,amount0,amount1,tick,liquidity,sqrt_price_x96 "
        "FROM pool_ticks WHERE chain_id=? AND pool=? AND kind='swap' "
        "AND observed_at>=? AND observed_at<? ORDER BY observed_at LIMIT 61",
        "iso",
    ),
    "signal_tape": Source(
        "research_signal_windows.db",
        "SELECT block_no,observed_at,tx_sig,log_index,kind,amount0,amount1,liquidity,sqrt_price_x96 "
        "FROM ticks WHERE chain_id=? AND pool=? AND block_no>=? AND block_no<? ORDER BY block_no LIMIT 61",
        "block",
    ),
    **{
        name: Source(
            filename,
            "SELECT slot,tx_index,block_time,signature,delta,decimals,kind,own_sol_lamports "
            "FROM ticks WHERE mint=? AND slot>=? AND slot<? ORDER BY slot,tx_index LIMIT 61",
            "slot",
        ) for name, filename in (
            ("signal_path", "research_price_path_1s.db"),
            ("signal_window_path", "research_signal_windows_solana.db"),
        )
    },
}


def fetch(root, dataset, instrument, start, end):
    spec = SOURCES.get(dataset)
    if not spec or not isinstance(instrument, str) or not 0 < len(instrument) <= 150:
        raise ValueError("unknown archive or invalid instrument")
    if not 0 <= start < end:
        raise ValueError("invalid archive range")
    args = [instrument]
    if spec.coordinates in ("iso", "block"):
        args = instrument.split(":", 1)
        if len(args) != 2 or not all(args):
            raise ValueError("expected chain:pool")
    if spec.coordinates == "milliseconds":
        start, end = start * 1000, end * 1000
    if spec.coordinates == "iso":
        start, end = [datetime.fromtimestamp(x, timezone.utc).isoformat() for x in (start, end)]
    deadline = time.monotonic() + 0.5
    with closing(reader(Path(root) / spec.filename)) as db:
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        cursor = db.execute(spec.query, (*args, start, end))
        columns = [col[0] for col in cursor.description]
        rows = cursor.fetchall()
    return dict(source=spec.filename, columns=columns, rows=rows[:60], truncated=len(rows) > 60,
                evidence="observations; windowed archives may have incomplete coverage")
