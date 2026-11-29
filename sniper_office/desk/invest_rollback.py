"""Check the filler target before publishing or starting it for an Investor ledger."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import subprocess


FILLER_FLOOR_SHA = 'e8637b67b7c707505adaafff405f05da2421a0dc'


def check(repo, target, ledger, *, floor=FILLER_FLOOR_SHA):
    if not all(isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{40}', sha) for sha in (floor, target)):
        return dict(state='blocked', reason='git_ancestry_unavailable')
    try:
        ancestry = subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', floor, target],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode
    except (OSError, subprocess.TimeoutExpired):
        ancestry = None
    if ancestry == 0:
        return dict(state='allowed', reason='filler_has_frozen_writeoff_support')
    if ancestry != 1:
        return dict(state='blocked', reason='git_ancestry_unavailable')
    try:
        with closing(sqlite3.connect(Path(ledger).resolve().as_uri() + '?mode=ro', uri=True, timeout=2.)) as conn:
            count = conn.execute("SELECT count(*) FROM orders WHERE book_id='omo-invest' AND state='open'").fetchone()[0]
    except (OSError, sqlite3.Error):
        return dict(state='blocked', reason='ledger_unreadable')
    if count:
        return dict(state='blocked', reason='filler_below_floor_with_open_investor_orders', open_investor_orders=count)
    return dict(state='allowed', reason='ledger_has_no_open_investor_orders', open_investor_orders=0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--sha', required=True)
    parser.add_argument('--ledger', type=Path, required=True, help='exact ledger the candidate filler will open')
    args = parser.parse_args(argv)
    result = check(args.repo, args.sha, args.ledger)
    print(json.dumps(result))
    return 0 if result['state'] == 'allowed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
