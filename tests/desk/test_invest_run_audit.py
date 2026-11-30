import json
import os
import sqlite3
import stat
from time import monotonic

import pytest

from sniper_office.seat_tools import SeatTools, result
from sniper_office.services import invest_run_audit as A
from sniper_office.services import invest_receipts as R


def test_thesis_audit_keeps_only_host_verified_receipt_references(tmp_path):
    journal = tmp_path / 'journal.sqlite'
    with sqlite3.connect(journal) as conn:
        ids = [R.record(conn, actor_id=actor, kind='web', source_url='https://example.org/',
                        text='Host captured this public evidence.', now=at, query={}, scope={})
               for actor, at in [('fixture', 99), ('foreign', 99), ('fixture', 110)]]
        digest = conn.execute('SELECT sha256 FROM invest_receipts WHERE id=?', (ids[0],)).fetchone()[0]
    valid, foreign, future = ids
    invented, fake_hash = 'a0'*16, 'de'*32
    doc = dict(identity=dict(receipts=[valid, invented, foreign, future]),
               modules={'product_test': {'receipts': [valid, invented]}},
               claims=[{'citations': [{'receipt': valid, 'source_sha256': digest},
                                      {'receipt': valid, 'source_sha256': fake_hash},
                                      {'receipt': invented, 'source_sha256': digest}]}],
               arbitrary=dict(source_sha256=digest, receipt=valid))
    audit = A.start(tmp_path/'office.db', actor='fixture', wake_id='a'*32, at=100,
                    trigger='mail', journal_path=journal)
    call = audit.call('invest_thesis_write', {'revision': doc}, 101)
    audit.result(call, 'invest_thesis_write', result(json.dumps(dict(state='appended', doc=doc))), 102)
    audit.finish(103, outcome='ok')
    _, _, events = next(A.read_runs(tmp_path/'office.db', actor='fixture', since=100))
    for capture in [events[0]['args']['revision'], events[1]['result']['doc']]:
        assert capture['identity']['receipts'][0] == capture['modules']['product_test']['receipts'][0] == valid
        accepted, bad_hash, no_receipt = capture['claims'][0]['citations']
        assert accepted == {'receipt': valid, 'source_sha256': digest}
        assert bad_hash['receipt'] == valid and fake_hash not in json.dumps(bad_hash)
        assert digest not in json.dumps(no_receipt) and invented not in json.dumps(capture)
        assert foreign not in json.dumps(capture) and future not in json.dumps(capture)
        assert digest not in json.dumps(capture['arbitrary']) and valid not in json.dumps(capture['arbitrary'])


def test_thesis_audit_limits_distinct_receipt_lookups(tmp_path):
    journal = tmp_path / 'journal.sqlite'
    with sqlite3.connect(journal) as conn:
        ids = [R.record(conn, actor_id='fixture', kind='web', source_url='https://example.org/',
                        text=str(i), now=99, query={}, scope={}) for i in range(600)]
    revision = {'claims': [{'citations': [{'receipt': ident} for ident in ids[i:i+200]]}
                           for i in range(0, 600, 200)]}
    with A._receipt_lookup(journal, 'invest_thesis_write', 'fixture', 100) as lookup:
        capture = A._args('invest_thesis_write', {'revision': revision}, receipt_lookup=lookup)
        values = [citation['receipt'] for claim in capture['revision']['claims'] for citation in claim['citations']]
        assert values[:512] == ids[:512]
        assert values[512:] == [{'omitted': 'unverified_receipt_id'}] * 88
        assert lookup(ids[0]) is not None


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
    fomo = [row for row in map(json.loads, raw.splitlines()) if row.get('tool') == 'invest_fomo_theses']
    assert fomo[0]['args'] == {'omitted': 'host_fomo_session'}
    assert fomo[1]['result']['omitted'] == 'host_fomo_session'


def test_audit_refuses_seat_mounts_and_symlink_directories(tmp_path):
    args = dict(actor='fixture', wake_id='c'*32, at=100, trigger='mail')
    assert A.start(tmp_path / 'office.db', seat_paths=(tmp_path,), **args) is None
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir(mode=0o700)
    A.audit_root(tmp_path / 'office.db').symlink_to(elsewhere, target_is_directory=True)
    assert A.start(tmp_path / 'office.db', **args) is None
    assert list(elsewhere.iterdir()) == []


def test_audit_refuses_a_public_root_and_path_traversal(tmp_path):
    path = tmp_path / 'office.db'
    assert A.start(path, actor='fixture', wake_id='../x', at=100, trigger='mail') is None
    assert not (tmp_path / 'x.jsonl').exists()
    A.audit_root(path).mkdir()
    A.audit_root(path).chmod(0o755)
    assert A.start(path, actor='fixture', wake_id='a'*32, at=100, trigger='mail') is None


def test_text_redacts_only_a_bounded_prefix_and_hides_incomplete_credentials():
    started = monotonic()
    assert A._text('a-'*30000)['omitted'] == 'field_limit'
    assert monotonic()-started < 1
    assert 'neversecret' not in json.dumps(A._text('prefix Bearer neversecret123', 24))


def test_only_host_status_codes_and_no_additional_secret_query_keys():
    summary, _ = A._outcome('browse', result('{"reason":"hunter2","state":"openSesame"}', True))
    assert 'hunter2' not in json.dumps(summary) and 'openSesame' not in json.dumps(summary)
    raw = json.dumps(A._url('https://example.org/?sid=sensitive1&jwt=sensitive2&cred=sensitive3&pass=sensitive4'))
    assert 'sensitive' not in raw and raw.count('secret_query_value') == 4


@pytest.mark.parametrize('identifier', ['0x'+'aB'*20, 'B'*32, '7'*44])
def test_audit_preserves_exact_public_chain_identifiers_in_url_fields(identifier):
    page = f'https://explorer.example/address/{identifier}/transactions'
    query = '&'.join(f'{key}={identifier}' for key in ('token', 'address', 'mint', 'pool', 'tx'))
    clean = A._url(page + '?' + query + '&api_key=' + identifier)
    assert clean['base'] == page
    assert [pair['value'] for pair in clean['query']] == [identifier]*5 + [{'omitted': 'secret_query_value'}]
    assert 'path_redacted' not in clean


@pytest.mark.parametrize('path,kept', [
    ('/tx/{}', True), ('/chain/tx/{}/details', True), ('/address/{}', False), ('/Tx/{}', False),
    ('/tx//{}', False), ('/tx%2F{}', False), ('/tx/not-the-hash/{}', False),
])
def test_audit_preserves_64_hex_only_immediately_after_literal_tx_segment(path, kept):
    identifier = '0x' + '9a'*32
    page = 'https://explorer.example' + path.format(identifier)
    clean = A._url(page)
    if kept:
        assert clean['base'] == page
    else:
        assert identifier not in json.dumps(clean)


def test_audit_preserves_64_hex_only_in_lowercase_transaction_query_fields():
    identifier = '0x' + '9a'*32
    keys = ('tx', 'hash', 'mint', 'address', 'pool', 'token', 'TX', 'Hash', 'api_key')
    clean = A._url('https://explorer.example/?' + '&'.join(f'{key}={identifier}' for key in keys))
    fields = {item['key']: item['value'] for item in clean['query']}
    assert fields['tx'] == fields['hash'] == identifier
    assert all(identifier not in json.dumps(fields[key]) for key in keys[2:])


def test_audit_matches_public_query_keys_in_lowercase_only():
    identifier = '7'*44
    keys = ('mint', 'Mint', 'Token', 'POOL', 'TX', 'hash', 'api_key')
    clean = A._url('https://explorer.example/?' + '&'.join(f'{key}={identifier}' for key in keys))
    fields = {item['key']: item['value'] for item in clean['query']}
    assert fields['mint'] == identifier
    assert all(identifier not in json.dumps(fields[key]) for key in keys[1:])
    assert fields['api_key'] == {'omitted': 'secret_query_value'}


def test_audit_never_treats_64_hex_as_a_structured_address():
    identifier = '0x' + '9a'*32
    identity = {'network': 'bsc', 'mint': identifier}
    summary, _ = A._outcome('market_data', result(json.dumps(dict(state='known', scope=identity))))
    assert identifier not in json.dumps(A._value(identity))
    assert 'scope' not in summary


@pytest.mark.parametrize('value', ['9a'*32, 'Q'*70, 'b'*24, 'O'*32, 'eyJ'+'a'*33, 12345])
def test_structured_address_fields_omit_values_outside_public_formats(value):
    fields = ('mint', 'wallet', 'contract', 'pool', 'address', 'token_address')
    projected = A._value(dict.fromkeys(fields, value))
    assert projected == dict.fromkeys(fields, {'omitted': 'invalid_public_address'})
    identity = {'network': 'bsc', 'mint': value}
    summary, _ = A._outcome('market_data', result(json.dumps(dict(state='known', scope=identity))))
    assert 'scope' not in summary


@pytest.mark.parametrize('network,value', [('bsc', '0x'+'aB'*20), ('solana', 'B'*32), ('solana', '7'*44)])
def test_structured_fields_and_scope_keep_public_addresses(network, value):
    assert A._value(dict(mint=value, wallet=value, contract=value, pool=value)) == dict.fromkeys(
        ('mint', 'wallet', 'contract', 'pool'), value)
    assert A._value({'mint': None}) == {'mint': None}
    identity = {'network': network, 'mint': value}
    summary, _ = A._outcome('market_data', result(json.dumps(dict(state='known', scope=identity))))
    assert summary['scope'] == {'network': network, 'mint': value.lower() if network == 'bsc' else value}


def test_jwt_prefix_takes_precedence_over_the_public_base58_shape():
    jwt_header = 'eyJ' + 'a'*33
    clean = A._url(f'https://explorer.example/address/{jwt_header}?token={jwt_header}')
    assert jwt_header not in json.dumps(clean)
    assert clean['query'][0]['value'] == {'omitted': 'secret_query_value'}
    jwt = jwt_header + '.fixturePayload.fixtureSignature'
    assert all(part not in A._redact(jwt) for part in jwt.split('.'))


def test_public_url_exemption_does_not_restore_adjacent_or_embedded_credentials():
    address = '0x' + 'aB'*20
    fake_key = 'sk-' + 'c'*30
    fake_jwt = 'eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoidGVzdCJ9.dGVzdHNpZ25hdHVyZQ'
    scan = A._url(f'https://explorer.example/{fake_key}/{address}/{fake_jwt}?token={fake_jwt}&other={address}')
    raw = json.dumps(scan)
    assert address in raw and fake_key not in raw and fake_jwt not in raw
    assert all(fragment not in raw for fragment in fake_jwt.split('.'))
    assert scan['query'][0]['value'] == {'omitted': 'secret_query_value'}
    assert address not in json.dumps(scan['query'][1])
    invalid_segment = 'z'*45
    raw = json.dumps(A._url(f'https://explorer.example/{invalid_segment}/{address}?token={invalid_segment}'))
    assert invalid_segment not in raw


@pytest.mark.parametrize('tool,body,expected', [
    ('invest_product_test', {'result': {'status': 403, 'state': 'unknown'}, 'http_class': 'client_error'}, 'http_403'),
    ('db_read', {'state': 'unknown', 'reason': 'no such table: private_fixture'}, 'db_read_no_such_table'),
    ('db_read', 'db_read_unavailable', 'db_read_unavailable'),
    ('cluster_check', {'state': 'refused', 'reason': 'role_cannot_read_cluster'}, 'role_cannot_read_cluster'),
    ('invest_thesis_write', {'state': 'refused', 'reason': 'valuation_multiple_mismatch'}, 'valuation_multiple_mismatch'),
    ('invest_thesis_write', {'state': 'refused', 'reason': 'revision_invalid:valuation.cases'}, 'valuation.cases'),
    ('invest_thesis_read', {'state': 'refused', 'reason': 'thesis_fields_invalid'}, 'thesis_fields_invalid'),
    ('invest_thesis_read', {'state': 'refused', 'reason': 'thesis_projection_too_large'}, 'thesis_projection_too_large'),
    ('invest_token_security', {'state': 'unknown', 'reason': 'provider_identity_unverified'}, 'provider_identity_unverified'),
    ('chain_token_holders', {'state': 'partial', 'measured': {'reason': 'quota_suspected'}}, 'quota_suspected'),
    ('invest_token_security', {'state': 'partial', 'measured': {'reason': 'quota_suspected'}}, 'quota_suspected'),
])
def test_audit_captures_tool_owned_failure_reasons_without_free_text(tool, body, expected):
    summary, _ = A._outcome(tool, result(body if isinstance(body, str) else json.dumps(body), True))
    assert summary['reason'] == expected
    assert 'private_fixture' not in json.dumps(summary)


def test_audit_database_reasons_keep_only_known_codes():
    known, _ = A._outcome('db_read', result('{"state":"unknown","reason":"statement_invalid"}', True))
    unknown, _ = A._outcome('db_read', result('{"state":"unknown","reason":"fixture_secret"}', True))
    assert known['reason'] == 'statement_invalid'
    assert unknown['reason'] == 'unclassified_error'


def test_audit_skips_bad_lines_without_losing_the_run(tmp_path):
    path = tmp_path / 'office.db'
    audit = A.start(path, actor='fixture', wake_id='a'*32, at=100, trigger='mail')
    audit.stream.write(b'{bad artifact line}\n')
    audit.finish(101, outcome='ok')
    [(_, _, rows)] = A.read_runs(path, actor='fixture', since=0)
    assert any(row['kind'] == 'end' for row in rows)
    assert dict(kind='damaged', count=1) in rows


def test_audit_stops_after_a_short_write(tmp_path):
    path = tmp_path / 'office.db'
    audit = A.start(path, actor='fixture', wake_id='a'*32, at=100, trigger='mail')
    stream = audit.stream

    class ShortWriter:
        @property
        def closed(self):
            return stream.closed

        def write(self, raw):
            return stream.write(raw[:5])

        def close(self):
            stream.close()

    audit.stream = ShortWriter()
    audit.call('web_search', {'query': 'one'}, 101)
    assert stream.closed
    assert audit.call('web_search', {'query': 'two'}, 102) is None
    [(_, _, rows)] = A.read_runs(path, actor='fixture', since=0)
    assert rows == [dict(kind='damaged', count=1)]


def test_audit_limit_keeps_the_terminal_record(tmp_path, monkeypatch):
    assert A.RUN_BYTES == 8*1024*1024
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


def test_oversized_result_is_omitted_without_losing_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(A, 'RECORD_BYTES', 240)
    path = tmp_path / 'office.db'
    audit = A.start(path, actor='fixture', wake_id='d'*32, at=100, trigger='timer')
    call = audit.call('invest_thesis_write', {}, 101)
    doc = dict(state='appended', doc=dict(reason='public explanation '*100))
    audit.result(call, 'invest_thesis_write', result(json.dumps(doc)), 102)
    audit.finish(103, outcome='ok')
    [(_, _, rows)] = A.read_runs(path, actor='fixture', since=0)
    assert [row['kind'] for row in rows] == ['call', 'end']
    assert rows[-1]['omitted_records'] == 1 and rows[-1]['unresolved_calls'] == 0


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

    observed = []

    class Audit:
        def call(self, name, args, now):
            assert name == 'shell'
            observed.append('call')
            return 17

        def result(self, call, name, reply, now):
            assert call == 17 and reply is expected
            observed.append('result')
            raise OSError('private disk failure')

    tools.tool_audit = Audit()
    assert tools.call('shell', {}) is expected
    assert observed == ['call', 'result']
