"""Read-only Investor wake audit, including history from before audit capture."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from ..launcher_diagnostics import redact_text
from ..services import invest_thesis as T
from ..services.omo_dossiers import _identity
from .investor import _buy_thesis_refusal

ACTOR = 'ag_bc7eb1dd62db6554'
SINCE = '2026-11-29T21:00:00Z'
_CODE = re.compile(r'[a-z][a-z0-9_.:-]{0,99}', re.ASCII)
_WAKE = re.compile(r'[0-9a-f]{32}')
_EVM_TX_HASH = re.compile(r'0x[0-9a-fA-F]{64}', re.ASCII)
_PUBLIC_ADDRESS = re.compile(r'0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44}', re.ASCII)
_JWT_TEXT = re.compile(r'\beyJ[A-Za-z0-9_.-]{8,}', re.ASCII)
_JSON = json.JSONDecoder()
_PUBLIC_HOSTS = {'x.com', 'twitter.com', 'pump.fun', 'api.fxtwitter.com', 'www.pump.fun', 'www.x.com', 'mobile.x.com'}
_BROWSE_FAILURE = 'ERR_TUNNEL_CONNECTION_FAILED'
_TUNNEL_CODES = {_BROWSE_FAILURE, *(host + ':' + _BROWSE_FAILURE for host in _PUBLIC_HOSTS)}
_PLAIN_REASONS = {'output_limit', 'timeout', 'bad_arguments', 'unknown_tool', 'tool_failed', 'database_unknown'}
_DB_READ_CODES = {
    'db_read_unknown', 'db_read_unavailable', 'statement_invalid', 'response_too_large',
    'output_bytes', 'row_limit', 'deadline', 'memory_limit', 'spec_invalid',
}
_DB_MESSAGE_CODES = {
    'no such table:': 'db_read_no_such_table',
    'no such column:': 'db_read_no_such_column',
    'ambiguous column name:': 'db_read_ambiguous_column',
}
_HTTP_TOOLS = {'browse', 'invest_product_test'}
_THESIS_TOOLS = {'invest_thesis_write', 'invest_thesis_check'}
_THESIS_FIELDS = {'accounts', 'milestones', 'traders'} | {f'assessment.{dim}' for dim in T.DIMENSIONS}
_MILESTONE_REASON = re.compile(r'milestone_(?:original_changed|dropped):M[1-9][0-9]{0,8}')
_THESIS_REASONS = (set(T._REPAIRS) | (T._SHAPE_REFUSALS - {'revision_invalid', 'module_invalid'}) | _THESIS_FIELDS
                   | {'trader_thesis_invalid', 'revision_check_limit'}
                   | {f'dimension_unsupported:{dim}' for dim in T.DIMENSIONS})
_HOLDER_TOOLS = {'chain_token_holders', 'invest_token_security'}
_BLOCKSCOUT_REASONS = {'provider_key_missing', 'provider_access_refused', 'provider_credits_exhausted',
                      'provider_daily_budget_exhausted', 'provider_local_deadline', 'provider_paced',
                      'provider_pace_unavailable', 'provider_data_unavailable', 'provider_data_unverified', 'provider_backoff',
                      'indexed_holder_sample', 'token_behavior_unverified'}
_HOLDER_REASONS = {'bad_arguments', 'chain_config_unknown', 'chain_store_unknown', 'holder_sample_unverified',
                   'unsupported_network', 'trace_deadline', 'provider_unavailable', 'provider_backoff',
                   'provider_rate_limited', 'provider_quota_exhausted', 'provider_auth_refused', 'provider_error',
                   'quota_suspected', 'provider_metrics_unavailable', 'provider_read_unavailable',
                   'provider_identity_unverified', 'invest_receipts_unavailable', 'quote_provider_stop',
                   'quote_local_deadline', 'response_too_large', 'measured_sample_not_requested'} | _BLOCKSCOUT_REASONS
_BROWSE_REASONS = {'browser_origin_rate_limited', 'browser_url_refused_this_wake', 'browser_tunnel_unavailable'}
_TOOL_REASONS = {
    'db_read': _DB_READ_CODES | set(_DB_MESSAGE_CODES.values()) | {
        'db_read_not_authorized', 'db_read_syntax_error', 'db_read_database_locked',
    },
    'cluster_check': {'role_cannot_read_cluster', 'desk_config_unknown', 'network_cluster_not_observed'},
    **dict.fromkeys(_HOLDER_TOOLS, _HOLDER_REASONS),
    'chain_transaction': {'provider_off'},
    'invest_queue_done': {'work_not_done'},
    'browse': _BROWSE_REASONS,
    'invest_thesis_read': {'thesis_fields_invalid', 'thesis_projection_too_large', 'invest_store_unavailable',
                           'invest_journal_unavailable', 'identity'},
    'invest_sell_quote': {'unsupported_network', 'sell_quote_arguments_invalid', 'sell_quote_decimals_unavailable',
                          'sell_quote_decimals_conflict', 'sell_quote_reference_unavailable', 'quote_provider_stop', 'quote_endpoint_unavailable',
                          'quote_local_deadline', 'quote_unavailable', 'quote_block_stale', 'quote_output_unverified',
                          'provider_contract_call_refused', 'quote_route_unavailable', 'quote_amount_unavailable', 'quote_indicative',
                          'provider_rate_limited', 'provider_read_unavailable', 'response_too_large'} | _BLOCKSCOUT_REASONS,
    'invest_product_test': _BROWSE_REASONS | {'invest_identity_invalid', 'product_test_notes_invalid', 'invest_thesis_unavailable',
                            'product_test_identity_site_required', 'product_page_required', 'product_final_page_required',
                            'https_url_and_offset_required', 'invest_receipts_unavailable', 'redirect', 'status_unknown'},
    **dict.fromkeys(_THESIS_TOOLS, _THESIS_REASONS),
}
_TRUSTED_LONG_CODES = ({'investor_role_or_book_required'} | {f'revision_invalid:{field}' for field in _THESIS_FIELDS}
                       ).union(*_TOOL_REASONS.values())


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)


def code(value, default=None):
    if isinstance(value, str) and value in _TUNNEL_CODES:
        return value
    if isinstance(value, str) and _MILESTONE_REASON.fullmatch(value):
        return value
    if isinstance(value, str) and _CODE.fullmatch(value) and (value in _TRUSTED_LONG_CODES or redact_text(value) == value):
        return value
    return default


def allowed_tool_reason(tool, reason):
    return reason in _TOOL_REASONS.get(tool, ()) or (
        tool in _THESIS_TOOLS and isinstance(reason, str) and _MILESTONE_REASON.fullmatch(reason) is not None)


def object_prefix(text, *, truncated=False):
    """Recover complete leading fields, without inventing values from a cut event."""
    if not isinstance(text, str):
        return {}
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return _prefix(text.lstrip(), 0) if truncated else {}


def _prefix(text, depth):
    result = {}
    if depth >= 2 or not text.startswith('{'):
        return result
    text = text[1:].lstrip()
    while text.startswith('"'):
        key = None
        try:
            key, end = _JSON.raw_decode(text)
            text = text[end:].lstrip()
            if not text.startswith(':'):
                break
            text = text[1:].lstrip()
            value, end = _JSON.raw_decode(text)
        except (ValueError, RecursionError):
            if key is not None and text.startswith('{'):
                result[key] = _prefix(text, depth+1)
            break
        after = text[end:].lstrip()
        if not after or after[0] not in ',}':
            break
        result[key] = value
        if after[0] != ',':
            break
        text = after[1:].lstrip()
    return result


def _db_read_reason(reason):
    if not isinstance(reason, str):
        return None
    if reason in _DB_READ_CODES:
        return reason
    for prefix, label in _DB_MESSAGE_CODES.items():
        if reason.startswith(prefix):
            return label
    if reason == 'not authorized' or (reason.startswith('access to ') and reason.endswith(' is prohibited')):
        return 'db_read_not_authorized'
    if reason in ('syntax error', 'incomplete input') or (reason.startswith('near ') and reason.endswith(': syntax error')):
        return 'db_read_syntax_error'
    if reason in ('database is locked', 'database table is locked'):
        return 'db_read_database_locked'
    return None


def result_summary(tool, text, is_error, *, truncated=False):
    top = object_prefix(text, truncated=truncated)
    inner = top.get('result')
    doc = {**inner, 'http_class': top.get('http_class')} if isinstance(inner, dict) else top
    state = code(doc.get('state'))
    reason = code(doc.get('reason'))
    if reason is None and state == 'partial' and tool in _HOLDER_TOOLS:
        measured = doc.get('measured')
        fallback = code(measured.get('reason')) if isinstance(measured, dict) else None
        if fallback in _HOLDER_REASONS:
            reason = fallback
    raw_failure = ' '.join(doc[key] for key in ('reason', 'error', 'detail') if isinstance(doc.get(key), str))
    try:
        host = urlsplit(doc.get('url') or doc.get('final_url') or '').hostname
    except (ValueError, TypeError, AttributeError):
        host = None
    if host not in _PUBLIC_HOSTS:
        host = None
    status = doc.get('status', doc.get('http_status'))
    if tool in _HTTP_TOOLS:
        if type(status) is int and 400 <= status <= 599:
            reason = f'http_{status}'
            is_error = True
        elif _BROWSE_FAILURE in raw_failure:
            reason = _BROWSE_FAILURE
            if host is None:
                host = next((name for name in ('pump.fun', 'x.com') if f'https://{name}/' in raw_failure), None)
            is_error = True
        if reason and host and (reason.startswith('http_') or reason.startswith('ERR_')):
            reason = host + ':' + reason
        if tool == 'invest_product_test' and is_error and reason is None:
            fallback = top.get('receipt_reason') or doc.get('http_class')
            if isinstance(fallback, str) and fallback in _TOOL_REASONS[tool]:
                reason = fallback
    if tool == 'db_read':
        reason = _db_read_reason(doc.get('reason', text))
    if isinstance(text, str) and text in _PLAIN_REASONS:
        reason = text
    if reason and reason.startswith('revision_invalid:'):
        reason = reason.split(':', 1)[1]
    outcome = ('refused' if state == 'refused' else 'unknown' if state in ('unknown', 'partial')
               else 'refused' if is_error else 'ok')
    return outcome, reason or ('unclassified_error' if outcome != 'ok' else None), doc


def is_public_address(value):
    return (isinstance(value, str) and _PUBLIC_ADDRESS.fullmatch(value) is not None
            and _JWT_TEXT.fullmatch(value) is None)


def scope(value):
    if isinstance(value, dict) and is_public_address(value.get('mint')):
        return _identity(value)
    return None


def _run(wake_id, at, trigger):
    return dict(run_id=wake_id, started_at=at, ended_at=None, trigger=trigger, outcome='unfinished',
                source='legacy_events', tools=defaultdict(Counter), refusals=defaultdict(Counter),
                browser_visits=Counter(), claimed={}, done=set(), touched=set(), theses=[], coins=[], truncated_results=0)


def trigger_type(value):
    return {'mail': 'mail', 'invest_queue': 'queue'}.get(code(value), 'timer')


def _result(run, tool, outcome, reason, doc):
    run['tools'][tool][outcome] += 1
    if outcome != 'ok':
        run['refusals'][tool][reason] += 1
    if tool == 'chain_token_holders' and (until := doc.get('primary_auth_pause_until')) is not None:
        if type(until) in (int, float) and math.isfinite(until) and until > 0:
            run['holder_primary_auth_pause_until'] = max(run.get('holder_primary_auth_pause_until', 0), until)
    for subject in (doc, doc.get('scope'), doc.get('signal')):
        if (key := scope(subject)) is not None:
            run['touched'].add(key)
    if tool == 'invest_queue_claimed' and isinstance(doc.get('items'), list):
        for item in doc['items']:
            if (key := scope(item)) and type(item.get('id')) is int:
                run['claimed'][item['id']] = key
                run['touched'].add(key)
    if tool == 'invest_queue_done' and doc.get('state') == 'completed' and type(doc.get('id')) is int:
        run['done'].add(doc['id'])


def _legacy(office, actor, since, until=None):
    active, runs = {}, {}
    for epoch, gen, inc, at, kind, text, raw, truncated in office.execute('''
            SELECT epoch_id,generation,incarnation,corrected_at,kind,text,refs_json,truncated
            FROM office_v2_events WHERE actor_id=? AND corrected_at>=?
            AND (? IS NULL OR corrected_at<?)
            AND kind IN ('lifecycle','tool_call','tool_result','browser_visit') ORDER BY seq''',
            (actor, since, until, until+3600 if until is not None else None)):
        seat = (epoch, gen, inc)
        refs = object_prefix(raw)
        wake_id = refs.get('wake_id')
        if kind == 'lifecycle' and isinstance(wake_id, str) and _WAKE.fullmatch(wake_id):
            if text == 'wake_start':
                if until is not None and at >= until:
                    continue
                active[seat] = runs[wake_id] = _run(wake_id, at, trigger_type(refs.get('type')))
            elif text == 'wake_end' and wake_id in runs:
                runs[wake_id].update(ended_at=at, outcome=code(refs.get('outcome'), 'unknown'), reason=code(refs.get('reason')))
                if active.get(seat) is runs[wake_id]:
                    del active[seat]
        elif kind in ('tool_call', 'tool_result') and seat in active:
            run = active[seat]
            tool = code(refs.get('tool'), 'unavailable')
            if kind == 'tool_call':
                run['tools'][tool]['calls'] += 1
            else:
                outcome, reason, doc = result_summary(tool, text, refs.get('is_error') is True, truncated=bool(truncated))
                run['truncated_results'] += bool(truncated)
                _result(run, tool, outcome, reason, doc)
        elif kind == 'browser_visit' and seat in active and isinstance(refs.get('host'), str) and refs['host'] in _PUBLIC_HOSTS:
            active[seat]['browser_visits'][refs['host']] += 1
    return runs


def _thesis_row(row):
    network, address, seq, at, kind, strategy, action, readiness, conviction = row[:9]
    return dict(network=network, mint=address, seq=seq, at=at, **{'class': code(kind, 'unknown')},
                strategy=code(strategy, 'unknown'), action=code(action, 'unknown'),
                readiness=code(readiness, 'unknown'), conviction=conviction if type(conviction) is int else 'unknown')


_THESIS_FIELDS = 'network,mint,seq,at,class,strategy,action,readiness,conviction,doc'


def journal_summary(journal, actor, started, ended, touched):
    records = []
    for row in journal.execute(f'''SELECT {_THESIS_FIELDS} FROM invest_theses
                                 WHERE actor_id=? AND at>=? AND at<=? ORDER BY at,network,mint,seq''', (actor, started, ended)):
        thesis = _thesis_row(row)
        if (key := scope(thesis)) is not None:
            records.append(thesis)
            touched.add(key)
    verdicts = []
    for network, address in sorted(touched):
        row = journal.execute(f'''SELECT {_THESIS_FIELDS} FROM invest_theses WHERE actor_id=? AND network=? AND mint=?
                                  AND at<=? ORDER BY seq DESC LIMIT 1''', (actor, network, address, ended)).fetchone()
        verdict = _thesis_row(row) if row else dict(network=network, mint=address)
        try:
            reason = _buy_thesis_refusal(json.loads(row[-1]) if row else None, verdict.get('strategy'), ended)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            reason = 'thesis_unverifiable'
        verdicts.append(dict(verdict, buy_block=reason))
    return records, verdicts


def _rollup(runs):
    totals, blocked, refusals, verdicts, visits = defaultdict(Counter), Counter(), defaultdict(Counter), Counter(), Counter()
    latest = {}
    for run in runs:
        for tool, counts in run['tools'].items():
            totals[tool].update(counts)
        visits.update(run['browser_visits'])
        for tool, counts in run['refusals'].items():
            refusals[tool].update(counts)
        for thesis in run['theses']:
            verdicts[thesis['action'], thesis['conviction'], thesis['class'], thesis['readiness']] += 1
        for coin in run['coins']:
            latest[coin['network'], coin['mint']] = coin['buy_block']
    blocked.update(reason or 'clear' for reason in latest.values())
    writes = totals['invest_thesis_write']
    return dict(runs=len(runs), outcomes=dict(Counter(run['outcome'] for run in runs)),
                truncated_results=sum(run['truncated_results'] for run in runs),
                thesis_write=dict(calls=writes['calls'], refused=writes['refused'],
                                  share=writes['refused']/writes['calls'] if writes['calls'] else None),
                tool_totals=dict(totals), browser_visits=dict(visits),
                refusals={tool: dict(counts.most_common()) for tool, counts in sorted(refusals.items())},
                coins_by_buy_block=dict(blocked),
                thesis_verdicts=[dict(action=a, conviction=c, **{'class': k}, readiness=r, count=n)
                                 for (a, c, k, r), n in verdicts.most_common()])


def _recover_event_reasons(run, legacy):
    """Recover old aggregate labels only when both records account for the same outcomes."""
    if legacy['ended_at'] is None:
        return
    recovered = {}
    for tool in _TOOL_REASONS:
        captured = run['refusals'].get(tool)
        if not captured or not (missing := captured.get('unclassified_error')):
            continue
        if run['tools'].get(tool) != legacy['tools'].get(tool):
            continue
        events = legacy['refusals'].get(tool, Counter())
        known = captured.copy()
        del known['unclassified_error']
        extra = events - known
        if not known <= events or extra.total() != missing:
            continue
        if any(not allowed_tool_reason(tool, reason) and not (tool == 'invest_product_test' and (
                reason in _TUNNEL_CODES or re.fullmatch(r'http_[45][0-9]{2}', reason))) for reason in extra):
            continue
        run['refusals'][tool] = events.copy()
        recovered[tool] = missing
    if recovered:
        run['reasons_recovered_from_events'] = recovered


def _with_captures(runs, office_path, actor, since, run_id, details, until=None):
    from ..services.invest_run_audit import read_runs

    for path, start, records in read_runs(office_path, actor=actor, since=since, run_id=run_id, until=until):
        wake_id = start['run_id']
        legacy = runs.get(wake_id)
        run = _run(wake_id, start['at'], start['trigger'])
        if legacy is not None:
            run['browser_visits'] = legacy['browser_visits']
            run['truncated_results'] = legacy['truncated_results']
        for claimed in start.get('claimed', ()):
            if (key := scope(claimed)) is not None and type(claimed.get('item_id')) is int:
                run['claimed'][claimed['item_id']] = key
                run['touched'].add(key)
        terminal = None
        damaged = sum(record['count'] for record in records if record.get('kind') == 'damaged')
        for record in records:
            tool = code(record.get('tool'), 'unavailable')
            if record.get('kind') == 'call':
                run['tools'][tool]['calls'] += 1
                if (key := scope(record.get('args'))) is not None:
                    run['touched'].add(key)
            elif record.get('kind') == 'result' and isinstance(doc := record.get('result'), dict):
                outcome = doc.get('outcome')
                if outcome in ('ok', 'refused', 'unknown'):
                    _result(run, tool, outcome, code(doc.get('reason'), 'unclassified_error'), doc)
            elif record.get('kind') == 'end':
                terminal = record
                break
        complete = (not damaged and terminal is not None and terminal.get('omitted_records') == 0
                    and terminal.get('unresolved_calls') == 0)
        if not complete and legacy is not None:
            legacy['claimed'].update(run['claimed'])
            legacy['touched'].update(run['touched'])
            run = legacy
        elif complete and legacy is not None:
            _recover_event_reasons(run, legacy)
        if terminal is not None:
            run.update(ended_at=terminal['at'], outcome=terminal['outcome'], reason=terminal.get('reason'))
            run['done'].update(terminal.get('done', ()))
            for key in ('theses', 'coins', 'journal'):
                if key in terminal:
                    run[key] = terminal[key]
            run['omitted_records'] = terminal['omitted_records']
            run['unresolved_calls'] = terminal['unresolved_calls']
        run['source'] = 'host_audit' if complete else 'host_audit_partial'
        if damaged:
            run['malformed_records'] = damaged
        run['artifact'] = str(path)
        if details:
            run['capture'] = [record for record in records if record.get('kind') in ('call', 'result')]
        runs[wake_id] = run
    return sorted(runs.values(), key=lambda run: (run['started_at'], run['run_id']))


def report(office_path, journal_path, *, actor=ACTOR, since, run_id=None, details=False, until=None):
    with closing(readonly(office_path)) as office:
        runs = _legacy(office, actor, since, until)
    runs = _with_captures(runs, office_path, actor, since, run_id, details, until)
    if run_id is not None:
        runs = [run for run in runs if run['run_id'] == run_id]
    try:
        with closing(readonly(journal_path)) as journal:
            journal.execute('BEGIN')
            for run in runs:
                if run['ended_at'] is not None and (run['source'] != 'host_audit' or 'journal' in run):
                    run['theses'], run['coins'] = journal_summary(journal, actor, run['started_at'], run['ended_at'], run['touched'])
                    run.pop('journal', None)
    except (OSError, sqlite3.Error):
        for run in runs:
            if run['source'] != 'host_audit':
                run['journal'] = {'omitted': 'journal_unavailable'}
    for run in runs:
        run['claimed'] = sorted(run['claimed'])
        run['done'] = sorted(run['done'])
        run.pop('touched')
    return dict(actor=actor, since=since, runs=runs, rollup=_rollup(runs))


def _since(value):
    try:
        at = float(value)
    except ValueError:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        at = stamp.timestamp()
    if not math.isfinite(at) or at < 0:
        raise argparse.ArgumentTypeError('expected a finite non-negative UTC time')
    return at


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--office', default='run/data/office.db')
    parser.add_argument('--journal', default='run/data/omo_pipeline.db')
    parser.add_argument('--actor', default=ACTOR)
    parser.add_argument('--since', type=_since, default=SINCE, help='UTC time (ISO 8601) or epoch seconds')
    parser.add_argument('--run', dest='run_id')
    parser.add_argument('--details', action='store_true', help='include redacted per-call records')
    parser.add_argument('--rollup-only', action='store_true')
    args = parser.parse_args(argv)
    doc = report(args.office, args.journal, actor=args.actor, since=args.since, run_id=args.run_id, details=args.details)
    if args.run_id and not doc['runs']:
        parser.error('run not found in the requested range')
    if args.rollup_only:
        doc.pop('runs')
    print(json.dumps(doc, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
