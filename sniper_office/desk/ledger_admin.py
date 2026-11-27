"""Operator CLI for scoped Office paper orders and ledger corrections."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import sqlite3
import time
from types import SimpleNamespace
import uuid

from .ledger_voids import void_closed_order


def _enter(args, *, clock):
    from . import chains as CH, paper as P, rugrails
    from .candidate_tickets import TicketWriter

    if (not all(CH.EVM_ADDRESS.fullmatch(value) for value in (args.mint, args.pool))
            or CH.same_address(args.mint, args.pool)):
        raise ValueError('operator_override_requires_exact_evm_addresses')
    mint, pool = args.mint.lower(), args.pool.lower()
    audit = dict(kind=args.override, operator=pwd.getpwuid(os.geteuid()).pw_name,
                 reason=args.reason.strip(), note=args.operator_note.strip(), at=clock(),
                 book=args.book, network=args.network, mint=mint, pool=pool)
    if not rugrails.valid_sell_override(audit, book=args.book, network=args.network, mint=mint, pool=pool):
        raise ValueError('invalid_sell_probe_override')

    pipeline = json.loads(args.config.read_text())
    if not isinstance(pipeline, dict) or not isinstance(pipeline.get('paper_seat_config'), str):
        raise ValueError('invalid_omo_pipeline_config')
    networks = pipeline.get('networks')
    if networks and (not isinstance(networks, list) or args.network not in networks):
        raise ValueError('network_not_enabled')
    cfg = json.loads(Path(pipeline['paper_seat_config']).read_text())
    if (not isinstance(cfg, dict) or cfg.get('role') != 'omo' or cfg.get('ledger_epoch') != args.book
            or not all(isinstance(cfg.get(key), str) and cfg[key] for key in ('actor', 'office_db', 'desk_db'))):
        raise ValueError('invalid_omo_pipeline_identity')

    now = P._now(SimpleNamespace(cfg=cfg, clock=lambda: audit['at']))
    policy = P.policy_of(SimpleNamespace(cfg=cfg)) or {}
    if (now is None or not P.omo_active(policy, now) or policy['omo'].get('gate') is not True
            or not isinstance(policy.get('rug_rails'), dict)):
        raise ValueError('pipeline_policy_inactive')
    with closing(P.ro(cfg['office_db'])) as conn:
        if not conn.execute("SELECT 1 FROM office_v2_roster WHERE actor_id=? AND role='omo' AND sealed=0",
                            (cfg['actor'],)).fetchone():
            raise ValueError('pipeline_seat_not_omo')

    ticket, verdict, why = TicketWriter(cfg, clock=clock).ticket_for_pair(
        args.network, mint, pool, 'omo_screen', now, operator_override=audit)
    if verdict != 'PASS' or not ticket:
        return dict(state='refused', reason=why or 'hard_filter_did_not_pass', ticket_id=ticket, operator_override=audit)
    receipt = P.host_order(cfg, cfg['actor'], ticket, dict(thesis=audit['reason']),
                           'operator-' + uuid.uuid4().hex, clock=clock, operator_override=audit)
    return dict(receipt, ticket_id=ticket, operator_override=audit)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    enter = commands.add_parser('enter', help='Queue one exact paper entry through the active Omo protocol')
    enter.add_argument('--config', type=Path, required=True, help='Omo pipeline JSON configuration')
    enter.add_argument('--book', choices=('omo-1',), required=True)
    enter.add_argument('--network', choices=('bsc',), required=True)
    enter.add_argument('--mint', required=True)
    enter.add_argument('--pool', required=True, help='Exact EVM pool address')
    enter.add_argument('--override', choices=('sell_probe_unknown',), required=True)
    enter.add_argument('--reason', required=True)
    enter.add_argument('--operator-note', required=True)
    void = commands.add_parser('void')
    void.add_argument('--ledger', type=Path, default=Path('run/data/ledger.db'))
    void.add_argument('--book', required=True)
    void.add_argument('--order', required=True)
    void.add_argument('--reason', required=True)
    args = parser.parse_args(argv)
    if args.command == 'enter':
        try:
            receipt = _enter(args, clock=time.time)
        except ValueError as exc:
            parser.error(str(exc))
        except (OSError, sqlite3.Error, KeyError):
            parser.error('operator_entry_unavailable')
        print(json.dumps(receipt))
        return 0 if receipt.get('state') == 'queued' else 1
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
    raise SystemExit(main())
