import sqlite3
import subprocess
from pathlib import Path

from sniper_office.desk import invest_rollback as rollback


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                                    '-c', 'user.email=fixture@example.test', '-c', 'user.name=Fixture', *args],
                                   text=True, stderr=subprocess.DEVNULL).strip()


def test_unsupported_filler_cannot_reopen_a_ledger_with_open_investor_orders(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    filler = repo / rollback.FILLER_PATH
    filler.parent.mkdir(parents=True)
    filler.write_text('pass\n')
    git(repo, 'add', rollback.FILLER_PATH)
    git(repo, 'commit', '-qm', 'legacy')
    legacy = git(repo, 'rev-parse', 'HEAD')
    filler.write_bytes(Path(rollback.__file__).with_name('filler.py').read_bytes())
    git(repo, 'commit', '-qam', 'supported')
    floor = git(repo, 'rev-parse', 'HEAD')
    ledger = tmp_path / 'ledger.sqlite'
    with sqlite3.connect(ledger) as conn:
        conn.execute('CREATE TABLE orders(book_id TEXT, state TEXT)')
        conn.executemany('INSERT INTO orders VALUES(?,?)', [('omo-invest', 'open'), ('other', 'open')])
    assert rollback.check(repo, floor, ledger, floor=floor)['state'] == 'allowed'
    blocked = rollback.check(repo, legacy, ledger, floor=floor)
    assert blocked == dict(state='blocked', reason='filler_below_floor_with_open_investor_orders', open_investor_orders=1)
    with sqlite3.connect(ledger) as conn:
        conn.execute("UPDATE orders SET state='closed' WHERE book_id='omo-invest'")
    assert rollback.check(repo, legacy, ledger, floor=floor)['state'] == 'allowed'
    assert rollback.check(repo, legacy, tmp_path / 'missing.sqlite', floor=floor)['reason'] == 'ledger_unreadable'
    assert not (tmp_path / 'missing.sqlite').exists()
    assert rollback.check(repo, 'a' * 40, ledger, floor=floor)['reason'] == 'git_ancestry_unavailable'
