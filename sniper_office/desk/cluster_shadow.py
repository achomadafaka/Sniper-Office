"""Evaluate Solana cluster proofs in shadow on separately captured wallet books."""

import argparse
from collections import Counter
import json
from pathlib import Path
from threading import Event
import time
from types import SimpleNamespace

from . import cluster_funders, cluster_watch, rugcheck

MAX_SECONDS = 20
MAX_LOOKUPS = 64
SCANNER_TOP_LIMIT = (25, 100)
RATE_LIMIT_REASONS = frozenset({'rate_limited', 'provider_rate_limited', 'provider_quota_exhausted',
                                'provider_backoff', 'quota_suspected'})
KILLS = frozenset({'cluster_share_high', 'cluster_top_funder_high'})


def assess(wallets, *, rpc, cache_path, max_pages, max_transactions, deadline_s, known, max_lookups=MAX_LOOKUPS, rpc_stats=None):
    """Return a decision and counts. Only positive wallet proofs can contribute to a decision."""
    started_at = time.time()
    start = time.monotonic()
    errors = Counter()
    trace_counts = Counter()
    rate_limited = Event()
    lookups = 0

    def counted(method, params):
        nonlocal lookups
        if lookups >= max_lookups:
            errors['cluster_rpc_budget'] += 1
            return None, 'cluster_rpc_budget'
        lookups += 1
        result, why = rpc(method, params)
        if why:
            errors[why] += 1
        if why in RATE_LIMIT_REASONS:
            rate_limited.set()
            return None, 'rate_limited'
        return result, why

    def trace(wallet, pause):
        def stop():
            return pause() or time.monotonic() - start >= deadline_s

        trace_counts['owners'] += 1
        doc = cluster_funders.trace(SimpleNamespace(rpc=counted), wallet, cache_path=cache_path,
                                    should_stop=stop, max_pages=max_pages, max_transactions=max_transactions)
        trace_counts['cache_hits'] += doc['cache_hit']
        if rate_limited.is_set():
            raise rugcheck.ClusterQuota('rate_limited')
        if doc['status'] == 'resolved':
            return doc['funder'], 'resolved'
        return None, doc['reason']

    allowed, reason, metrics = rugcheck.decide_cluster(
        wallets.items(), trace_fn=trace, known=known, workers=1, deadline_s=deadline_s,
        top_funder_limit=SCANNER_TOP_LIMIT, top_funder_strict=True,
    )
    return dict(state='pass' if allowed else 'kill' if reason in KILLS else 'unknown', reason=reason,
                metrics=metrics, lookups=lookups, cache_hits=trace_counts['cache_hits'], traced=trace_counts['owners'],
                wire_calls=None if rpc_stats is None else rpc_stats.get('wire_calls', 0),
                rpc_cache_hits=None if rpc_stats is None else rpc_stats.get('rpc_cache_hits', 0),
                started_at=started_at, ended_at=time.time(), latency_s=round(time.monotonic() - start, 3),
                errors=dict(errors), rate_limited=rate_limited.is_set())


def _bounded(maximum):
    def parse(value):
        value = int(value)
        if not 1 <= value <= maximum:
            raise argparse.ArgumentTypeError(f'expected 1–{maximum}')
        return value
    return parse


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True, help='JSONL rows with row_id and wallets {address: atomic balance}')
    parser.add_argument('--cache', type=Path, required=True, help='isolated shadow SQLite cache path')
    parser.add_argument('--max-pages', type=_bounded(cluster_funders.DEFAULT_PAGES), default=cluster_funders.DEFAULT_PAGES)
    parser.add_argument('--max-transactions', type=_bounded(cluster_funders.DEFAULT_TRANSACTIONS), default=cluster_funders.DEFAULT_TRANSACTIONS)
    parser.add_argument('--deadline-s', type=_bounded(MAX_SECONDS), default=MAX_SECONDS)
    parser.add_argument('--max-lookups', type=_bounded(MAX_LOOKUPS), default=MAX_LOOKUPS)
    args = parser.parse_args(argv)
    known = rugcheck.known_funders()
    with args.input.open() as source:
        for line in source:
            record = json.loads(line)
            wallets = record.get('wallets')
            identity = record.get('row_id')
            if not isinstance(wallets, dict) or not wallets:
                print(json.dumps(dict(row_id=identity, state='not_measured', reason='wallet_book_unavailable')), flush=True)
                continue
            if any(rugcheck._decode(wallet) is None or type(balance) is not int or balance <= 0
                   for wallet, balance in wallets.items()):
                print(json.dumps(dict(row_id=identity, state='not_measured', reason='wallet_book_invalid')), flush=True)
                continue
            rpc_stats = {}
            rpc = cluster_watch.public_reader(args.cache, budget=args.max_lookups, deadline_s=args.deadline_s - .25,
                                              stats=rpc_stats)
            result = assess(wallets, rpc=rpc, cache_path=args.cache, max_pages=args.max_pages,
                            max_transactions=args.max_transactions, deadline_s=args.deadline_s, known=known,
                            max_lookups=args.max_lookups, rpc_stats=rpc_stats)
            print(json.dumps(dict(row_id=identity, **result)), flush=True)
            if result['rate_limited']:
                return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
