"""Single Claude decision in the normal Office harness, with no tool sockets."""
import asyncio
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


async def reason(doc):
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, __version__, query
    from sniper_office.seat_child import CLI

    options = ClaudeAgentOptions(cli_path=CLI, model=doc['model'], tools=[], setting_sources=[],
                                 strict_mcp_config=True, mcp_servers={}, allowed_tools=[],
                                 system_prompt=doc['system'], max_turns=1,
                                 env=dict(seat_forward.start(), HOME='/opt/workspace'))
    assistant_text = []
    result = None
    prompt = image_prompt(doc['prompt'], doc['images']) if doc.get('images') else doc['prompt']
    async for message in query(prompt=prompt, options=options):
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


if __name__ == '__main__':
    try:
        doc = json.loads(sys.stdin.readline())
        result = asyncio.run(asyncio.wait_for(reason(doc), timeout=doc['deadline_s']))
    except TimeoutError:
        result = dict(reason='model_timeout')
    except Exception as exc:
        result = dict(reason=claude_seat_auth.exception_reason(exc) or 'model_child_' + type(exc).__name__)
    print(json.dumps(result or dict(reason='model_result_missing'), allow_nan=False), flush=True)
