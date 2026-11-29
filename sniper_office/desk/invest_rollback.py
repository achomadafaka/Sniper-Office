"""Preflight for publishing a filler that may reopen the live Investor ledger.

The installed user unit supplies the absolute paper_filler.json path, even
from a detached checkout. `filler_config_unavailable` means the unit or its
config could not be verified. `filler_ledger_mismatch` means the supplied
ledger differs from the installed setting.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile


FILLER_FLOOR_SHA = 'e8637b67b7c707505adaafff405f05da2421a0dc'
FILLER_PATH = 'sniper_office/desk/filler.py'
_FILLER_MODULE = 'sniper_office.desk.filler'
_SHA = re.compile(r'[0-9a-f]{40}\Z')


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


_PROBE = '''
import json
from pathlib import Path
import sqlite3
import sys

expected = Path(sys.argv[1])
sys.path.insert(0, str(expected.parents[2]))
from sniper_office.desk import filler

if Path(filler.__file__).resolve() != expected:
    raise RuntimeError('wrong module')


class Engine:
    def __init__(self, ledger):
        self.ledger = ledger
        self.closes = []

    def close_order(self, row, at, reason, proof, value, peak, *, kind):
        self.closes.append((row['book_id'], reason, kind, proof['unpriced_writeoff_s']))
        return 'closed:' + reason


def entry_policies(ledger, policy, books):
    ledger.executescript(filler.SCHEMA)
    entry = object.__new__(filler.Filler)
    entry.ledger = ledger
    entry.books = {book: book for book in books}
    entry.policies = {book: dict(policy, clip_usd=100.) for book in books}
    entry.quote = lambda *_: {'state': 'known', 'price_usd': 1., 'liquidity_usd': 100000., 'source': 'fixture'}
    for book in books:
        ledger.execute("INSERT INTO capital_flows(book_id,at,kind,usd,note) VALUES(?,0,'initial',1000,'fixture')", (book,))
        request = dict(request_id=book, actor_id=book, kind='order', epoch_id='fixture', detail_json='{}',
                       network_id='solana', mint='fixture-mint', pool='fixture-pool', at=1000.)
        assert filler.Filler.fill_entry(entry, request, 1000., 1000., {}) == 'filled'
    policies = dict(ledger.execute('SELECT book_id,policy_json FROM orders'))
    return [json.loads(policies[book]) for book in books]


def check_policies(investor, ordinary, default):
    assert investor['unpriced_writeoff_s'] == 0
    assert 'unpriced_writeoff_s' not in investor['defaulted']
    assert ordinary['unpriced_writeoff_s'] == default and default > 0
    assert 'unpriced_writeoff_s' in ordinary['defaulted']


def supports(ledger):
    zero = {'max_hold_s': 0, 'unpriced_writeoff_s': 0}
    investor, other = 'omo-invest', 'ordinary-paper'
    investor_policy = filler.pol_of(zero, {}, book_id=investor)
    ordinary_policy = filler.pol_of(zero, {}, book_id=other)
    default = filler.DEFAULTS['unpriced_writeoff_s']
    check_policies(investor_policy, ordinary_policy, default)
    frozen_investor, frozen_other = entry_policies(ledger, zero, (investor, other))
    check_policies(frozen_investor, frozen_other, default)
    engine = Engine(ledger)
    due = filler.Filler.write_off_if_due
    def invoke(book, policy, elapsed):
        row = {'order_id': 'fixture', 'book_id': book, 'filled_at': 1000., 'peak_value_usd': 100.}
        return due(engine, row, policy, 1000. + elapsed, 1000. + elapsed, 'fixture_unpriced')
    assert invoke(investor, frozen_investor, default * 2) == 'unpriced'
    frozen_zero = dict(frozen_other, unpriced_writeoff_s=0)
    assert invoke(other, frozen_zero, default - 1) == 'unpriced'
    assert engine.closes == []
    assert invoke(other, frozen_zero, default) == 'closed:written_off_unpriced'
    assert engine.closes == [(other, 'written_off_unpriced', 'write_off', default)]


try:
    with sqlite3.connect(':memory:', isolation_level=None) as ledger:
        supports(ledger)
except (AssertionError, AttributeError, KeyError, TypeError):
    print('unsupported')
else:
    print('supported')
'''


def _supports_scoped_zero(filler):
    try:
        path = Path(filler).absolute()
        _plain_file(path)
        result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', _PROBE, str(path)],
                                cwd=path.parents[2], env={'LC_ALL': 'C.UTF-8'}, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, IndexError) as exc:
        raise ValueError('filler_probe_unavailable') from exc
    if result.returncode or result.stdout not in ('supported\n', 'unsupported\n'):
        raise ValueError('filler_probe_unavailable')
    return result.stdout == 'supported\n'


def _target_support(repo, target):
    from ..seat_publish import refused

    with tempfile.TemporaryDirectory(prefix='office-filler-check-') as scratch, tempfile.TemporaryFile() as raw:
        try:
            subprocess.run(['git', '-C', str(repo), 'archive', '--format=tar', target, '--', 'sniper_office'],
                           stdout=raw, stderr=subprocess.PIPE, check=True, timeout=5)
            raw.seek(0)
            with tarfile.open(fileobj=raw) as archive:
                archive.extractall(scratch, filter='data')
        except (OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
            raise ValueError('filler_target_unreadable') from exc
        if refused(Path(scratch) / 'sniper_office'):
            raise ValueError('filler_target_unreadable')
        return _supports_scoped_zero(Path(scratch) / FILLER_PATH)


def _plain_file(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError('noncanonical_path')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('not_regular_file')
    return info.st_dev, info.st_ino


def _installed_config():
    try:
        result = subprocess.run(['systemctl', '--user', 'show', 'office-paper-filler.service', '--property=ExecStart', '--value'],
                                capture_output=True, text=True, check=True, timeout=5)
        lines = re.findall(r'\bargv\[\]=\s*([^;]+)\s*;', result.stdout)
        if len(lines) != 1:
            raise ValueError('invalid_unit')
        args = shlex.split(lines[0])
        executable = Path(args[0])
        if (args[1:3] != ['-m', _FILLER_MODULE] or not executable.is_absolute()
                or not re.fullmatch(r'python(?:[0-9]+(?:\.[0-9]+)?)?', executable.name)):
            raise ValueError('invalid_unit')
        options = args[3:]
        if len(options) == 2 and options[0] == '--config':
            config = Path(options[1])
        elif len(options) == 1 and options[0].startswith('--config='):
            config = Path(options[0].removeprefix('--config='))
        else:
            raise ValueError('invalid_unit')
        if config.name != 'paper_filler.json':
            raise ValueError('invalid_config_path')
        before = _plain_file(config)
        document = json.loads(config.read_text())
        if _plain_file(config) != before:
            raise ValueError('changed_config')
        ledger = Path(document['ledger_db'])
        books = document['books']
        if (not ledger.is_absolute() or not isinstance(books, list)
                or any(not isinstance(book, dict) or not isinstance(book.get('book_id'), str) or not book['book_id'] for book in books)):
            raise ValueError('invalid_config')
        return ledger, any(book['book_id'] == 'omo-invest' for book in books)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError, KeyError, IndexError) as exc:
        raise ValueError('filler_config_unavailable') from exc


def _ledger_state(supplied):
    configured, investor_configured = _installed_config()
    if Path(supplied) != configured:
        raise ValueError('filler_ledger_mismatch')
    try:
        before = _plain_file(configured)
        with closing(sqlite3.connect(configured.as_uri() + '?mode=ro', uri=True, timeout=2.)) as conn:
            count = conn.execute("SELECT count(*) FROM orders WHERE book_id='omo-invest' AND state='open'").fetchone()[0]
        if _plain_file(configured) != before:
            raise ValueError('changed_ledger')
        return count, investor_configured
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        raise ValueError('ledger_unreadable') from exc


def check(repo, target, ledger=None, *, floor=None, package_filler=None, allow_other_projects=False):
    floor = FILLER_FLOOR_SHA if floor is None else floor
    ancestry, tracked = None, None
    try:
        if repo is not None:
            if not all(isinstance(sha, str) and _SHA.fullmatch(sha) for sha in (floor, target)):
                raise ValueError('git_ancestry_unavailable')
            tracked = _configured_filler(repo, target)
            if tracked is not None:
                ancestry = _git(repo, 'merge-base', '--is-ancestor', floor, target).returncode
                if ancestry not in (0, 1):
                    raise ValueError('git_ancestry_unavailable')
            elif not allow_other_projects or (Path(repo) / FILLER_PATH).exists():
                raise ValueError('filler_source_checkout_mismatch')
    except (OSError, subprocess.SubprocessError):
        return dict(state='blocked', reason='git_ancestry_unavailable')
    except ValueError as exc:
        return dict(state='blocked', reason=str(exc))
    try:
        if package_filler is None and tracked is not None:
            supported = _target_support(repo, target)
        else:
            path = Path(package_filler) if package_filler is not None else Path(__file__).with_name('filler.py')
            if tracked is not None:
                try:
                    if tracked != path.read_bytes():
                        raise ValueError('filler_source_checkout_mismatch')
                except OSError as exc:
                    raise ValueError('filler_source_unreadable') from exc
            supported = _supports_scoped_zero(path)
        count, configured = _ledger_state(ledger) if ledger is not None else (None, None)
    except ValueError as exc:
        return dict(state='blocked', reason=str(exc))
    if supported and ancestry != 1:
        return dict(state='allowed', reason='filler_has_frozen_writeoff_support')
    if count is None:
        return dict(state='blocked', reason='filler_ledger_required')
    if count:
        return dict(state='blocked', reason='filler_below_floor_with_open_investor_orders', open_investor_orders=count)
    if configured:
        return dict(state='blocked', reason='filler_below_floor_with_configured_investor_book')
    return dict(state='allowed', reason='ledger_has_no_open_investor_orders', open_investor_orders=0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--sha', required=True)
    parser.add_argument('--ledger', type=Path, required=True, help='exact ledger configured for the installed filler')
    args = parser.parse_args(argv)
    result = check(args.repo, args.sha, args.ledger)
    print(json.dumps(result))
    return 0 if result['state'] == 'allowed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
