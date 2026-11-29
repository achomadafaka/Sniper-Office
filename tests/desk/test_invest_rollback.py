from contextlib import nullcontext
import json
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys

import pytest

from sniper_office import seat_host, seat_publish as P
from sniper_office.desk import invest_rollback as R


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                                    '-c', 'user.email=fixture@example.test', '-c', 'user.name=Fixture', *args],
                                   text=True, stderr=subprocess.DEVNULL).strip()


def put_orders(path, *rows):
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE orders(book_id TEXT, state TEXT)')
        conn.executemany('INSERT INTO orders VALUES(?,?)', rows)


class Publication:
    def __init__(self, tmp_path, monkeypatch):
        package = Path(P.__file__).parent
        self.repo = tmp_path / 'target'
        self.bridge = tmp_path / 'bridge'
        self.source = tmp_path / 'loaded' / R.FILLER_PATH
        shutil.copytree(package, self.source.parents[1], ignore=shutil.ignore_patterns('__pycache__'))
        self.bridge.mkdir()
        (self.bridge / 'release').mkdir()
        (self.bridge / 'release/PUBLISHED_SHA').write_text('previous\n')
        self.track = self.repo / R.FILLER_PATH
        self.track.parent.mkdir(parents=True)
        self.original = self.source.read_bytes()
        self.track.write_text('pass\n')
        git(self.repo, 'init', '-q')
        git(self.repo, 'add', R.FILLER_PATH)
        git(self.repo, 'commit', '-qm', 'legacy')
        self.legacy = git(self.repo, 'rev-parse', 'HEAD')
        shutil.copytree(self.source.parents[1], self.track.parents[1], dirs_exist_ok=True)
        git(self.repo, 'add', 'sniper_office')
        git(self.repo, 'commit', '-qm', 'supported')
        self.floor = git(self.repo, 'rev-parse', 'HEAD')
        monkeypatch.setattr(R, 'FILLER_FLOOR_SHA', self.floor)
        monkeypatch.setattr(P, '__file__', str(self.source.parents[1] / 'seat_publish.py'))

        self.config = tmp_path / 'installed config' / 'paper_filler.json'
        self.config.parent.mkdir()
        self.ledger = tmp_path / 'installed.db'
        put_orders(self.ledger, ('omo-invest', 'open'), ('ordinary', 'open'))
        self.set_config(self.ledger)
        self.unit_reads = []
        self.probes = []
        self.available_unit = True
        run = subprocess.run

        def observe(argv, **kwargs):
            if argv[0] == 'systemctl':
                self.unit_reads.append(argv)
                start = f'/usr/bin/python3 -m sniper_office.desk.filler --config {shlex.quote(str(self.config))}'
                doc = f'{{ path=/usr/bin/python3 ; argv[]={start} ; ignore_errors=no ; }}\n'
                result = subprocess.CompletedProcess(argv, int(not self.available_unit), stdout=doc, stderr='')
                if kwargs.get('check'):
                    result.check_returncode()
                return result
            if argv[0] == sys.executable and '-I' in argv:
                self.probes.append((argv, kwargs))
            return run(argv, **kwargs)

        monkeypatch.setattr(R.subprocess, 'run', observe)

    def set_config(self, ledger, *, investor=False):
        books = ['ordinary', 'omo-invest'] if investor else ['ordinary']
        self.config.write_text(json.dumps(dict(ledger_db=str(ledger), books=[dict(book_id=book) for book in books])))

    def mutant(self, change):
        old, new = change
        assert self.original.count(old) == 1
        changed = self.original.replace(old, new, 1)
        self.track.write_bytes(changed)
        self.source.write_bytes(changed)
        git(self.repo, 'commit', '-qam', 'mutant')
        return git(self.repo, 'rev-parse', 'HEAD')

    def publish(self, target, *, ledger=None, repo=None):
        return P.publish_release(self.repo if repo is None else repo, target, self.bridge,
                                 filler_ledger=ledger, running=lambda: False)

    def close_investor(self):
        with sqlite3.connect(self.ledger) as conn:
            conn.execute("UPDATE orders SET state='closed' WHERE book_id='omo-invest'")

    def assert_unstaged(self):
        assert (self.bridge / 'release/PUBLISHED_SHA').read_text() == 'previous\n'
        assert not (self.bridge / 'release.new').exists()
        assert not (self.bridge / 'runtime.new').exists()


@pytest.fixture
def publication(tmp_path, monkeypatch):
    return Publication(tmp_path, monkeypatch)


_RUNTIME_MUTANT = (b"if row['book_id'] == _INVEST_BOOK:", b'if True:')
_FREEZE_MUTANT = (b'valid = v > 0 or (v == 0 and book_id == _INVEST_BOOK)',
                  b'_ = (v == 0 and book_id == _INVEST_BOOK)\n            valid = v > 0')
_ENTRY_MUTANT = (b"pol = pol_of(self.policies[book], detail.get('rails') or {}, book_id=book)",
                 b"pol = pol_of(self.policies[book], detail.get('rails') or {})")


@pytest.mark.parametrize('mutation', [_RUNTIME_MUTANT, _FREEZE_MUTANT, _ENTRY_MUTANT], ids=['runtime', 'freeze', 'entry'])
def test_publish_refuses_behaviorally_unsupported_descendants(publication, mutation):
    target = publication.mutant(mutation)
    with pytest.raises(ValueError, match='filler_below_floor_with_open_investor_orders'):
        publication.publish(target, ledger=publication.ledger)
    publication.assert_unstaged()


@pytest.mark.parametrize('tree', ['package-only', 'unrelated-project'])
def test_publish_checks_actual_package_without_tracked_filler(publication, tmp_path, tree):
    publication.source.write_text('pass\n')
    repo, target = None, None
    if tree == 'unrelated-project':
        repo = tmp_path / 'unrelated'
        repo.mkdir()
        git(repo, 'init', '-q')
        (repo / 'text.txt').write_text('example')
        git(repo, 'add', 'text.txt')
        git(repo, 'commit', '-qm', 'other project')
        target = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(ValueError, match='filler_ledger_required'):
        P.publish_release(repo, target, publication.bridge, running=lambda: False)
    assert publication.probes
    assert publication.unit_reads == []
    publication.assert_unstaged()


def test_publish_refuses_wrong_source_checkout_even_with_protected_target(publication):
    publication.source.write_bytes(publication.original + b'\n# different checkout\n')
    with pytest.raises(ValueError, match='filler_source_checkout_mismatch'):
        publication.publish(publication.floor, ledger=publication.ledger)
    publication.assert_unstaged()


def test_publish_guard_probes_the_exact_copied_package_with_a_sterile_env(publication, monkeypatch):
    monkeypatch.setenv('PROBE_PARENT_MARKER', 'must-not-be-inherited')
    publication.publish(publication.floor, ledger=publication.ledger)
    assert (publication.bridge / 'release/PUBLISHED_SHA').read_text().strip() == publication.floor
    assert (publication.bridge / 'release' / R.FILLER_PATH).read_bytes() == publication.original
    [(argv, kwargs)] = publication.probes
    assert {'-I', '-S', '-B'}.issubset(argv)
    assert 'PROBE_PARENT_MARKER' not in kwargs['env']
    assert Path(kwargs['cwd']).is_absolute()
    assert not Path(kwargs['cwd']).is_relative_to(publication.bridge)


@pytest.mark.parametrize('external', [True, False], ids=['external-link', 'prohibited-name'])
def test_publish_rejects_unsafe_package_links_before_the_probe(publication, tmp_path, external):
    package = publication.source.parents[1]
    canary = (tmp_path if external else package) / 'canary.txt'
    canary.write_text('Synthetic marker for checking the copied paths.')
    link = package / ('outside.txt' if external else '.env')
    link.symlink_to(canary if external else canary.name)
    expected = 'outside.txt:symlink_out' if external else '.env:name'
    with pytest.raises(ValueError, match='publish_refused:' + expected):
        publication.publish(publication.floor)
    assert publication.probes == []
    publication.assert_unstaged()


def test_publish_preserves_a_safe_relative_package_link(publication):
    package = publication.source.parents[1]
    (package / 'canary.txt').write_text('Synthetic package marker.')
    (package / 'alias.txt').symlink_to('canary.txt')
    publication.publish(publication.floor)
    alias = publication.bridge / 'release/sniper_office/alias.txt'
    assert alias.is_symlink() and alias.readlink() == Path('canary.txt')
    assert alias.read_text() == 'Synthetic package marker.'


def test_cli_copies_only_the_checked_snapshot_when_source_changes(publication, monkeypatch):
    monkeypatch.setattr(seat_host, 'lifecycle', lambda _: nullcontext())
    monkeypatch.setattr(P, 'seats_running', lambda: False)
    monkeypatch.setattr(P, 'stale_pins', lambda: {})
    monkeypatch.setattr(P, 'publish_runtime', lambda _: publication.source.write_text('pass\n'))
    P.main(['--repo', str(publication.repo), '--sha', publication.floor, '--bridge', str(publication.bridge)])
    assert publication.source.read_text() == 'pass\n'
    assert (publication.bridge / 'release' / R.FILLER_PATH).read_bytes() == publication.original
    assert publication.unit_reads == []


def test_explicit_rollback_binds_to_the_installed_ledger_from_detached_checkout(publication, tmp_path):
    target = publication.mutant(_RUNTIME_MUTANT)
    detached = tmp_path / 'detached'
    git(publication.repo, 'worktree', 'add', '--detach', str(detached), target)
    wrong = detached / 'empty.db'
    put_orders(wrong)
    with pytest.raises(ValueError, match='filler_ledger_mismatch'):
        publication.publish(target, ledger=wrong, repo=detached)
    publication.assert_unstaged()
    publication.close_investor()
    publication.publish(target, ledger=publication.ledger, repo=detached)
    assert (publication.bridge / 'release/PUBLISHED_SHA').read_text().strip() == target


def test_explicit_rollback_refuses_even_matching_symlink_ledger(publication, tmp_path):
    target = publication.mutant(_RUNTIME_MUTANT)
    publication.close_investor()
    link = tmp_path / 'link.db'
    link.symlink_to(publication.ledger)
    publication.set_config(link)
    with pytest.raises(ValueError, match='ledger_unreadable'):
        publication.publish(target, ledger=link)
    publication.assert_unstaged()


def test_explicit_rollback_needs_a_known_ledger_and_inactive_book(publication):
    target = publication.mutant(_RUNTIME_MUTANT)
    publication.available_unit = False
    with pytest.raises(ValueError, match='filler_config_unavailable'):
        publication.publish(target, ledger=publication.ledger)
    publication.available_unit = True
    publication.close_investor()
    publication.set_config(publication.ledger, investor=True)
    with pytest.raises(ValueError, match='filler_below_floor_with_configured_investor_book'):
        publication.publish(target, ledger=publication.ledger)
    publication.assert_unstaged()


def test_cli_fails_before_writing_either_stage_if_the_ledger_is_unreadable(publication, monkeypatch):
    monkeypatch.setattr(seat_host, 'lifecycle', lambda _: nullcontext())
    monkeypatch.setattr(P, 'seats_running', lambda: False)
    monkeypatch.setattr(P, 'stale_pins', lambda: {})
    monkeypatch.setattr(P, 'publish_runtime', lambda *_: pytest.fail('runtime staging began'))
    publisher_sentinel = publication.bridge / 'release.new'
    publisher_sentinel.mkdir()
    (publisher_sentinel / 'untouched').write_text('old scratch data')
    publication.ledger.unlink()
    with pytest.raises(ValueError, match='ledger_unreadable'):
        P.main(['--repo', str(publication.repo), '--sha', publication.floor, '--bridge', str(publication.bridge),
                '--filler-ledger', str(publication.ledger)])
    assert (publication.bridge / 'release/PUBLISHED_SHA').read_text() == 'previous\n'
    assert (publisher_sentinel / 'untouched').read_text() == 'old scratch data'
    assert not (publication.bridge / 'runtime.new').exists()


def test_preflight_checks_below_floor_target_against_installed_ledger(publication):
    safe = R.check(publication.repo, publication.floor, publication.ledger)
    assert safe == dict(state='allowed', reason='filler_has_frozen_writeoff_support')
    result = R.check(publication.repo, publication.legacy, publication.ledger)
    assert result == dict(state='blocked', reason='filler_below_floor_with_open_investor_orders', open_investor_orders=1)
    publication.close_investor()
    result = R.check(publication.repo, publication.legacy, publication.ledger)
    assert result == dict(state='allowed', reason='ledger_has_no_open_investor_orders', open_investor_orders=0)
    assert R.check(publication.repo, 'a' * 40, publication.ledger)['reason'] == 'git_ancestry_unavailable'
