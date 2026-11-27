"""Read the Office J7 listener's local follow-list snapshots and event counts."""

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time

from .j7 import FOLLOW_KINDS, Roster


DEFAULT_MAX_AGE_S = 86400
DEFAULT_SINCE_HOURS = 24


def _membership(roster, snapshots):
    exact, handle_only, absent, unknown = {}, {}, [], []
    ids, handles, remote_only = {}, {}, set()
    accounts = {snap['account'] for snap in snapshots}
    complete = set()
    missing_handles = False
    for snap in snapshots:
        account, kind = snap['account'], snap['kind']
        if snap['state'] != 'complete':
            continue
        complete.add((account, kind))
        for uid, handle in snap['identities'].items():
            source = {'account': account, 'kind': kind}
            ids.setdefault(uid, []).append(source)
            handle = handle.lower() if handle else None
            if handle:
                handles.setdefault(handle, []).append(dict(source, id=uid))
            else:
                missing_handles = True
            if (uid not in roster.by_id and handle not in roster.by_handle
                    and (handle or not roster.by_handle)):
                remote_only.add(uid)
    ready = {kind: bool(accounts) and all((account, kind) in complete for account in accounts) for kind in FOLLOW_KINDS}
    for uid in sorted(roster.by_id):
        kind = 'pump' if uid.startswith('pump:') else 'fomo'
        if uid in ids:
            exact[uid] = ids[uid]
        else:
            (absent if ready[kind] else unknown).append(uid)
    for handle in sorted(roster.by_handle):
        label = f'handle:{handle}'
        if handle in handles:
            handle_only[label] = handles[handle]
        else:
            (absent if all(ready.values()) and not missing_handles else unknown).append(label)
    return dict(exact=exact, handle_only=handle_only, absent=sorted(absent), unknown=sorted(unknown),
                remote_only=sorted(remote_only))


def _snapshots(db, now, max_age_s):
    rows = db.execute('SELECT * FROM j7_roster_snapshot ORDER BY account,kind')
    result = []
    for row in rows:
        snap = dict(row)
        identities = snap.pop('identities_json')
        snap['identities'] = json.loads(identities) if identities else {}
        snap['missing_handles'] = sum(not handle for handle in snap['identities'].values()) if identities else None
        at = snap['received_at']
        snap['age_s'] = now - at if at is not None else None
        if snap['state'] == 'complete' and not 0 <= snap['age_s'] <= max_age_s:
            snap['state'] = 'stale'
        result.append(snap)
    return result


def _events(db, since, now):
    first = db.execute('SELECT MIN(recv_at) FROM j7_signals WHERE recv_at<=?', (now,)).fetchone()[0]
    last = db.execute('SELECT MAX(recv_at) FROM j7_signals WHERE recv_at<=?', (now,)).fetchone()[0]
    rows = [dict(row) for row in db.execute('SELECT chain,side,COUNT(*) AS count FROM j7_signals WHERE recv_at BETWEEN ? AND ? '
                                          'GROUP BY chain,side ORDER BY chain,side', (since, now))]
    return dict(since=since, through=now, first_stored_at=first, last_stored_at=last,
                events=sum(row['count'] for row in rows), by_chain_side=rows)


def _active_counts(db, roster, signals, snapshots):
    columns = {row[1] for row in db.execute('PRAGMA table_info(j7_signals)')}
    if not {'trader_id', 'handle'} <= columns:
        return dict(distinct_traders=None, configured_traders=None, verified_tracked_traders=None)
    active = list(db.execute('SELECT DISTINCT trader_id,handle FROM j7_signals WHERE recv_at BETWEEN ? AND ?',
                             (signals['since'], signals['through'])))
    ids = {uid for uid, _ in active}
    confirmed = {uid for snap in snapshots if snap['state'] == 'complete' for uid in snap['identities']}
    configured = set()
    for uid, handle in active:
        member = roster.find(dict(trader_id=uid, handle=handle))
        if member:
            configured.add(member.get('id') or 'handle:' + member['handle'].lower())
    return dict(distinct_traders=len(ids), configured_traders=len(configured), verified_tracked_traders=len(ids & confirmed))


def report(cfg, *, now, max_age_s=DEFAULT_MAX_AGE_S, since_hours=DEFAULT_SINCE_HOURS, diff=False):
    roster = Roster(cfg.get('traders_file'), cfg.get('traders'))
    state, snapshots, tracking, signals = 'database_unavailable', [], None, None
    try:
        with closing(sqlite3.connect(Path(cfg['j7_db']).resolve().as_uri() + '?mode=ro', uri=True, timeout=1.)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            state = 'not_collected'
            if 'j7_signals' in tables:
                signals = _events(db, now - since_hours * 3600, now)
            if {'j7_roster_snapshot', 'j7_roster_tracking'} <= tables:
                snapshots = _snapshots(db, now, max_age_s)
                data = db.execute('SELECT since,through,last_event_at,counts_json FROM j7_roster_tracking').fetchone()
                if data is not None:
                    tracking = dict(data)
                    tracking['counts'] = json.loads(tracking.pop('counts_json'))
                    state = 'collected'
            if signals is not None:
                signals.update(_active_counts(db, roster, signals, snapshots))
    except sqlite3.Error:
        state, snapshots, tracking, signals = 'database_unavailable', [], None, None
    differences = _membership(roster, snapshots)
    for snap in snapshots:
        del snap['identities']
    result = dict(state=state, as_of=now, max_list_age_s=max_age_s,
                  configured=len(roster.by_id) + len(roster.by_handle), lists=snapshots, tracking=tracking, signals=signals,
                  membership={key: len(differences[key]) for key in ('exact', 'handle_only', 'absent', 'unknown')},
                  remote_only_count=len(differences['remote_only']))
    if diff:
        result['diff'] = differences
    return result


def _positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError('must be a finite positive number')
    return number


def main(argv=None, *, clock=time.time):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True, help='Office J7 listener JSON config')
    parser.add_argument('--max-age-s', type=_positive, default=DEFAULT_MAX_AGE_S, help='maximum follow-list age')
    parser.add_argument('--since-hours', type=_positive, default=DEFAULT_SINCE_HOURS, help='lookback for stored signals')
    parser.add_argument('--diff', action='store_true', help='include IDs for operator review')
    args = parser.parse_args(argv)
    try:
        cfg = json.loads(args.config.read_text())
        result = report(cfg, now=clock(), max_age_s=args.max_age_s, since_hours=args.since_hours, diff=args.diff)
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        parser.exit(2, f'J7 audit could not read its configuration or local data: {type(exc).__name__}\n')
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result['state'] != 'database_unavailable' else 1


if __name__ == '__main__':
    raise SystemExit(main())
