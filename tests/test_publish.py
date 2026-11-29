from pathlib import Path
import sqlite3
import subprocess

import pytest

from sniper_office import seat_publish as P


@pytest.mark.parametrize('name',['.env','a/.env.bak.1','data/signing_keypair.json','x/ca.key','credentials.json','config/office/runtime.json','project_main.db','a.db-wal'])
def test_forbidden_names_are_refused(tmp_path,name):
    path=tmp_path/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('x')
    assert P.refused(tmp_path)


def test_private_key_text_refused_under_any_name(tmp_path):
    (tmp_path/'notes.txt').write_bytes(b'-----BEGIN PRIVATE KEY-----\n'+b'A'*64)
    assert P.refused(tmp_path)==['notes.txt:private_key']


def test_source_naming_the_marker_is_not_a_key(tmp_path):
    (tmp_path/'redact.py').write_text("m='-----BEGIN PRIVATE KEY-----'")
    assert P.refused(tmp_path)==[]


def test_symlink_out_refused_and_clean_tree_passes(tmp_path):
    (tmp_path/'ok.py').write_text('x');assert P.refused(tmp_path)==[]
    (tmp_path/'link').symlink_to('/etc/passwd');assert P.refused(tmp_path)==['link:symlink_out']


def test_publish_release_is_tracked_files_only_and_refuses_a_tracked_secret(tmp_path):
    repo=tmp_path/'r';repo.mkdir();bridge=tmp_path/'b';bridge.mkdir()
    def git(*a):return subprocess.run(['git','-C',str(repo),'-c','user.name=t','-c','user.email=t@t',*a],check=True,capture_output=True,text=True).stdout.strip()
    git('init','-q');(repo/'a.py').write_text('x');(repo/'.env.example').write_text('x');(repo/'untracked.db').write_text('x')
    git('add','a.py','.env.example');git('commit','-qm','1')
    P.publish_release(repo,git('rev-parse','HEAD'),bridge,running=lambda:False)
    assert sorted(p.name for p in (bridge/'release').iterdir())==['PUBLISHED_SHA','a.py','sniper_office'] and (bridge/'release/sniper_office/seat_child.py').exists()
    (repo/'.env').write_text('x');git('add','-f','.env');git('commit','-qm','2')
    with pytest.raises(ValueError,match='publish_refused'):P.publish_release(repo,git('rev-parse','HEAD'),bridge,running=lambda:False)
    assert (bridge/'release/a.py').exists() and not (bridge/'release.new').exists()


@pytest.fixture
def filler_publish(tmp_path, monkeypatch):
    from sniper_office.desk import invest_rollback as R

    repo = tmp_path / 'repo'
    bridge = tmp_path / 'bridge'
    package = tmp_path / 'loaded' / 'sniper_office'
    relpath = Path('sniper_office/desk/filler.py')
    tracked = repo / relpath
    running = package / 'desk' / 'filler.py'
    supported = Path(P.__file__).with_name('desk').joinpath('filler.py').read_bytes()
    tracked.parent.mkdir(parents=True)
    running.parent.mkdir(parents=True)
    bridge.mkdir()
    (bridge / 'release').mkdir()
    (bridge / 'release' / 'PUBLISHED_SHA').write_text('previous\n')

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                                        '-c', 'user.name=Fixture', '-c', 'user.email=t@example.test', *args],
                                       text=True, stderr=subprocess.DEVNULL).strip()

    git('init', '-q')
    tracked.write_bytes(supported)
    git('add', str(relpath))
    git('commit', '-qm', 'supported')
    floor = git('rev-parse', 'HEAD')
    monkeypatch.setattr(R, 'FILLER_FLOOR_SHA', floor)
    reverted = supported.replace(b"if row['book_id'] == _INVEST_BOOK:", b'if True:', 1)
    assert reverted != supported
    tracked.write_bytes(reverted)
    git('commit', '-qam', 'revert guard')
    descendant = git('rev-parse', 'HEAD')
    running.write_bytes(supported)
    monkeypatch.setattr(P, '__file__', str(package / 'seat_publish.py'))
    ledger = tmp_path / 'ledger.sqlite'
    with sqlite3.connect(ledger) as conn:
        conn.execute('CREATE TABLE orders(book_id TEXT, state TEXT)')
        conn.execute("INSERT INTO orders VALUES ('omo-invest','open')")
    return repo, bridge, running, ledger, floor, descendant, reverted


def test_publish_refuses_descendant_that_reverted_book_scoped_writeoff(filler_publish):
    repo, bridge, source, ledger, _, descendant, reverted = filler_publish
    source.write_bytes(reverted)
    with pytest.raises(ValueError, match='filler_below_floor_with_open_investor_orders'):
        P.publish_release(repo, descendant, bridge, filler_ledger=ledger, running=lambda: False)
    assert (bridge / 'release' / 'PUBLISHED_SHA').read_text() == 'previous\n'
    assert not (bridge / 'release.new').exists()


def test_publish_refuses_wrong_source_checkout_even_with_protected_target(filler_publish):
    repo, bridge, source, ledger, floor, _, _ = filler_publish
    source.write_bytes(source.read_bytes() + b'\n# other checkout\n')
    with pytest.raises(ValueError, match='filler_source_checkout_mismatch'):
        P.publish_release(repo, floor, bridge, filler_ledger=ledger, running=lambda: False)
    assert (bridge / 'release' / 'PUBLISHED_SHA').read_text() == 'previous\n'
    assert not (bridge / 'release.new').exists()


def test_publish_guard_allows_matching_supported_checkout(filler_publish):
    repo, bridge, source, ledger, floor, _, _ = filler_publish
    with pytest.raises(ValueError, match='ledger_unreadable'):
        P.publish_release(repo, floor, bridge, filler_ledger=ledger.parent / 'missing.sqlite', running=lambda: False)
    assert not (bridge / 'release.new').exists()
    P.publish_release(repo, floor, bridge, filler_ledger=ledger, running=lambda: False)
    assert (bridge / 'release' / 'PUBLISHED_SHA').read_text().strip() == floor
    installed = bridge / 'release' / 'sniper_office' / 'desk' / 'filler.py'
    assert installed.read_bytes() == source.read_bytes()


def test_publish_cli_checks_filler_before_staging_runtime(filler_publish, monkeypatch):
    from contextlib import nullcontext
    from sniper_office import seat_host

    repo, bridge, _, ledger, floor, _, _ = filler_publish
    monkeypatch.setattr(seat_host, 'lifecycle', lambda _: nullcontext())
    monkeypatch.setattr(P, 'stale_pins', lambda: pytest.fail('pin checks ran before the filler check'))
    monkeypatch.setattr(P, 'publish_runtime', lambda *_: pytest.fail('runtime staging began before the filler check'))
    with pytest.raises(ValueError, match='ledger_unreadable'):
        P.main(['--repo', str(repo), '--sha', floor, '--bridge', str(bridge),
                '--filler-ledger', str(ledger.parent / 'missing.sqlite')])
    assert (bridge / 'release' / 'PUBLISHED_SHA').read_text() == 'previous\n'
    assert not (bridge / 'release.new').exists() and not (bridge / 'runtime.new').exists()


@pytest.mark.parametrize('offset',[2*1024**2,1024**2-20])
def test_key_past_one_mib_or_across_a_chunk_is_found(tmp_path,offset):
    (tmp_path/'big.txt').write_bytes(b'x'*offset+b'-----BEGIN PRIVATE KEY-----\n'+b'A'*64)
    assert P.refused(tmp_path)==['big.txt:private_key']


def test_publish_refused_while_a_seat_runs_and_tree_untouched(tmp_path):
    (tmp_path/'release').mkdir();(tmp_path/'release/a.py').write_text('x')
    with pytest.raises(ValueError,match='publish_seats_running'):P.publish_release(tmp_path,'a'*40,tmp_path,running=lambda:True)
    with pytest.raises(ValueError,match='publish_seats_running'):P.publish_runtime(tmp_path,running=lambda:True)
    assert (tmp_path/'release/a.py').exists()


def test_unreadable_process_table_counts_as_running(monkeypatch):
    def boom(*a,**k):raise OSError()
    monkeypatch.setattr(P.subprocess,'run',boom)
    assert P.seats_running() is True


def test_key_header_survives_whitespace_spanning_multiple_chunks(tmp_path):
    path=tmp_path/'padded.txt'
    path.write_bytes(b'-----BEGIN PRIVATE KEY-----\n'+b' '*(3*1024**2)+b'A'*64)
    assert P.refused(tmp_path)==['padded.txt:private_key']


def _tables(monkeypatch,ps,units):
    def run(argv,**k):
        if argv[0]=='systemctl' and units is None:raise P.subprocess.CalledProcessError(1,argv)
        return type('R',(),{'stdout':ps if argv[0]=='ps' else units})()
    monkeypatch.setattr(P.subprocess,'run',run)


@pytest.mark.parametrize('listing,running',[('systemd\n(sd-pam)\npipewire\ndbus-daemon\n',False),('systemd\nbwrap\n',True)])
def test_only_a_sandbox_counts_as_a_running_seat(monkeypatch,listing,running):
    _tables(monkeypatch,listing,'')
    assert P.seats_running() is running


@pytest.mark.parametrize('units',['office-seat@head.service loaded active running Office v2 head seat host\n','office-paper-watcher-v2.service loaded active running watcher\n',None])
def test_an_idle_seat_host_or_the_watcher_refuses_the_publish(monkeypatch,tmp_path,units):
    _tables(monkeypatch,'systemd\npipewire\n',units)
    (tmp_path/'release').mkdir();(tmp_path/'release/a.py').write_text('x')
    with pytest.raises(ValueError,match='publish_seats_running'):P.publish_release(tmp_path,'a'*40,tmp_path)
    assert (tmp_path/'release/a.py').exists()


def test_stale_pins_reports_behind_and_unknown(monkeypatch):
    def run(argv,**k):return type('R',(),{'stdout':'claude-agent-sdk (9.9.9)\n' if 'claude-agent-sdk' in argv else ''})()
    monkeypatch.setattr(P.subprocess,'run',run)
    behind=P.stale_pins()
    assert behind['claude-agent-sdk']['latest']=='9.9.9' and behind['playwright']['latest']=='unknown'
