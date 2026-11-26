"""Audit decision-time coverage for a historical Solana paper comparison."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import time

from .replay_history import reader


def audit(db):
    """Count only lookbacks certified by continuous slots and a dated prior swap."""
    coverage = defaultdict(list)
    for mint, lo, hi in db.execute("SELECT mint,lo,hi FROM coverage ORDER BY mint,lo,hi"):
        spans = coverage[mint]
        if spans and lo <= spans[-1][1] + 1:
            spans[-1][1] = max(hi, spans[-1][1])
        else:
            spans.append([lo, hi])

    counts = Counter(signals=0, continuous_at_anchor=0, observed_one_hour_forward=0)
    horizons = (("one_hour", 3600), ("twenty_four_hours", 86400))
    certified = Counter()
    mints = defaultdict(set)
    anchors = db.execute(
        "SELECT mint,s_slot,first_decided_at FROM signals "
        "WHERE status='read' AND truncated=0 AND s_slot IS NOT NULL"
    )
    for mint, slot, stamp in anchors:
        counts["signals"] += 1
        span = next(((lo, hi) for lo, hi in coverage[mint] if lo <= slot <= hi), None)
        if span is None:
            continue
        counts["continuous_at_anchor"] += 1
        lo, hi = span
        at = datetime.fromisoformat(stamp).timestamp()
        first = db.execute(
            "SELECT block_time FROM pool_swaps WHERE mint=? AND slot>=? AND slot<? "
            "AND block_time IS NOT NULL ORDER BY slot LIMIT 1",
            (mint, lo, slot),
        ).fetchone()
        for label, seconds in horizons:
            if first and first[0] <= at - seconds:
                certified[label] += 1
                mints[label].add(mint)
        last = db.execute(
            "SELECT block_time FROM pool_swaps WHERE mint=? AND slot>? AND slot<=? "
            "AND block_time IS NOT NULL ORDER BY slot DESC LIMIT 1",
            (mint, slot, hi),
        ).fetchone()
        if last and last[0] >= at + 3600:
            counts["observed_one_hour_forward"] += 1
    return {
        **counts,
        **{label: {"signals": certified[label], "distinct_mints": len(mints[label])}
           for label, _ in horizons},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="read-only signal-window database")
    args = parser.parse_args()
    with closing(reader(args.archive)) as db:
        deadline = time.monotonic() + 20
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        print(json.dumps(audit(db), sort_keys=True))


if __name__ == "__main__":
    main()
