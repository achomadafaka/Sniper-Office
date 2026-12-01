#!/usr/bin/env python3
"""Inventory and contract-check the tools exposed to the Investor Omo seat.

This deliberately checks registration and authorization contracts only. It never
calls a provider, mutates a book, writes a thesis, or writes the Brain.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sniper_office import plugins, seat_tools  # noqa: E402


def inventory(config_path):
    cfg = json.loads(Path(config_path).read_text())
    host = plugins.load(cfg)
    grouped = {
        name: tool for name, tool in host.tools.items()
        if tool.group is None or tool.group in set(cfg.get('tool_groups', ()))
    }
    builtins = {
        name: dict(description=desc, properties=props, required=required, group=None)
        for name, (desc, props, required) in seat_tools.TOOLS.items()
    }
    rows = []
    for name in sorted(set(builtins) | set(grouped)):
        tool = grouped.get(name)
        if tool is None:
            item = builtins[name]
        else:
            item = dict(description=tool.description, properties=tool.properties,
                        required=tool.required, group=tool.group)
        issues = []
        if not isinstance(item['description'], str) or not item['description'].strip():
            issues.append('description_missing')
        if not isinstance(item['properties'], dict):
            issues.append('properties_invalid')
        if not isinstance(item['required'], list):
            issues.append('required_invalid')
        elif any(key not in item['properties'] for key in item['required']):
            issues.append('required_property_missing')
        if tool is not None and not callable(tool.handler):
            issues.append('handler_missing')
        rows.append(dict(name=name, group=item['group'] or 'builtin',
                         required=item['required'], properties=sorted(item['properties']),
                         description=item['description'], status='registered' if not issues else 'invalid',
                         issues=issues))
    return dict(seat=cfg.get('role'), config=str(config_path), tool_groups=cfg.get('tool_groups', []),
                counts={
                    'total': len(rows),
                    'registered': sum(row['status'] == 'registered' for row in rows),
                    'invalid': sum(row['status'] == 'invalid' for row in rows),
                    'by_group': {group: sum(row['group'] == group for row in rows)
                                 for group in sorted({row['group'] for row in rows})},
                }, tools=rows)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default=str(ROOT / 'run/config/seat_omo_investor.json'))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    report = inventory(args.config)
    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2))
    else:
        print('%s: %d tools (%d registered, %d invalid)' %
              (report['seat'], report['counts']['total'], report['counts']['registered'], report['counts']['invalid']))
        for group, count in report['counts']['by_group'].items():
            print('  %-10s %d' % (group, count))
    return 0 if report['counts']['invalid'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
