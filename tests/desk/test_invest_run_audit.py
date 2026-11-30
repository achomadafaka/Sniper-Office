import json
import os
import stat

from sniper_office.seat_tools import SeatTools, result
from sniper_office.services import invest_run_audit as A


def test_audit_records_useful_fields_without_credentials(tmp_path):
    wake = 'a' * 32
    audit = A.start(tmp_path / 'office.db', actor='fixture', wake_id=wake, at=100,
                    trigger='invest_queue', leases=[dict(item_id=7, lease_epoch=8, network='solana',
                                                         mint='A'*32, lease='lease-should-disappear')])
    assert audit is not None
    call = audit.call('browse', {'url': 'https://user:pass@x.com/author/status/1'
                               '?q=public+search&session=mystery&sig=hide-me&api%5Fkey=short-secret#fragment-secret',
                               'headers': {'Cookie': 'hidden-cookie', 'Authorization': 'Bearer hidden-bearer'}}, 101)
    audit.result(call, 'browse', {'content': [{'text': json.dumps(dict(result=dict(url='https://x.com/author/status/1',
                         status=403, title='Access denied', text='hidden-page-body')))}], 'isError': True}, 102)
    call = audit.call('shell', {'command': 'MODE=short-env curl -H "Authorization: Bearer short-token" https://x.com/'}, 103)
    audit.result(call, 'shell', {'content': [{'text': 'head ' + 'x '*270 + 'hidden-output-tail'}], 'isError': False}, 104)
    call = audit.call('invest_fomo_theses', {'session': 'small-fomo-session', 'mint': 'A'*32}, 105)
    audit.result(call, 'invest_fomo_theses', {'content': [{'text': json.dumps(dict(result=dict(state='unknown',
                            reason='rate_limited', token='small-fomo-token', text='small-privy-refresh')))}], 'isError': True}, 106)
    audit.finish(107, outcome='ok')

    path = A.audit_root(tmp_path / 'office.db') / f'{wake}.jsonl'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_text()
    assert all(value not in raw for value in ('user:pass', 'mystery', 'hide-me', 'short-secret', 'hidden-cookie',
               'hidden-bearer', 'hidden-page-body', 'short-env', 'short-token', 'hidden-output-tail', 'small-fomo-session',
               'small-fomo-token', 'small-privy-refresh', 'fragment-secret', 'lease-should-disappear'))
    assert all(value in raw for value in ('x.com/author/status/1', 'public search', 'Access denied', 'rate_limited', 'curl', 'omitted'))
    assert 'A'*32 in raw


def test_audit_refuses_seat_mounts_and_symlink_directories(tmp_path):
    args = dict(actor='fixture', wake_id='c'*32, at=100, trigger='mail')
    assert A.start(tmp_path / 'office.db', seat_paths=(tmp_path,), **args) is None
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir(mode=0o700)
    A.audit_root(tmp_path / 'office.db').symlink_to(elsewhere, target_is_directory=True)
    assert A.start(tmp_path / 'office.db', **args) is None
    assert list(elsewhere.iterdir()) == []


def test_audit_limit_keeps_the_terminal_record(tmp_path, monkeypatch):
    monkeypatch.setattr(A, 'RUN_BYTES', 1536)
    monkeypatch.setattr(A, 'END_RESERVE', 512)
    path = tmp_path / 'office.db'
    audit = A.start(path, actor='fixture', wake_id='d'*32, at=100, trigger='timer')
    for i in range(30):
        audit.call('web_search', {'query': 'public query ' * 25}, 101+i)
    audit.finish(150, outcome='ok')
    [(file, _, rows)] = A.read_runs(path, actor='fixture', since=0)
    assert file.stat().st_size <= A.RUN_BYTES
    assert rows[-1]['kind'] == 'end' and rows[-1]['calls'] == 30 and rows[-1]['omitted_records'] > 0


def test_retention_prunes_oldest_private_completed_files_only(tmp_path, monkeypatch):
    path = tmp_path / 'office.db'
    root = A.audit_root(path)
    root.mkdir(mode=0o700)
    now = 35 * 86400
    monkeypatch.setattr(A.time, 'time', lambda: now)
    monkeypatch.setattr(A, 'TOTAL_BYTES', 1100)

    def entry(wake_id, age, *, mode=0o600):
        file = root / (wake_id * 32 + '.jsonl')
        file.write_text('x'*350)
        file.chmod(mode)
        os.utime(file, (now-age, now-age))
        return file

    expired = entry('a', 31*86400)
    oldest = entry('b', 1000)
    middle = entry('c', 500)
    recent = entry('d', 1)
    public = entry('e', 32*86400, mode=0o644)
    unrelated = root / 'keep.txt'
    unrelated.write_text('keep')
    alias = root / ('f'*32+'.jsonl')
    alias.symlink_to(unrelated)
    live = A.start(path, actor='fixture', wake_id='1'*32, at=now, trigger='timer')
    live.finish(now, outcome='ok')
    assert not expired.exists() and not oldest.exists()
    assert middle.exists() and recent.exists() and public.exists() and alias.is_symlink()
    assert unrelated.read_text() == 'keep'


def test_retention_keeps_open_writer_even_over_the_total_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(A, 'TOTAL_BYTES', 1)
    path = tmp_path / 'office.db'
    first = A.start(path, actor='fixture', wake_id='1'*32, at=100, trigger='timer')
    second = A.start(path, actor='fixture', wake_id='2'*32, at=101, trigger='timer')
    files = A.audit_root(path)
    assert (files / ('1'*32+'.jsonl')).exists()
    second.finish(102, outcome='ok')
    assert (files / ('1'*32+'.jsonl')).exists()
    first.finish(103, outcome='ok')
    assert list(files.iterdir()) == []


def test_seat_tools_audit_failure_leaves_tool_reply_intact(tmp_path, monkeypatch):
    tools = SeatTools(actor='fixture', epoch='epoch', generation=1, incarnation=1, workspace=tmp_path,
                      path='', db_path=tmp_path / 'host.db', clock=lambda: 100, office_uid=1000)
    expected = result('unchanged')
    monkeypatch.setattr(tools, '_call', lambda name, args: expected)
    assert tools.call('shell', {}) is expected

    class Audit:
        def call(self, name, args, now):
            assert name == 'shell'
            return 17

        def result(self, call, name, reply, now):
            assert call == 17 and reply is expected
            raise OSError('private disk failure')

    tools.tool_audit = Audit()
    assert tools.call('shell', {}) is expected
