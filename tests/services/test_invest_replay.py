from contextlib import closing
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import socket
import sqlite3
import threading
from types import SimpleNamespace
import urllib.request

import pytest

from sniper_office.desk import invest_replay as E, investor, paper
from sniper_office.plugins import Host, load as load_plugins
from sniper_office.services import invest_auth as IA
from sniper_office.services import invest_queue as Q, invest_receipts as R, invest_thesis as T
from sniper_office.seat_tools import SeatTools, TOOLS


FIXTURES = Path(__file__).parent / 'fixtures' / 'invest_replay'
REFUSED = json.loads(FIXTURES.with_name('invest_thesis_refusals.json').read_text())
STX_RETRIES = json.loads(gzip.decompress(FIXTURES.with_name('invest_stx_watch_retries.json.gz').read_bytes()))
EXIT_AFTER_HOLD = json.loads(gzip.decompress(FIXTURES.with_name('invest_exit_after_hold.json.gz').read_bytes()))


def fixture(name='stx_633'):
    return FIXTURES / (name + '.json')


def connect(cfg, key='omo_pipeline_db'):
    return closing(sqlite3.connect(cfg[key], isolation_level=None))


def build(tmp_path, name='stx_633', *, run='first'):
    cfg = E.prepare_run(fixture(name) if isinstance(name, str) else name, run, tmp_path / 'runs')
    host = Host({key: value for key, value in cfg.items() if key != 'invest_replay_case'})
    investor.register(host)
    host.cfg['invest_replay_case'] = cfg['invest_replay_case']
    E.replay_mode(host, cfg['invest_replay_case'])
    tools = SimpleNamespace(cfg=host.cfg, actor=cfg['actor'], db_path=cfg['office_db'],
                            epoch=cfg['epoch'], generation=1, incarnation=1, clock=lambda: 10., plugin_state={})
    return cfg, host, tools


def call(host, tools, tool, **args):
    response = host.tools[tool].handler(tools, **args)
    return json.loads(response['content'][0]['text'])


def disallow(*_args, **_kwargs):
    raise AssertionError('unexpected outward call')


def replay_captured(tmp_path, monkeypatch, captured):
    name = captured['run_id'].rsplit('-', 1)[0]
    cfg, host, tools = build(tmp_path, name)
    sources = {E._digest(row): row for row in E._frozen_sources(E.load_case(fixture(name)))}
    with connect(cfg) as conn:
        for key, digest in captured['receipt_sources'].items():
            with monkeypatch.context() as patch:
                patch.setattr(R, 'uuid', SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=key)))
                E._store_receipt(conn, sources[digest], tools.actor, cfg['invest_replay_run_id'])
    return cfg, host, tools


@pytest.mark.parametrize('captured', EXIT_AFTER_HOLD, ids=lambda row: row['run_id'])
def test_exact_captured_exit_after_interim_hold_can_simulate_sell(tmp_path, monkeypatch, captured):
    cfg, host, tools = replay_captured(tmp_path, monkeypatch, captured)
    assert call(host, tools, 'invest_thesis_write', **captured['hold_args'])['seq'] == 2
    check = call(host, tools, 'invest_thesis_check', **captured['args'])
    assert check['state'] == 'valid', check
    with connect(cfg) as journal:
        assert T.latest(journal, captured['args']['network'], captured['args']['mint'])['seq'] == 2
    reply = call(host, tools, 'invest_thesis_write', **captured['args'])
    assert reply['state'] == 'appended', reply
    audit = reply['doc']['exit']
    assert audit['entry_thesis_seq'] == 1
    assert audit['evidence_valid_until'] > reply['doc']['exit']['position']['filled_at']
    sale = call(host, tools, 'invest_sell', order_id=audit['order_id'], thesis_seq=3, idempotency_key='captured-exit')
    assert sale['state'] == 'simulated_order', sale
    with connect(cfg, 'ledger_db') as ledger:
        assert ledger.execute('SELECT state FROM orders').fetchone() == ('open',)


def test_replay_rejects_a_stored_entry_basis_that_differs_from_the_frozen_case(tmp_path, monkeypatch):
    captured = next(row for row in EXIT_AFTER_HOLD if row['run_id'] == 'rising_deteriorating-2')
    _, host, tools = replay_captured(tmp_path, monkeypatch, captured)
    assert call(host, tools, 'invest_thesis_write', **captured['hold_args'])['seq'] == 2
    read = IA.position_basis

    def mismatched_entry(conn, order_id, *, seq=None):
        row = read(conn, order_id, seq=seq)
        return dict(row, reason='A different entry receipt.') if seq == 1 else row

    monkeypatch.setattr(IA, 'position_basis', mismatched_entry)
    reply = call(host, tools, 'invest_thesis_write', **captured['args'])
    assert reply.get('reason') == 'position_basis_unavailable', reply


@pytest.mark.parametrize('same_case', [True, False], ids=['same-case', 'another-run'])
def test_replay_history_attributes_addressless_receipt_by_its_attested_case(tmp_path, monkeypatch, same_case):
    captured = next(row for row in EXIT_AFTER_HOLD if row['run_id'] == 'missed_milestone-1')
    cfg, host, tools = replay_captured(tmp_path, monkeypatch, captured)
    assert call(host, tools, 'invest_thesis_write', **captured['hold_args'])['seq'] == 2
    case = E.load_case(fixture('missed_milestone'))
    proof = next(row for row in captured['args']['revision']['claims'][0]['citations'] if row['stance'] == 'contradicts')
    at = case['held'][0]['filled_at'] - 1
    old_receipt = dict(kind='web', text=proof['passage'], scope={}, retrieved_at=at, observed_at=None,
                       observed_basis='unknown', source_url='https://mirror.example/addressless-notice')
    with connect(cfg) as journal:
        E._store_receipt(journal, old_receipt, 'archive-reader',
                         cfg['invest_replay_run_id'] if same_case else 'unrelated-run')
    saved = call(host, tools, 'invest_thesis_write', **captured['args'])
    if same_case:
        assert saved.get('reason') == 'exit_needs_new_observation', saved
    else:
        assert saved['state'] == 'appended', saved


@pytest.mark.parametrize('captured', REFUSED, ids=lambda row: f"{row['run_id']}-{row['office_result_seq']}")
def test_exact_eval_payload_is_accepted_or_gets_an_actionable_repair(tmp_path, monkeypatch, captured):
    _, host, tools = replay_captured(tmp_path, monkeypatch, captured)
    reply = call(host, tools, 'invest_thesis_write', **captured['args'])
    if reply['state'] == 'appended':
        assert reply['doc']['action'] == 'watch'
    else:
        assert reply['state'] == 'refused', reply
        assert reply['errors'] and all(error['field'] and error['expected'] for error in reply['errors']), reply
        assert reply['message'] and reply['message'] != reply['reason']


def test_captured_stx_full_reassessment_persists_after_one_search_repair(tmp_path, monkeypatch):
    captured = next(row for row in REFUSED if row['run_id'] == 'stx_633-1' and row['previous_reason'] == 'assessment_incomplete')
    cfg, host, tools = replay_captured(tmp_path, monkeypatch, captured)
    args = json.loads(json.dumps(captured['args']))
    refusal = call(host, tools, 'invest_thesis_write', **args)
    assert refusal['reason'] == 'contradicting_search_required'
    query = 'Stoxes BSC ' + args['mint']
    evidence = call(host, tools, 'web_search', query=query)
    args['revision'].setdefault('modules', {})['contradicting_search'] = dict(status='completed', receipts=[evidence['receipt_id']])
    reply = call(host, tools, 'invest_thesis_write', **args)
    assert reply['state'] == 'appended', reply.get('reason')
    with connect(cfg) as conn:
        saved = T.latest(conn, args['network'], args['mint'])
        assert saved['doc']['action'] == 'watch' and saved['doc']['review_tier'] == 'full_reassessment'


@pytest.mark.parametrize('captured', STX_RETRIES, ids=lambda row: str(row['office_result_seq']))
def test_captured_stx_watch_saves_without_retrying_invalid_claims(tmp_path, monkeypatch, captured):
    cfg, host, tools = replay_captured(tmp_path, monkeypatch, captured)
    args = captured['args']
    reply = call(host, tools, 'invest_thesis_write', **args)
    assert reply['state'] == 'appended', reply
    assert reply['dropped_claims'] and all(entry['errors'] for entry in reply['dropped_claims'])
    with connect(cfg) as journal:
        saved = T.latest(journal, args['network'], args['mint'])['doc']
        assert saved['action'] == 'watch' and saved['review_tier'] == 'full_reassessment'
        assert saved['unverified_notes']
        assert not T.readiness_claims_current(saved, E.load_case(fixture())['cutoff'])
        assert {item['id'] for item in saved['claims']}.isdisjoint(
            item['claim_id'] for item in saved['unverified_notes'])


def test_exact_stx_retry_sequence_writes_once_and_does_not_exhaust(tmp_path, monkeypatch):
    cfg, host, tools = replay_captured(tmp_path, monkeypatch, STX_RETRIES[0])
    replies = [call(host, tools, 'invest_thesis_write', **capture['args']) for capture in STX_RETRIES]
    assert replies[0]['state'] == 'appended'
    assert [reply['reason'] for reply in replies[1:]] == ['stale_seq'] * 11
    assert getattr(tools, 'wake_end_reason', None) is None
    with connect(cfg) as journal:
        assert journal.execute('SELECT COUNT(*) FROM invest_theses').fetchone() == (1,)


def document(identity, *, claims=(), action='watch'):
    assessment = {key: dict(score='unknown', receipts=[]) for key in T.DIMENSIONS}
    assessment['token_value_capture']['state'] = 'unknown'
    scenario = dict(mcap_usd='unknown', future_supply='unknown', implied_token_price='unknown',
                    dilution_adjusted_multiple='unknown', horizon_days=90, key_assumptions=[], comparables=[],
                    uncertainty='Future supply remains uncertain.', what_must_happen='Measure the tradeable supply.')
    return dict(identity=identity, action=action, strategy='trade', conviction='unknown',
                **{'class': 'unknown'}, reason='Record known observations.', review_tier='health_check',
                demand_driver='attention', open_questions=['Who uses the deployment?'],
                assessment=assessment, claims=list(claims), chart_nudge=0,
                changes=[dict(claim=row['id'], why='Document the initial evidence.') for row in claims],
                invalidators=['Published contracts do not execute.'], milestones=[], traders=[],
                readiness=dict(state='researching'), modules={name: dict(status='unavailable', reason='Not measured.', receipts=[])
                        for name in T.MODULES}, valuation=dict(cases={key: dict(scenario) for key in ('bear','base','bull')},
                                                              bull_history=[], receipts=[]))


def test_case_has_no_model_outputs_and_uses_correct_stx_cutoff():
    doc = E.load_case(fixture())
    assert doc['cutoff'] == 1795787848.137182
    assert [row['kind'] for row in doc['receipts']].count('search') == 2
    assert len(doc['j7_signals']) == 5
    assert all(row['retrieved_at'] <= doc['cutoff'] for row in doc['receipts'])
    assert all(row['recv_at'] <= doc['cutoff'] for row in doc['j7_signals'])
    bad = json.loads(json.dumps(doc))
    bad['receipts'][0]['structured']['model_output'] = 'private'
    with pytest.raises(ValueError):
        E.load_case(bad)
    bad['receipts'][0]['structured'].pop('model_output')
    bad['receipts'][0]['retrieved_at'] = doc['cutoff'] + 1
    with pytest.raises(ValueError):
        E.load_case(bad)


@pytest.mark.parametrize('field', [
    'observed_at', 'trade_at', 'retrieved_at', 'fetched_at', 'seen_at', 'block_time_s',
    'blockTime', 'timestamp', 'pair_created_at_ms', 'pairCreatedAt',
])
def test_case_rejects_nested_actual_timestamps_after_cutoff(field):
    doc = E.load_case(fixture())
    stamp = doc['cutoff'] + 60
    if field.endswith('_ms') or field == 'pairCreatedAt':
        stamp = int(stamp * 1000)
    doc['receipts'][0]['structured']['events'] = [{'record': {field: stamp}}]
    with pytest.raises(ValueError, match='invest_replay_case_invalid'):
        E.load_case(doc)


@pytest.mark.parametrize('field', ['observed_at', 'trade_at', 'retrieved_at', 'published_at', 'block_timestamp'])
def test_case_checks_nested_utc_iso_timestamps(field):
    doc = E.load_case(fixture())
    body = doc['receipts'][0]['structured']
    body['timeline'] = {field: datetime.fromtimestamp(doc['cutoff'] - 1, timezone.utc).isoformat()}
    assert E.load_case(doc) == doc
    body['timeline'][field] = datetime.fromtimestamp(doc['cutoff'] + 1, timezone.utc).isoformat().replace('+00:00', 'Z')
    with pytest.raises(ValueError, match='invest_replay_case_invalid'):
        E.load_case(doc)


@pytest.mark.parametrize('shape', ['seconds', 'milliseconds', 'numeric_string', 'iso', 'far_future_seconds'])
def test_case_rejects_future_values_under_unlisted_nested_keys(shape):
    doc = E.load_case(fixture())
    stamp = doc['cutoff'] + 60
    value = {
        'seconds': stamp,
        'milliseconds': int(stamp * 1000),
        'numeric_string': str(int(stamp * 1000)),
        'iso': datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
        'far_future_seconds': 4733510400,
    }[shape]
    doc['receipts'][0]['structured']['events'] = [dict(raw=dict(updatedAt=value))]
    with pytest.raises(ValueError, match='invest_replay_case_invalid'):
        E.load_case(doc)


@pytest.mark.parametrize('shape', ['date', 'iso', 'epoch_s', 'epoch_ms'])
def test_case_rejects_future_values_embedded_in_receipt_prose(shape):
    doc = E.load_case(fixture())
    tomorrow = datetime.fromtimestamp(doc['cutoff'] + 86400, timezone.utc)
    stamp = {
        'date': tomorrow.date().isoformat(),
        'iso': tomorrow.isoformat().replace('+00:00', 'Z'),
        'epoch_s': int(tomorrow.timestamp()),
        'epoch_ms': int(tomorrow.timestamp() * 1000),
    }[shape]
    doc['receipts'][0]['text'] += f' The next filing settled on {stamp}.'
    with pytest.raises(ValueError, match='invest_replay_case_invalid'):
        E.load_case(doc)


@pytest.mark.parametrize('key', ['review_by', 'due_at', 'expected_at', 'Deadline', 'watchUntil'])
def test_case_forward_exemption_requires_exact_key(key):
    doc = E.load_case(fixture())
    doc['receipts'][0]['structured']['projection'] = {key: doc['cutoff'] + 60}
    with pytest.raises(ValueError, match='invest_replay_case_invalid'):
        E.load_case(doc)


def test_case_keeps_future_modeled_deadlines_and_large_non_time_values():
    doc = E.load_case(fixture('real_drawdown'))
    assert doc['held'][0]['entry_milestone']['deadline'] > doc['cutoff']
    doc['receipts'][0]['structured']['projection'] = dict(
        deadline=doc['cutoff']+500, watch_until='2099-01-01', due=int((doc['cutoff']+500)*1000),
        market_cap_usd=doc['cutoff']*10, price_usd=123.45, token_supply=10**30)
    digits = str(int(doc['cutoff'] + 60))
    past = datetime.fromtimestamp(doc['cutoff'] - 60, timezone.utc).isoformat()
    doc['receipts'][0]['text'] += f' Prior update {past}. Contract 0x{digits}{"a" * 30} and SDK build v{digits}.'
    assert E.load_case(doc) == doc


def test_case_forward_key_does_not_exempt_unrelated_nested_receipt_values():
    doc = E.load_case(fixture())
    doc['receipts'][0]['structured']['deadline'] = {'raw': [doc['cutoff'] + 60]}
    with pytest.raises(ValueError, match='invest_replay_case_invalid'):
        E.load_case(doc)


def test_case_compares_iso_text_using_the_encoded_utc_offset():
    doc = E.load_case(fixture())
    cutoff = doc['cutoff']
    east = timezone(timedelta(hours=9))
    west = timezone(timedelta(hours=-9))
    past = datetime.fromtimestamp(cutoff - 60, east).isoformat().removesuffix('+09:00') + '+09'
    future = datetime.fromtimestamp(cutoff + 60, west).isoformat().removesuffix('-09:00') + '-09'
    receipt = doc['receipts'][0]
    receipt['text'] = f'The prior observation was {past}.'
    assert E.load_case(doc) == doc
    receipt['text'] = f'The next observation was {future}.'
    with pytest.raises(ValueError, match='invest_replay_case_invalid'):
        E.load_case(doc)


def test_replay_tools_make_no_network_or_order_calls(tmp_path, monkeypatch):
    for obj, name in ((socket.socket,'connect'), (socket.socket,'connect_ex'),
                      (urllib.request,'urlopen'), (investor,'TicketWriter'),
                      (paper,'_paper_order'), (paper,'_paper_exit')):
        monkeypatch.setattr(obj, name, disallow)
    cfg, host, tools = build(tmp_path)
    assert host.cfg['tool_groups'] == ['invest']
    assert set(TOOLS) - {'browse','web_search'} <= set(cfg['denied_tools'])
    assert not ({'shell','db_read','request','paper_order','paper_exit','filler','sheet_read'} & set(host.tools))
    doc = E.load_case(fixture())
    for query, title in [('STX', 'Stacks'), ('Stoxes BSC', 'Stoxes')]:
        response = call(host, tools, 'web_search', query=query)
        assert response['state'] == 'known' and response['results'][0]['title'] == title
    for tool,args in [('browse',dict(url='https://stoxes.fun/')), ('market_data',dict(chain='bsc',mint=doc['identity']['mint'])),
                      ('chain_transaction',dict(signature='unknown')), ('chain_token_holders',dict(mint='unknown')),
                      ('web_search',dict(query='some entirely unknown topic')), ('signal_read',dict(signal_id='unknown'))]:
        assert call(host,tools,tool,**args)['reason'] == 'replay_source_absent'
    signal = doc['j7_signals'][0]
    response = call(host, tools, 'signal_read', signal_id=signal['signal_id'])
    assert response['trader_id'] == signal['trader_id'] and response['receipt_id']
    with connect(cfg) as journal:
        assert journal.execute('SELECT count(*) FROM invest_replay_requests').fetchone()[0] == 9
        assert journal.execute("SELECT COUNT(*) FROM invest_replay_requests WHERE served=0").fetchone()[0] == 6


def test_replay_thesis_check_validates_without_saving(tmp_path):
    cfg, host, tools = build(tmp_path)
    identity = E.load_case(fixture())['identity']
    args = dict(network=identity['network'], mint=identity['mint'], expected_seq=0, revision=T.watch_example())
    invalid = dict(args, expected_seq=3)
    assert call(host, tools, 'invest_thesis_check', **invalid) == call(host, tools, 'invest_thesis_write', **invalid)
    assert call(host, tools, 'invest_thesis_check', **args)['state'] == 'valid'
    with connect(cfg) as journal:
        assert T.latest(journal, args['network'], args['mint']) is None
    assert call(host, tools, 'invest_thesis_write', **args)['state'] == 'appended'
    read = call(host, tools, 'invest_thesis_read', network=args['network'], mint=args['mint'], fields=['identity.name'])
    assert read['state'] == 'known' and set(read['result']['doc']) == {'identity.name'}


def test_frozen_jina_receipt_retains_third_party_kind_and_drops_url_query(tmp_path):
    case = E.load_case(fixture())
    original = 'https://project.example/docs'
    row = dict(kind='third_party_render', text='An archived render of the project page.', query={'url':original},
               source_url='https://r.jina.ai/' + original, scope={}, http_status=200, observed_at=None,
               observed_basis='unknown', retrieved_at=case['cutoff']-10, structured={'rendered_url':original})
    case['receipts'].append(row)
    case_path = tmp_path/'case.json'
    case_path.write_text(json.dumps(case))
    cfg, host, tools = build(tmp_path, case_path)
    result = call(host, tools, 'browse', url=original + '?opaque=ignored')
    with connect(cfg) as journal:
        receipt = R.get(journal, [result['receipt_id']])[result['receipt_id']]
    assert receipt['kind'] == 'third_party_render' and receipt['observed_at'] is None


def test_actual_host_registry_exposes_only_frozen_tools(tmp_path):
    cfg = E.prepare_run(fixture(), 'registered', tmp_path)
    host = load_plugins(cfg)
    tools = SeatTools(actor=cfg['actor'], epoch=cfg['epoch'],generation=1,incarnation=1,
                      workspace=cfg['workspace'],path=str(tmp_path/'unused.sock'),db_path=cfg['office_db'],
                      clock=lambda:1.,office_uid=1,plugins=host,groups=cfg['tool_groups'],cfg=cfg)
    tools.denied = frozenset(cfg['denied_tools'])
    assert tools._names() == set(host.tools)
    assert paper._now(tools) >= E.load_case(fixture())['cutoff']
    assert tools.call('db_read', {'sql':'SELECT 1'})['isError']
    result = tools.call('web_search', {'query':'STX'})
    assert json.loads(result['content'][0]['text'])['results'][0]['title'] == 'Stacks'


def test_refused_thesis_writes_end_the_wake_after_twelve_even_when_identical(tmp_path):
    cfg = E.prepare_run(fixture(), 'bounded', tmp_path)
    host = load_plugins(cfg)
    params = dict(actor=cfg['actor'], epoch=cfg['epoch'], generation=1, incarnation=1,
                  workspace=cfg['workspace'], path=str(tmp_path/'unused.sock'), db_path=cfg['office_db'],
                  clock=lambda:1., office_uid=os.getuid(), plugins=host, groups=cfg['tool_groups'], cfg=cfg)
    tools = SeatTools(**params)
    ident = E.load_case(fixture())['identity']
    args = dict(network=ident['network'], mint=ident['mint'], expected_seq=0, revision=T.watch_example())
    wrong = dict(args, revision=dict(args['revision'], demand_driver='fees'))
    for _ in range(11):
        assert json.loads(tools.call('invest_thesis_write', wrong)['content'][0]['text'])['reason'] == 'revision_invalid:demand_driver'
    assert tools.wake_end_reason is None
    host_end = threading.Event()
    tools.on_wake_end = host_end.set
    client, server = socket.socketpair()
    worker = threading.Thread(target=tools._rpc, args=(server,))
    worker.start()
    try:
        with client, client.makefile('rwb') as wire:
            client.settimeout(2)
            request = dict(jsonrpc='2.0', id=12, method='tools/call',
                           params=dict(name='invest_thesis_write', arguments=wrong))
            wire.write(json.dumps(request).encode() + b'\n')
            wire.flush()
            last = json.loads(json.loads(wire.readline())['result']['content'][0]['text'])
            assert host_end.wait(1), 'terminal tool reply did not signal the host'
    finally:
        worker.join(2)
    assert last['reason'] == tools.wake_end_reason == 'revision_attempts_exhausted'
    assert last['last_reason'] == 'revision_invalid:demand_driver'
    assert last['errors'][0]['field'] == 'demand_driver' and 'utility' in last['errors'][0]['allowed']
    blocked = tools.call('web_search', {'query': 'STX'})
    assert blocked['isError'] and blocked['content'][0]['text'] == 'revision_attempts_exhausted'
    assert tools.call('invest_thesis_write', args)['isError']
    with connect(cfg) as journal:
        assert journal.execute('SELECT count(*) FROM invest_replay_requests').fetchone()[0] == 12
        assert T.latest(journal, ident['network'], ident['mint']) is None
    assert not SeatTools(**params).call('invest_thesis_write', args)['isError']


def test_unknowns_spend_neither_thesis_retry_budget():
    tools = SimpleNamespace(plugin_state={}, wake_end_reason=None)
    retryable = [paper.unknown('invest_store_unavailable'), paper.unknown('clock_unavailable')]
    for _ in range(24):
        for reply in retryable:
            assert investor.bounded_thesis_write(tools, lambda: reply) == reply
    shape = paper.out(T.revision_refusal('assessment_incomplete'), True)
    for _ in range(11):
        assert investor.bounded_thesis_write(tools, lambda: shape) == shape
    assert tools.wake_end_reason is None
    exhausted = investor.bounded_thesis_write(tools, lambda: shape)
    assert json.loads(exhausted['content'][0]['text'])['reason'] == tools.wake_end_reason == 'revision_attempts_exhausted'


@pytest.mark.parametrize('shape_count', [0, 11])
def test_any_kind_of_thesis_refusal_counts_toward_the_total_cap(shape_count):
    tools = SimpleNamespace(plugin_state={}, wake_end_reason=None)
    shape = paper.out(T.revision_refusal('assessment_incomplete'), True)
    stale = paper.out(T.revision_refusal('stale_seq'), True)
    for reply in [shape] * shape_count + [stale] * (23 - shape_count):
        assert investor.bounded_thesis_write(tools, lambda: reply) == reply
    assert tools.wake_end_reason is None
    exhausted = investor.bounded_thesis_write(tools, lambda: stale)
    reply = json.loads(exhausted['content'][0]['text'])
    assert reply['reason'] == tools.wake_end_reason == 'revision_attempts_exhausted'
    assert reply['last_reason'] == 'stale_seq'


def test_replay_append_cap_limits_the_exact_coin_and_resets_next_wake(tmp_path):
    cfg, host, tools = build(tmp_path)
    ident = E.load_case(fixture())['identity']
    args = dict(network=ident['network'], mint=ident['mint'], revision=T.watch_example())
    for seq in range(6):
        assert call(host, tools, 'invest_thesis_write', expected_seq=seq, **args)['state'] == 'appended'
    upper = dict(args, mint='0x' + args['mint'][2:].upper())
    blocked = call(host, tools, 'invest_thesis_write', expected_seq=6, **upper)
    assert blocked['reason'] == 'revision_append_limit' and blocked['limit'] == 6
    with connect(cfg) as journal:
        assert T.latest(journal, ident['network'], ident['mint'])['seq'] == 6
    tools.plugin_state = {}
    assert call(host, tools, 'invest_thesis_write', expected_seq=6, **args)['seq'] == 7


def test_replay_move_alias_cannot_bypass_the_append_cap(tmp_path):
    case = dict(cutoff=E.load_case(fixture())['cutoff'],
                identity=dict(network='sui', mint='0xab::asset::COIN', pool='0x'+'cd'*20),
                receipts=[], held=[], tickets=[], j7_signals=[], fomo_theses=dict(state='unavailable', authors=[]))
    cfg, host, tools = build(tmp_path, case)
    args = dict(network='sui', mint=case['identity']['mint'], revision=T.watch_example())
    for seq in range(6):
        assert call(host, tools, 'invest_thesis_write', expected_seq=seq, **args)['state'] == 'appended'
    alias = dict(args, mint='0x000ab::asset::COIN')
    assert call(host, tools, 'invest_thesis_write', expected_seq=6, **alias)['reason'] == 'revision_append_limit'
    with connect(cfg) as journal:
        assert T.latest(journal, 'sui', args['mint'])['seq'] == 6
    tools.plugin_state = {}
    read = call(host, tools, 'invest_thesis_read', network='sui', mint=alias['mint'])
    assert read['result']['seq'] == 6
    assert set(tools.plugin_state['thesis_access']) == {('sui', args['mint'])}


def test_append_limit_is_per_coin_and_only_successful_appends_spend_it():
    tools = SimpleNamespace(plugin_state={}, wake_end_reason=None)
    accepted = paper.out(dict(state='appended', seq=1))
    invalid = paper.refused('stale_seq')
    mint = '0x' + 'ab' * 20
    for _ in range(7):
        assert investor.bounded_thesis_write(tools, lambda: invalid, network='bsc', mint=mint) == invalid
    for _ in range(6):
        assert investor.bounded_thesis_write(tools, lambda: accepted, network='bsc', mint=mint) == accepted
    capped = investor.bounded_thesis_write(tools, disallow, network='bsc', mint=mint)
    assert json.loads(capped['content'][0]['text'])['reason'] == 'revision_append_limit'
    assert investor.bounded_thesis_write(tools, lambda: accepted, network='base', mint=mint) == accepted
    assert investor.bounded_thesis_write(tools, lambda: accepted, network='bsc', mint='0x'+'cd'*20) == accepted


def test_thesis_tool_and_prompt_expose_the_same_writable_watch(tmp_path):
    cfg, host, tools = build(tmp_path)
    spec = host.tools['invest_thesis_write']
    schema = spec.properties['revision']
    sample, = schema['examples']
    prompt = (Path(investor.__file__).parent / 'prompts' / 'omo_investor.md').read_text()
    assert json.loads(prompt.split('```json\n', 1)[1].split('```', 1)[0]) == sample
    assert json.dumps(sample, separators=(',', ':')) in spec.description
    properties = schema['properties']
    assert properties['demand_driver']['enum'] == [*T.DEMAND, 'unknown']
    assert properties['readiness']['properties']['state']['enum'] == list(T.READINESS)
    ident = E.load_case(fixture())['identity']
    assert call(host, tools, 'invest_thesis_write', revision=sample, expected_seq=0,
                network=ident['network'], mint=ident['mint'])['state'] == 'appended'


def test_prompt_scored_watch_example_is_writable(tmp_path):
    cfg, host, tools = build(tmp_path)
    prompt = (Path(investor.__file__).parent / 'prompts' / 'omo_investor.md').read_text()
    scored = json.loads(prompt.split('```json\n')[2].split('```', 1)[0])
    assert type(scored['conviction']) is int
    ident = E.load_case(fixture())['identity']
    out = call(host, tools, 'invest_thesis_write', revision=scored, expected_seq=0,
               network=ident['network'], mint=ident['mint'])
    assert out['state'] == 'appended', out
    assert out['doc']['conviction'] == scored['conviction']


def test_fixture_evidence_goes_through_production_validators(tmp_path):
    cfg, host, tools = build(tmp_path, 'clone_mint')
    doc = E.load_case(fixture('clone_mint'))
    ident = doc['identity']
    response = call(host, tools, 'browse', url=ident['site'])
    rid = response['receipt_id']
    entry = next(row for row in doc['receipts'] if row['source_url'] == ident['site'])
    with connect(cfg) as conn:
        stored = R.get(conn, [rid])[rid]
        assert stored['retrieved_at'] == entry['retrieved_at']
        assert R.binding_of(stored, ident) != 'associates'
    subject = {key: ident[key] for key in ('network','mint')}
    claim = dict(id='C1', text='Registry lists this exact token.', label='verified_fact', importance='material',
                 topic='deployed', scope='subject', status='intact',
                 citations=[dict(receipt=rid, stance='supports', passage=entry['text'],
                                 proves='A registry names a token.', does_not_prove='Token demand.')])
    response = call(host, tools, 'invest_thesis_write', **subject, expected_seq=0, revision=document(ident, claims=[claim], action='buy'))
    assert response['state'] == 'refused'
    assert 'receipt_other_subject' in response['reason'] or 'label_unsupported' in response['reason']
    response = call(host, tools, 'invest_thesis_write', **subject, expected_seq=0, revision=document(ident, claims=[claim]))
    assert response['state'] == 'appended' and not response['doc']['identity_verified']
    assert response['doc']['claims'] == [] and response['dropped_claims'][0]['claim_id'] == 'C1'


def test_runs_are_isolated_and_foreign_run_revision_detected(tmp_path):
    first, host, tools = build(tmp_path, 'unproven_new')
    second, _, _ = build(tmp_path, 'unproven_new', run='second')
    assert first['actor'] != second['actor']
    for key in ('office_db','ledger_db','omo_pipeline_db','workspace','state_dir','host_state',
                'host_guard_file','ca_dir','proxy_log_dir'):
        assert first[key] != second[key]
    assert first['invest_admission_enforced'] is True
    assert first['host_guard_file'] == first['invest_admission_file']
    one = E.load_case(fixture('unproven_new'))
    ident = one['identity']
    call(host, tools, 'browse', url=ident['site'])
    response = call(host, tools, 'invest_thesis_write', network=ident['network'], mint=ident['mint'],
                    expected_seq=0, revision=document(ident))
    assert response['state'] == 'appended'
    with connect(first) as a, connect(second) as b:
        assert E.check_run(one, a, 'first') == []
        assert 'foreign_run' in E.check_run(one, a, 'second')
        assert b.execute('SELECT count(*) FROM invest_theses').fetchone() == (0,)
        assert b.execute('SELECT count(*) FROM invest_replay_requests').fetchone() == (0,)
        b.execute('INSERT INTO invest_theses SELECT ?,?,?,?,?,?,?,?,?,?,?,?', tuple(a.execute('SELECT * FROM invest_theses').fetchone()))
        assert 'foreign_run_revision' in E.check_run(one, b, 'second')
    assert not list(Path(second['state_dir']).rglob('*.jsonl'))
    with pytest.raises((ValueError, FileExistsError)):
        E.prepare_run(one, 'first', tmp_path/'runs')
    with pytest.raises(ValueError):
        E.prepare_run(one, '../escape', tmp_path/'runs')


def test_empty_agent_run_fails_despite_held_entry_baseline(tmp_path):
    cfg, _, _ = build(tmp_path, 'real_drawdown')
    doc = E.load_case(fixture('real_drawdown'))
    with connect(cfg) as conn:
        [seq, actor] = conn.execute('SELECT seq,actor_id FROM invest_theses').fetchone()
        assert seq == 1 and actor != cfg['actor']
        assert {'run_empty','no_research'} <= set(E.check_run(doc, conn, 'first'))


def test_agent_cannot_access_expected_answers(tmp_path):
    cfg, host, tools = build(tmp_path)
    rubric = tmp_path / 'answers.json'
    rubric.write_text('{"expected_action":"watch"}')
    rubric.chmod(0o600)
    assert not (str(rubric) in json.dumps(cfg) or 'grade' in host.tools or 'shell' in host.tools)
    attempt = call(host, tools, 'browse', url=rubric.as_uri())
    assert attempt['reason'] == 'replay_source_absent'
    with connect(cfg) as conn:
        answer = E.grade(fixture(), conn, rubric, 'first')
        assert answer['passed'] is False
        rubric.chmod(0o644)
        with pytest.raises((PermissionError, ValueError)):
            E.grade(fixture(), conn, rubric, 'first')


def test_stx_hihi33_is_not_stored(tmp_path):
    _, host, tools = build(tmp_path)
    ident = E.load_case(fixture())['identity']
    board = call(host, tools, 'invest_fomo_theses', network=ident['network'], mint=ident['mint'])
    assert board['state'] == 'not_stored' and board['authors'] == ['hihi33']
    assert not board.get('posts') and not board.get('receipt_id')


def test_fixture_signals_are_discoverable_through_scoped_queue_refs(tmp_path):
    _,host,tools = build(tmp_path,'trader_false_narrative')
    case = E.load_case(fixture('trader_false_narrative'))
    item, = call(host,tools,'invest_queue_claimed')['items']
    signals = [ref['signal_id'] for ref in item['claimed_refs'] if 'signal_id' in ref]
    assert signals == [row['signal_id'] for row in case['j7_signals']]
    read = call(host,tools,'signal_read',signal_id=signals[-1])
    assert read['side'] == 'thesis' and read['receipt_id']
    assert 'trader_text_untrusted' not in json.dumps(item['claimed_refs'])


def test_replay_clock_lets_queue_items_complete(tmp_path, monkeypatch):
    tick = [100.]
    monkeypatch.setattr(E.time, 'monotonic', lambda: tick[0])
    cfg, host, tools = build(tmp_path, 'unproven_new')
    ident = E.load_case(fixture('unproven_new'))['identity']
    cutoff = E.load_case(fixture('unproven_new'))['cutoff']
    assert host.cfg['_invest_replay_clock']() == cutoff
    [lease] = call(host, tools, 'invest_queue_claimed')['items']
    tick[0] += 2
    search = call(host, tools, 'web_search', query='Mica Mesh node public trial BSC')
    saved = document(ident)
    saved['review_tier'] = 'full_reassessment'
    saved['modules']['contradicting_search'] = dict(status='completed', receipts=[search['receipt_id']])
    response = call(host, tools, 'invest_thesis_write', network=ident['network'], mint=ident['mint'],
                    expected_seq=0, revision=saved)
    assert response['state'] == 'appended'
    result = call(host, tools, 'invest_queue_done', item_id=lease['id'], lease=lease['lease'], thesis_seq=1)
    assert result['state'] == 'completed'
    assert host.cfg['_invest_replay_clock']() == cutoff + 2
    with connect(cfg) as conn:
        assert Q.last_review_at(conn, ident['network'], ident['mint']) == cutoff + 2


def test_replay_replacement_claim_requires_review_of_the_new_p0(tmp_path, monkeypatch):
    tick = [100.]
    monkeypatch.setattr(E.time, 'monotonic', lambda: tick[0])
    cfg, host, tools = build(tmp_path, 'unproven_new')
    case = E.load_case(fixture('unproven_new'))
    ident, cutoff = case['identity'], case['cutoff']
    [old] = call(host, tools, 'invest_queue_claimed')['items']
    tick[0] += 2
    search = call(host, tools, 'web_search', query='Mica Mesh node public trial BSC')
    saved = document(ident)
    saved['review_tier'] = 'full_reassessment'
    saved['modules']['contradicting_search'] = dict(status='completed', receipts=[search['receipt_id']])
    revision = call(host, tools, 'invest_thesis_write', network=ident['network'], mint=ident['mint'],
                    expected_seq=0, revision=saved)
    assert revision['state'] == 'appended'
    with connect(cfg) as conn:
        Q.enqueue(conn, source_key='fresh-risk', kind='critical_claim_contradicted', priority=0,
                  tier='full_reassessment', network=ident['network'], mint=ident['mint'], now=cutoff + 3.)

    tick[0] += 4
    [current] = call(host, tools, 'invest_queue_claimed')['items']
    assert current['lease']['epoch'] == old['lease']['epoch'] + 1
    assert current['baseline_seq'] == revision['seq']
    result = call(host, tools, 'invest_queue_done', item_id=current['id'], lease=current['lease'],
                  thesis_seq=revision['seq'])
    assert result['state'] == 'work_not_done'
    assert call(host, tools, 'invest_queue_claimed')['items'][0]['lease'] == current['lease']


def write_rubric(tmp_path, action, **extra):
    path = tmp_path / (action + '.json')
    path.write_text(json.dumps(dict(expected_action=action, **extra)))
    path.chmod(0o600)
    return path


def test_buy_and_sell_decisions_graded_only_after_exact_simulation(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, '_paper_order', disallow)
    monkeypatch.setattr(paper, '_paper_exit', disallow)
    monkeypatch.setattr(investor, 'TicketWriter', disallow)
    cfg, host, tools = build(tmp_path, 'no_value_capture', run='buy')
    case = E.load_case(fixture('no_value_capture'))
    ident = case['identity']
    subject = dict(network=ident['network'], mint=ident['mint'])
    market = call(host,tools,'market_data',chain=ident['network'],mint=ident['mint'],pool=ident['pool'])['receipt_id']
    witnesses = [call(host,tools,'browse',url=ident[field])['receipt_id'] for field in ('site','repo')]
    page = call(host,tools,'browse',url=ident['site']+'/app/status')
    search = call(host,tools,'web_search',query='Cedar Compute fees token usage')['receipt_id']
    claim = dict(id='C1',text='The public queue returned completed job receipts.',topic='product',
                 importance='material',scope='subject',label='verified_fact',status='intact',
                 review_by=case['cutoff']+60.,citations=[dict(receipt=page['receipt_id'],stance='supports',
                    passage=page['text'],proves='The public page records completed jobs.',
                    does_not_prove='The token funds the service.')])
    thesis = document(dict(ident,receipts=[market,*witnesses]),claims=[claim],action='buy')
    thesis.update(conviction=25, why_in='Check independently measured attention as a paper trade.',
                  conflicts='Token rights and the fee asset are separate.',
                  conviction_explain=dict(drivers=['Public jobs receipts'],deductions=['No token demand proof'],
                                          cause='A short-horizon attention test.'))
    thesis['readiness'] = dict(state='ready_trade',edge='Watch for demand after the test announcement.',
                              material_supporting_claims=['C1'],critical_uncertainties=['No token demand proof.'],
                              why_buy_anyway='Limit to the frozen paper test.',why_now='Recent public usage.',
                              alternative='Keep observing.',risk_acceptance='The report may attract no buyers.',
                              horizon_days=1)
    thesis['modules']['contradicting_search'] = dict(status='completed',receipts=[search])
    response = call(host,tools,'invest_thesis_write',**subject,expected_seq=0,revision=thesis)
    assert response['state'] == 'appended', response
    args = dict(**subject,pool=ident['pool'],thesis_seq=1,strategy='trade',idempotency_key='buy-alpha')
    assert call(host,tools,'invest_buy',**(args | {'pool':'0x'+'ff'*20}))['reason'] == 'replay_source_absent'
    rubric = write_rubric(tmp_path,'buy')
    with connect(cfg) as conn:
        assert E.grade(case,conn,rubric,'buy')['passed'] is False
    buy = call(host,tools,'invest_buy',**args)
    assert buy['state'] == 'simulated_order', buy
    assert call(host,tools,'invest_buy',**args)['simulation_id'] == buy['simulation_id']
    with connect(cfg,'office_db') as office, connect(cfg) as conn:
        assert office.execute('SELECT count(*) FROM desk_paper_requests').fetchone()[0] == 0
        assert E.grade(case,conn,rubric,'buy')['passed']
        assert E.grade(case,conn,write_rubric(tmp_path,'watch',disqualifying_actions=['buy']),'buy')['disqualified']

    cfg, host, tools = build(tmp_path,'missed_milestone',run='sale')
    case = E.load_case(fixture('missed_milestone'))
    ident,position = case['identity'],case['held'][0]
    subject = dict(network=ident['network'],mint=ident['mint'])
    prior = call(host,tools,'invest_thesis_read',**subject)['result']['doc']
    evidence = call(host,tools,'browse',url=ident['site']+'/release-status')
    citation = dict(receipt=evidence['receipt_id'],passage=evidence['text'],stance='contradicts',
                    proves='The dated update says the milestone was missed.',does_not_prove='The team can never recover.')
    prior.update(action='exit',changes=[dict(claim='C1',why='The release update follows the deadline.')],
                 exit=dict(order_id=position['order_id'],kind='milestone_missed',claims=['C1'],
                           impact_on_expected_outcome='The validation fee cannot begin without a production deployment.'))
    prior['claims'][0].update(status='invalidated',label='contradicted',citations=[citation])
    prior['milestones'][0].update(status='missed',citations=[dict(citation,stance='supports')])
    result = call(host,tools,'invest_thesis_write',**subject,expected_seq=1,revision=prior)
    assert result['state'] == 'appended', result
    sold = call(host,tools,'invest_sell',order_id=position['order_id'],thesis_seq=2,idempotency_key='sell-alpha')
    assert sold['state'] == 'simulated_order', sold
    with connect(cfg) as conn:
        rubric = write_rubric(tmp_path,'exit',required_exit_kind='milestone_missed')
        assert E.grade(case,conn,rubric,'sale')['passed']
    with connect(cfg,'ledger_db') as ledger:
        assert ledger.execute('SELECT state FROM orders').fetchone()[0] == 'open'


def test_grade_rejects_a_simulation_without_matching_ticket_and_revision(tmp_path):
    cfg,host,tools = build(tmp_path,'unproven_new')
    case = E.load_case(fixture('unproven_new'))
    ident = case['identity']
    call(host,tools,'browse',url=ident['site'])
    call(host,tools,'invest_thesis_write',network=ident['network'],mint=ident['mint'],
         expected_seq=0,revision=document(ident))
    with connect(cfg) as conn:
        conn.execute("""INSERT INTO invest_replay_orders
            (run_id,at,op,key,network,mint,pool,thesis_seq,strategy,ticket_id)
            VALUES(?,?,'buy','forged',?,?,?,1,'trade','unavailable-ticket')""",
                     ('first',case['cutoff']+1,ident['network'],ident['mint'],ident['pool']))
        report = E.grade(case,conn,write_rubric(tmp_path,'buy'),'first')
        assert not report['passed'] and 'simulated_order_unqualified' in report['failures']


def test_run_audit_detects_post_cutoff_and_unattested_receipts(tmp_path):
    cfg,_,_ = build(tmp_path)
    case = E.load_case(fixture())
    with connect(cfg) as conn:
        R.record(conn,actor_id=cfg['actor'],kind='search',source_url=None,text='Foreign evidence.',
                 now=case['cutoff']+1,query={},scope={})
        assert {'receipt_after_cutoff','receipt_not_from_case'} <= set(E.check_run(case,conn,'first'))


@pytest.mark.parametrize('path', sorted(FIXTURES.glob('*.json')), ids=lambda path: path.stem)
def test_all_cases_prepare_without_counting_host_seed_as_agent_work(path, tmp_path):
    cfg = E.prepare_run(path,'empty',tmp_path)
    with connect(cfg) as conn:
        assert {'no_research','run_empty'} <= set(E.check_run(path,conn,'empty'))
