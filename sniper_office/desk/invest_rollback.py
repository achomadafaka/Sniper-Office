"""Check the filler target before publishing or starting it for an Investor ledger."""

import argparse
import ast
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import subprocess


FILLER_FLOOR_SHA = 'e8637b67b7c707505adaafff405f05da2421a0dc'
FILLER_PATH = 'sniper_office/desk/filler.py'


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, timeout=5)


def _configured_filler(repo, target):
    listing = _git(repo, 'ls-tree', '--name-only', target, '--', FILLER_PATH)
    if listing.returncode != 0:
        raise ValueError('git_ancestry_unavailable')
    if not listing.stdout.strip():
        return None
    contents = _git(repo, 'show', f'{target}:{FILLER_PATH}')
    if contents.returncode != 0:
        raise ValueError('filler_target_unreadable')
    return contents.stdout


def _supports_scoped_zero(source):
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError):
        return False
    named = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    pol, filler = named.get('pol_of'), named.get('Filler')
    if not isinstance(pol, ast.FunctionDef) or not isinstance(filler, ast.ClassDef):
        return False
    methods = {node.name: node for node in filler.body if isinstance(node, ast.FunctionDef)}
    entry, due = methods.get('fill_entry'), methods.get('write_off_if_due')
    if entry is None or due is None or 'book_id' not in {arg.arg for arg in pol.args.kwonlyargs}:
        return False
    book = any(isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == '_INVEST_BOOK'
                   for target in node.targets) and isinstance(node.value, ast.Constant) and node.value.value == 'omo-invest'
               for node in tree.body)
    freeze = 'v == 0 and book_id == _INVEST_BOOK' in ast.unparse(pol)
    selected = any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'pol_of'
                   and any(arg.arg == 'book_id' and ast.unparse(arg.value) == 'book' for arg in call.keywords)
                   for call in ast.walk(entry))
    skip = any(isinstance(node, ast.If) and ast.unparse(node.test) == "row['book_id'] == _INVEST_BOOK"
               and any(isinstance(value, ast.Return) and isinstance(value.value, ast.Constant)
                       and value.value.value == 'unpriced' for value in node.body)
               for node in ast.walk(due))
    return book and freeze and selected and skip


def _open_orders(ledger):
    with closing(sqlite3.connect(Path(ledger).resolve().as_uri() + '?mode=ro', uri=True, timeout=2.)) as conn:
        return conn.execute("SELECT count(*) FROM orders WHERE book_id='omo-invest' AND state='open'").fetchone()[0]


def check(repo, target, ledger=None, *, floor=None, package_filler=None, allow_other_projects=False):
    floor = FILLER_FLOOR_SHA if floor is None else floor
    if not all(isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{40}', sha) for sha in (floor, target)):
        return dict(state='blocked', reason='git_ancestry_unavailable')
    try:
        tracked = _configured_filler(repo, target)
        if tracked is None and allow_other_projects and ledger is None and not (Path(repo) / FILLER_PATH).is_file():
            return dict(state='allowed', reason='no_filler_in_project_tree')
        ancestry = _git(repo, 'merge-base', '--is-ancestor', floor, target).returncode
    except ValueError as exc:
        return dict(state='blocked', reason=str(exc))
    except (OSError, subprocess.TimeoutExpired):
        ancestry = None
    if ancestry not in (0, 1):
        return dict(state='blocked', reason='git_ancestry_unavailable')
    if package_filler is not None:
        try:
            if tracked is None or Path(package_filler).read_bytes() != tracked:
                return dict(state='blocked', reason='filler_source_checkout_mismatch')
        except OSError:
            return dict(state='blocked', reason='filler_source_unreadable')
    count = None
    if ledger is not None:
        try:
            count = _open_orders(ledger)
        except (OSError, sqlite3.Error, ValueError):
            return dict(state='blocked', reason='ledger_unreadable')
    if ancestry == 0 and _supports_scoped_zero(tracked):
        return dict(state='allowed', reason='filler_has_frozen_writeoff_support')
    if count is None:
        return dict(state='blocked', reason='filler_ledger_required')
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
