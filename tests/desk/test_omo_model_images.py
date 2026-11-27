import asyncio
import base64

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
    import sys
    from types import SimpleNamespace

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
        reply = await child.reason(dict(model='test', system='test', prompt='package', images=[_chart()]))
        assert drained and reply['text'] == '{}'

    asyncio.run(reason())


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


def test_model_usage_records_images_without_charging_estimate_twice(monkeypatch):
    import json
    from types import SimpleNamespace

    host = SimpleNamespace(model_cfg=dict(state_dir='state', epoch='e', generation=1, account_alias='a',
                                          per_wake_max=1000, absolute_ceiling=2000),
                           actor='omo', deadline=10, bridge=None)
    monkeypatch.setattr(runtime.B, 'unit_args', lambda *a, **k: [])
    monkeypatch.setattr(runtime.B, 'harness_args', lambda *a, **k: [])
    monkeypatch.setattr(runtime.B, 'office_uid', lambda: 1)
    monkeypatch.setattr(runtime.T, 'stop_unit', lambda *a: True)
    monkeypatch.setattr(runtime.seat_host, 'scope_for', lambda *a: 'fixture')
    counters = dict(input_tokens=50, output_tokens=30, cache_creation_input_tokens=0, cache_read_input_tokens=0)

    def run(argv, *, input_bytes, **kwargs):
        doc = json.loads(input_bytes)
        assert PNG not in doc['prompt']
        assert doc['images'][0]['data_b64'] == PNG
        return dict(outcome='success', stdout=json.dumps(dict(text='{}', usage=counters)))

    def charge(quota, **kwargs):
        assert kwargs['counters'] == counters
        return dict(used=80, counters=counters)

    monkeypatch.setattr(runtime, 'run_child', run)
    monkeypatch.setattr(runtime.Q, 'record_wake', charge)
    usage = runtime.Runtime._reason(host, None, 'system', dict(candidates=[dict(model_symbol='A')],
                                                               charts=[_chart()]), 100)['model_usage']
    assert usage['images_n'] == 1 and usage['image_tokens'] == 1
    assert usage['image_tokens_source'] == 'visual_estimate' and usage['charged_tokens'] == 80
