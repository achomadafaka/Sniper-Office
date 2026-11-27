"""Operator CLI for voiding a closed Office paper order."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import sqlite3
import time

from .ledger_voids import void_closed_order


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    void = parser.add_subparsers(dest='command', required=True).add_parser('void')
    void.add_argument('--ledger', type=Path, default=Path('run/data/ledger.db'))
    void.add_argument('--book', required=True)
    void.add_argument('--order', required=True)
    void.add_argument('--reason', required=True)
    args = parser.parse_args(argv)
    try:
        uri = args.ledger.resolve().as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)) as conn:
            receipt = void_closed_order(conn, book=args.book, order=args.order, reason=args.reason,
                                        operator=pwd.getpwuid(os.geteuid()).pw_name, now=time.time())
    except ValueError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error):
        parser.error('ledger_unavailable')
    print(json.dumps(receipt))


if __name__ == '__main__':
    main()
