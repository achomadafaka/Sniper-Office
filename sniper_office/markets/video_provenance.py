"""Explicit chart provenance for Video Lab rules and their replay receipts."""

import json
import re


_TIMEFRAME = re.compile(r'(?:[1-9][0-9]{0,2}[smhdw]|tick|multiple)\Z')
_LABELLED = re.compile(r'\b(?:source|video|chart|execution|entry)\s+timeframe\s*(?:[:=]|\bis\b)\s*'
                       r'([1-9][0-9]{0,2})\s*-?\s*(s|m|h|d|w|seconds?|minutes?|hours?|days?|weeks?)\b', re.I)
_ALTERNATE = re.compile(r'\s*(?:\bor\b|\band\b|[/,+])\s*[1-9][0-9]{0,2}\s*-?\s*[smhdw]', re.I)


def timeframe(value):
    if value is None or isinstance(value, str) and _TIMEFRAME.fullmatch(value):
        return value
    raise ValueError('source_timeframe must be a compact interval such as 5m, 1h, tick, or multiple')


def metadata(raw):
    try:
        fields = json.loads(raw) if raw else {}
    except (TypeError, ValueError, RecursionError):
        return {}
    return fields if isinstance(fields, dict) else {}


def rule_timeframe(raw, rule_text):
    try:
        if saved := timeframe(metadata(raw).get('source_timeframe')):
            return saved
    except ValueError:
        pass
    text = rule_text or ''
    positions = list(_LABELLED.finditer(text))
    if any(_ALTERNATE.match(text, match.end()) for match in positions):
        return 'multiple'
    matches = {match[1] + match[2][0].lower() for match in positions}
    return matches.pop() if len(matches) == 1 else 'multiple' if matches else None
