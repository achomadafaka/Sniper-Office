"""Single Claude decision in the normal Office harness, with no tool sockets."""
import asyncio
from contextlib import aclosing
import json
import sys

sys.path.insert(0, '/opt/release')

from sniper_office import claude_seat_auth, seat_forward


async def image_prompt(prompt, images):
    content = [dict(type='text', text=prompt)]
    for image in images:
        content.append(dict(type='text', text=image['label']))
        content.append(dict(type='image', source=dict(type='base64', media_type=image['media_type'],
                                                      data=image['data_b64'])))
    yield dict(type='user', session_id='', message=dict(role='user', content=content), parent_tool_use_id=None)


async def _stream(doc, observed):
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, __version__, query
    from sniper_office.seat_child import CLI

    options = ClaudeAgentOptions(cli_path=CLI, model=doc['model'], tools=[], setting_sources=[],
                                 strict_mcp_config=True, mcp_servers={}, allowed_tools=[],
                                 system_prompt=doc['system'], max_turns=1, include_partial_messages=True,
                                 env=dict(seat_forward.start(), HOME='/opt/workspace',
                                          API_TIMEOUT_MS=str(int(doc['ceiling_s'] * 1000))))
    assistant_text = []
    result = None
    prompt = image_prompt(doc['prompt'], doc['images']) if doc.get('images') else doc['prompt']
    async with aclosing(query(prompt=prompt, options=options)) as stream:
        async for message in stream:
            observed()
            if isinstance(message, (AssistantMessage, ResultMessage)) and claude_seat_auth.message_reason(message):
                return dict(reason='claude_auth_failed')
            if isinstance(message, AssistantMessage):
                assistant_text.extend(block.text for block in message.content if type(block).__name__ == 'TextBlock')
            if isinstance(message, ResultMessage):
                text = message.result or ''.join(assistant_text)
                result = dict(text=text if not message.is_error and message.num_turns == 1 else None,
                              cost_usd=message.total_cost_usd, usage=message.usage, sdk_version=__version__,
                              session_id=message.session_id, result_id=getattr(message, 'uuid', None),
                              num_turns=message.num_turns, is_error=message.is_error)
    return result


def _failure(exc):
    return dict(reason=claude_seat_auth.exception_reason(exc) or 'model_child_' + type(exc).__name__)


class _WatchdogElapsed(TimeoutError):
    pass


async def reason(doc):
    # Production dispatch supplies the durable child contract alongside the
    # normal model request. Keep it in the prompt as untrusted research data;
    # never turn child fields into tools, credentials, or host authority.
    if doc.get('child_id') and not doc.get('prompt'):
        doc = dict(doc, prompt=json.dumps({
            'child_id': doc.get('child_id'), 'parent': doc.get('parent'),
            'objective': doc.get('objective'), 'context': doc.get('context', []),
            'permissions': doc.get('permissions', []), 'tool_groups': doc.get('tool_groups', []),
        }, sort_keys=True))
    doc.setdefault('model', 'claude-sonnet-4-5')
    doc.setdefault('system', 'Research only. Do not execute orders, sign, read credentials, write config, or administer the host.')
    loop = asyncio.get_running_loop()
    started = loop.time()
    stall_s = doc['stall_s']
    stall_at = started + stall_s
    ceiling_at = started + doc['ceiling_s']
    last_message = None
    watchdog = asyncio.timeout_at(min(stall_at, ceiling_at))

    def check(at):
        # An already queued SDK event can resume before the timer callback runs.
        if at >= min(stall_at, ceiling_at):
            raise _WatchdogElapsed

    def observed():
        nonlocal last_message, stall_at
        at = loop.time()
        check(at)
        last_message = at
        stall_at = last_message + stall_s
        watchdog.reschedule(min(stall_at, ceiling_at))

    ended_by = 'error'
    try:
        # Run the SDK iterator in the same task so cancellation also closes its subprocess.
        async with watchdog:
            result = await _stream(doc, observed)
            check(loop.time())
    except Exception as exc:
        if isinstance(exc, _WatchdogElapsed) or watchdog.expired():
            ended_by = 'ceiling' if ceiling_at <= stall_at else 'stall'
            result = dict(reason='model_' + ended_by)
        else:
            result = _failure(exc)
    else:
        if result is None:
            result = dict(reason='model_result_missing')
        elif 'reason' not in result:
            ended_by = 'result'
    ended = loop.time()
    result['model_timing'] = dict(ended_by=ended_by, duration_s=round(ended - started, 3),
                                  last_stream_message_age_s=None if last_message is None else round(ended - last_message, 3))
    return result


if __name__ == '__main__':
    try:
        doc = json.loads(sys.stdin.readline())
        result = asyncio.run(reason(doc))
    except Exception as exc:
        result = _failure(exc)
    print(json.dumps(result, allow_nan=False), flush=True)
