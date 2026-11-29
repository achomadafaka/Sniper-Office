"""Classify explicit provider limit errors, never generated output items."""

import re


_CODES = frozenset(('usage_limit_reached', 'usage_limit_exceeded', 'usage_exhausted', 'rate_limit_exceeded',
                    'insufficient_quota', 'billing_hard_limit_reached', 'subscription_sharing_usage_limit_exceeded'))
TERMINAL_EVENTS = ('error', 'turn.failed', 'response.failed')
_MESSAGE_MAX = 4096
_MESSAGE = re.compile(r'\b(?:unexpected status|http(?: status)?)\s{0,8}[:=]?\s{0,8}429\b'
                      r'|\busage_limit_reached\b|\busage limit (?:has been )?(?:reached|exceeded)\b'
                      r'|\b(?:hit|reached|exceeded) (?:your|the) (?:chatgpt )?usage limit\b', re.IGNORECASE)


def is_limit_error(event, *, http_error=False):
    if not isinstance(event, dict):
        return False
    if http_error and event.get('type') not in TERMINAL_EVENTS:
        fields = (event.get('error'), event.get('detail'))
    else:
        if event.get('type') not in TERMINAL_EVENTS:
            return False
        response = event.get('response')
        response_fields = (response.get('error'), response.get('detail')) if isinstance(response, dict) else ()
        fields = (event, *response_fields)
    for _ in range(4):
        nested = []
        for part in fields:
            if not isinstance(part, dict):
                continue
            if any(part.get(key) in (429, '429') for key in ('status', 'status_code')):
                return True
            if any(isinstance(part.get(key), str) and part[key] in _CODES for key in ('code', 'type')):
                return True
            if isinstance(part.get('message'), str) and _MESSAGE.search(part['message'][:_MESSAGE_MAX]):
                return True
            nested.extend((part.get('error'), part.get('detail')))
        if not nested:
            break
        fields = nested
    return False
