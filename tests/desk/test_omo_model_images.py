import asyncio
import base64
import io
import json
import runpy
import sys
import time
from types import SimpleNamespace

import pytest

from sniper_office.services import omo_model_child as child, omo_runtime as runtime

# A valid, small PNG keeps the test independent of matplotlib.
PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC'


def _chart(label='A'):
    return dict(model_symbol=label, label='BASE coin, 3 s old', media_type='image/png', data_b64=PNG)


def test_chart_payload_is_bounded_and_separate_from_json():
    rows = [dict(model_symbol=f'A{i}') for i in range(9)]
    package = dict(candidates=rows, charts=[_chart(x['model_symbol']) for x in rows])
    images, usage = runtime._chart_images(package, [])
    assert len(images) == 8 and usage['image_tokens'] == 8
    assert usage['image_bytes'] == 8 * len(base64.b64decode(PNG))
    assert PNG not in runtime.bounded_prompt(package)
    images, usage = runtime._chart_images(dict(package, follow_up={}), [])
    assert len(images) == usage['images_n'] == 1


def test_sdk_user_message_has_one_text_label_per_png():
    async def message():
        docs = [item async for item in child.image_prompt('text package', [
            dict(label='exact candidate A', media_type='image/png', data_b64=PNG)])]
        return docs[0]

    doc = asyncio.run(message())
    assert doc['type'] == 'user' and doc['message']['role'] == 'user'
    assert doc['message']['content'] == [
        dict(type='text', text='text package'),
        dict(type='text', text='exact candidate A'),
        dict(type='image', source=dict(type='base64', media_type='image/png', data=PNG)),
    ]


def test_model_child_drains_sdk_stream_after_result(monkeypatch):
    class AssistantMessage:
        pass

    class ResultMessage(SimpleNamespace):
        pass

    drained = []

    async def query(**kwargs):
        yield ResultMessage(result='{}', is_error=False, num_turns=1, total_cost_usd=0,
                            usage={}, session_id='test')
        drained.append(True)

    monkeypatch.setitem(sys.modules, 'claude_agent_sdk', SimpleNamespace(
        AssistantMessage=AssistantMessage, ResultMessage=ResultMessage, ClaudeAgentOptions=dict,
        __version__='offline', query=query))
    monkeypatch.setattr(child.seat_forward, 'start', lambda: {})
    monkeypatch.setattr(child.claude_seat_auth, 'message_reason', lambda message: None)

    async def reason():
        reply = await child.reason(dict(model='test', system='test', prompt='package', images=[_chart()],
                                        stall_s=120, ceiling_s=900))
        assert drained and reply['text'] == '{}'

    asyncio.run(reason())


@pytest.mark.parametrize(('case', 'expected'), [('slow', 'result'), ('silent', 'stall'), ('active', 'ceiling')])
def test_child_watchdog_tracks_any_sdk_message(monkeypatch, capsys, case, expected):
    class AssistantMessage:
        pass

    class ResultMessage(SimpleNamespace):
        pass

    options_seen = {}
    progress = []
    closed = []
    stall_s = 0.06 if case == 'silent' else 0.4
    ceiling_s = 0.12 if case == 'active' else 0.8

    async def query(*, prompt, options):
        options_seen.update(options)
        try:
            for index in range(8 if case == 'slow' else 50):
                await asyncio.sleep(0.02)
                progress.append(index)
                yield object()  # An SDK event that is neither assistant text nor a result.
                if case == 'silent':
                    await asyncio.Event().wait()
            yield ResultMessage(result='{}', is_error=False, num_turns=1, total_cost_usd=0,
                                usage={}, session_id='test')
        finally:
            closed.append(True)

    monkeypatch.setitem(sys.modules, 'claude_agent_sdk', SimpleNamespace(
        AssistantMessage=AssistantMessage, ResultMessage=ResultMessage, ClaudeAgentOptions=dict,
        __version__='offline', query=query))
    monkeypatch.setattr(child.seat_forward, 'start', lambda: {})
    monkeypatch.setattr(child.claude_seat_auth, 'message_reason', lambda message: None)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(dict(
        model='test', system='test', prompt='package', deadline_s=0.05, stall_s=stall_s, ceiling_s=ceiling_s))))
    runpy.run_path(child.__file__, run_name='__main__')
    reply = json.loads(capsys.readouterr().out)
    assert reply.get('reason') == (None if expected == 'result' else f'model_{expected}')
    assert options_seen['include_partial_messages'] is True
    assert options_seen['env']['API_TIMEOUT_MS'] == str(int(ceiling_s * 1000))
    assert closed
    timing = reply['model_timing']
    assert timing['ended_by'] == expected
    assert timing['duration_s'] > 0.05
    assert timing['last_stream_message_age_s'] is not None
    if case == 'silent':
        assert len(progress) == 1
        assert timing['last_stream_message_age_s'] >= stall_s
    if case == 'active':
        assert len(progress) >= 2
        assert timing['duration_s'] >= ceiling_s
        assert timing['last_stream_message_age_s'] < stall_s
    if case == 'slow':
        assert len(progress) == 8 and reply['text'] == '{}'


@pytest.mark.parametrize(('stall_s', 'ceiling_s', 'ended_by'), [(0.04, 0.8, 'stall'), (0.8, 0.04, 'ceiling')])
def test_child_rejects_a_message_queued_after_expiry(monkeypatch, stall_s, ceiling_s, ended_by):
    async def late_stream(doc, observed):
        observed()
        time.sleep(0.06)  # A queued event can resume before the timer callback gets CPU.
        observed()
        return dict(text='{}')

    monkeypatch.setattr(child, '_stream', late_stream)
    reply = asyncio.run(child.reason(dict(stall_s=stall_s, ceiling_s=ceiling_s)))
    assert reply['model_timing']['ended_by'] == ended_by
    assert reply['model_timing']['last_stream_message_age_s'] >= 0.06
    assert 'text' not in reply


def test_bad_or_unbound_charts_are_not_sent():
    bad = dict(_chart(), data_b64='not base64')
    dropped = []
    images, usage = runtime._chart_images(dict(candidates=[dict(model_symbol='A')],
                                              charts=[bad, _chart('B'), _chart()]), dropped)
    assert len(images) == usage['images_n'] == 1
    assert dropped == ['charts.A', 'charts.B']


def test_chart_labels_keep_the_full_candidate_identity():
    symbol = 'X' * 30
    rows = runtime._labels([dict(symbol=symbol, network='solana', mint=mint) for mint in ('A', 'B')])
    labels = [row['model_symbol'] for row in rows]
    images, _ = runtime._chart_images(dict(candidates=rows, charts=[_chart(label) for label in labels]), [])

    assert [image['label'] for image in images] == [f'Chart {label}: BASE coin, 3 s old' for label in labels]


def test_runtime_uses_stall_and_ceiling_config(tmp_path):
    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(actor='paper', role='omo', ledger_epoch='omo-1')))

    def build(**timing):
        return runtime.Runtime(dict(paper_seat_config=paper, model_seat=dict(actor='model', **timing)))

    default = build(wake_deadline_s=75)
    assert (default.stall_s, default.ceiling_s) == (120, 900)
    custom = build(stall_s=180, ceiling_s=1200)
    assert (custom.stall_s, custom.ceiling_s) == (180, 1200)
    for timing in (dict(stall_s=5), dict(ceiling_s=60), dict(ceiling_s=4000), dict(stall_s=True)):
        with pytest.raises(ValueError, match='invalid_omo_pipeline_bounds'):
            build(**timing)


def test_model_usage_records_images_without_charging_estimate_twice(monkeypatch):
    host = SimpleNamespace(model_cfg=dict(state_dir='state', epoch='e', generation=1, account_alias='a',
                                          per_wake_max=1000, absolute_ceiling=2000),
                           actor='omo', stall_s=110, ceiling_s=900, bridge=None)

    def unit_args(unit, *, runtime_s):
        assert runtime_s == 930
        return []

    monkeypatch.setattr(runtime.B, 'unit_args', unit_args)
    monkeypatch.setattr(runtime.B, 'harness_args', lambda *a, **k: [])
    monkeypatch.setattr(runtime.B, 'office_uid', lambda: 1)
    monkeypatch.setattr(runtime.T, 'stop_unit', lambda *a: True)
    monkeypatch.setattr(runtime.seat_host, 'scope_for', lambda *a: 'fixture')
    counters = dict(input_tokens=50, output_tokens=30, cache_creation_input_tokens=0, cache_read_input_tokens=0)

    timing = dict(ended_by='result', duration_s=140, last_stream_message_age_s=0.5)

    def run(argv, *, input_bytes, timeout_s, **kwargs):
        doc = json.loads(input_bytes)
        assert PNG not in doc['prompt']
        assert doc['images'][0]['data_b64'] == PNG
        assert (doc['stall_s'], doc['ceiling_s'], timeout_s) == (110, 900, 960)
        assert argv[:3] == ['--setenv', 'CLAUDE_CODE_STREAM_CLOSE_TIMEOUT', '900000']
        assert 'deadline_s' not in doc
        return dict(outcome='success', stdout=json.dumps(dict(text='{}', usage=counters, model_timing=timing)))

    def charge(quota, **kwargs):
        assert kwargs['counters'] == counters
        return dict(used=80, counters=counters)

    monkeypatch.setattr(runtime, 'run_child', run)
    monkeypatch.setattr(runtime.Q, 'record_wake', charge)
    reply = runtime.Runtime._reason(host, None, 'system', dict(candidates=[dict(model_symbol='A')],
                                                               charts=[_chart()]), 100)
    assert reply['model_timing'] == timing
    usage = reply['model_usage']
    assert usage['images_n'] == 1 and usage['image_tokens'] == 1
    assert usage['image_tokens_source'] == 'visual_estimate' and usage['charged_tokens'] == 80
