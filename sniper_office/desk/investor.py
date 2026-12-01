"""Investor Omo's paper book and host tools."""

from contextlib import closing, nullcontext
import json
import re
import sqlite3
from sys import float_info
from threading import Lock
from time import monotonic_ns

from ..ledger_voids import active_orders
from ..services import invest_auth as IA, invest_queue as Q, invest_thesis as T
from ..services import invest_traders as TR
from ..services.omo_dossiers import _identity
from ..store import canonical_json, write_transaction
from . import chains as CH, copydesk as CD, j7, j7_roster_audit, market as M, paper as P
from .candidate_tickets import TicketWriter
from .feed import finite

BUY_AGE_S = 3600.
SELL_AGE_S = 900.
IDENTITY_ANCHOR_MAX_AGE_S = 86400.
_RAW_TOOLS = ('paper_order', 'paper_exit', 'book_halt', 'feed_filter_set')
_POSITION_FIELDS = ('order_id', 'network', 'mint', 'pool', 'filled_at')
_THESIS_SHAPE_REFUSAL_LIMIT = 12
_THESIS_REFUSAL_LIMIT = 24
_THESIS_APPEND_LIMIT = 6
_THESIS_CHECK_LIMIT = 20
_THESIS_EXHAUSTED = 'revision_attempts_exhausted'
_THESIS_FIELD = re.compile(r'[a-z][a-z0-9_]{0,63}(?:\.(?:[a-z][a-z0-9_]{0,63}|[0-9]{1,2})){0,4}')
_THESIS_FIELDS_MAX = 8
_THESIS_PAGE_MAX = 20


def pricing_state(ledger_conn, order_id, now, *, max_age_s=300.):
    """Read pricing coverage from the order's own marks at the given clock."""
    if not finite(now) or not finite(max_age_s) or max_age_s < 0:
        raise ValueError('pricing_clock_invalid')
    latest = ledger_conn.execute('''SELECT at,price_usd FROM marks WHERE order_id=? AND at<=?
                                 ORDER BY at DESC,id DESC LIMIT 1''', (order_id, now)).fetchone()
    if latest is None:
        return 'unpriced'
    at, price = latest
    if finite(price) and price > 0:
        return 'priced' if now - at <= max_age_s else 'stale_price'
    previous = ledger_conn.execute('''SELECT 1 FROM marks
        WHERE order_id=? AND at<=? AND price_usd>0 AND price_usd<=? LIMIT 1''',
                                   (order_id, now, float_info.max)).fetchone()
    return 'stale_price' if previous else 'unpriced'


def _refusal(reason, **more):
    return dict(state='refused', reason=reason, **more)


def _call(tools, fn, *, write=False, check=False):
    try:
        if P.role_of(tools) != P.INVEST_ROLE or P.book_id(tools) != P.INVEST_BOOK:
            return P.refused('invest_role_required')
        now = P._now(tools)
        if now is None:
            return P.unknown('clock_unavailable')
        path = P.path_of(tools, 'omo_pipeline_db')
        if path is None:
            return P.unknown('invest_journal_unavailable')
        if check and not path.exists():
            conn = sqlite3.connect(':memory:')
        else:
            conn = sqlite3.connect(path, timeout=2.) if write else P.ro(path)
        with closing(conn):
            reply = fn(conn, now)
        if len(json.dumps(reply, default=str)) > P.MAX_OUTPUT:
            summary = {key: reply[key] for key in ('state', 'seq', 'reason', 'changed_claims', 'dropped_claims', 'deferred_urgent',
                       'reconcile_pending', 'reconcile_mismatch_count') if key in reply}
            if 'reconcile_mismatches' in reply:
                rows = reply['reconcile_mismatches']
                summary.update(reconcile_mismatches=rows[:5], reconcile_mismatches_limited=len(rows) > 5)
            if isinstance(reply.get('result'), dict) and 'seq' in reply['result']:
                summary['result'] = {key: reply['result'][key] for key in ('seq', 'at') if key in reply['result']}
            reply = dict(summary, limited=True, limit_reason='payload_too_large')
        return P.out(reply, reply['state'] in ('refused', 'unknown'))
    except (OSError, sqlite3.Error):
        return P.unknown('invest_store_unavailable')


def _token(network, mint, pool=None):
    return (CH.valid_chain(network) and isinstance(mint, str) and not mint.startswith('0X') and M._addr_ok(network, mint)
            and (pool is None or isinstance(pool, str) and M._addr_ok(network, pool)))


def _key(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and bool(value.strip())


def _seq(value):
    return type(value) is int and value > 0


def _ledger(tools):
    path = P.path_of(tools, 'ledger_db')
    if not path:
        raise sqlite3.OperationalError('invest_ledger_unavailable')
    return P.ro(path)


def _open_positions(ledger, *, order_id=None, network=None, mint=None):
    params = [P.INVEST_BOOK]
    extra = ''
    if order_id is not None:
        extra += ' AND o.order_id=?'
        params.append(order_id)
    if network is not None:
        extra += ' AND o.network_id=?'
        params.append(network)
    cursor = ledger.execute(f'''SELECT o.order_id,o.network_id,o.mint,o.pool,o.filled_at FROM orders o
        WHERE o.book_id=? AND o.state='open' AND {active_orders(ledger)}{extra}
        ORDER BY o.filled_at,o.order_id''', params)
    return [dict(zip(_POSITION_FIELDS, row)) for row in cursor if mint is None or CH.same_address(row[2], mint)]


def _owner(tools):
    return dict(actor_id=tools.actor, epoch_id=tools.epoch, incarnation=tools.incarnation, book_id=P.INVEST_BOOK)


def _reply(entry):
    decision = entry['decision']
    reply = dict(state=entry['state'], decision_id=entry['decision_id'], request_id=entry['request_id'],
                 thesis_seq=decision['thesis_seq'])
    if decision['op'] == 'buy':
        reply['ticket_id'] = decision['ticket_id']
    else:
        reply['order_id'] = decision['order_id']
    if entry.get('note'):
        reply['reason'] = entry['note']
    return reply


def _reconcile_actor(tools, conn, now):
    try:
        with closing(P.ro(tools.db_path)) as office, closing(_ledger(tools)) as ledger:
            return IA.reconcile(conn, office, ledger, now, actor_id=tools.actor)
    except (OSError, sqlite3.Error):
        return dict(state='unknown', reason='reconcile_unavailable')


def _reconcile_failure(report, *, network=None, mint=None):
    if report['state'] != 'known':
        return dict(state='unknown', reason='decision_reconcile_unavailable')
    if network is not None and any(row['network'] == network and CH.same_address(row['mint'], mint)
                                   for row in report['mismatches']):
        return dict(state='unknown', reason='decision_reconcile_mismatch')
    return None


def _recover(tools, conn, now, entry):
    report = _reconcile_actor(tools, conn, now)
    if report['state'] != 'known':
        return None
    if any(row['decision_id'] == entry['decision_id'] for row in report['mismatches']):
        return None
    return IA.get(conn, entry['decision_id'])


def _known_thesis(conn, network, mint, seq, now, *, age_s, action):
    latest = T.latest(conn, network, mint)
    if (latest is None or latest['seq'] != seq or not 0 <= now - latest['at'] <= age_s
            or latest['doc']['action'] != action):
        return None
    return latest['doc']


def _buy_thesis_refusal(doc, strategy, now):
    if doc is None:
        return 'buy_revision_required'
    state = 'ready_trade' if strategy == 'trade' else 'ready_invest'
    if doc['strategy'] != strategy or doc.get('readiness', {}).get('state') != state:
        return 'readiness_mismatch'
    if not doc.get('identity_verified') or not doc.get('identity_anchor_receipts'):
        return 'identity_unverified'
    anchor_at = doc.get('identity_anchor_at')
    if not finite(anchor_at) or not 0 <= now - anchor_at <= IDENTITY_ANCHOR_MAX_AGE_S:
        return 'identity_anchor_stale'
    if not T.readiness_claims_current(doc, now):
        return 'readiness_claim_expired'
    if strategy == 'investment' and doc['assessment']['token_value_capture']['state'] == 'none':
        return 'no_value_capture'
    return None


def _buy_refusal(conn, tools, network, mint, seq, strategy, now):
    doc = _known_thesis(conn, network, mint, seq, now, age_s=BUY_AGE_S, action='buy')
    if reason := _buy_thesis_refusal(doc, strategy, now):
        return reason
    with closing(_ledger(tools)) as ledger:
        if _open_positions(ledger, network=network, mint=mint):
            return 'coin_already_open'
    return None


def _basis(doc):
    bull = doc['valuation']['cases']['bull']
    return dict(material_supporting_claims=doc['readiness']['material_supporting_claims'],
                bull_at={key: bull[key] for key in ('implied_token_price', 'mcap_usd')})


def _paper_result(out):
    try:
        body = json.loads(out['content'][0]['text'])
    except (KeyError, IndexError, TypeError, ValueError):
        return dict(state='unknown', reason='paper_reply_unavailable')
    return body if isinstance(body, dict) and 'state' in body else dict(state='unknown', reason='paper_reply_unavailable')


def _deliver(tools, conn, entry, now, doc, *, retry):
    if retry and entry['state'] in ('reserved', 'queued', 'accepted'):
        recovered = _recover(tools, conn, now, entry)
        if recovered is None:
            return dict(_reply(entry), state='unknown', reason='decision_reconcile_unavailable')
        entry = recovered
    if entry['state'] != 'reserved':
        return _reply(entry)
    if doc is None or now >= entry['decision']['expires_at']:
        return dict(_reply(entry), state='refused', reason='decision_thesis_unavailable_or_expired')
    decision = entry['decision']
    decision_id = entry['decision_id']
    if decision['op'] == 'buy':
        if retry and (reason := _buy_refusal(conn, tools, decision['network'], decision['mint'], decision['thesis_seq'],
                                             decision['strategy'], now)):
            return dict(_reply(entry), state='refused', reason=reason)
        result = P._paper_order(tools, decision['ticket_id'], 'invest decision ' + decision_id,
                                thesis=' '.join(doc['why_in'].split())[:400], disproof=' '.join(doc['invalidators'][0].split())[:400],
                                exit_plan='conviction-loss sell only, no price exit', invest_auth=decision_id)
    else:
        result = P._paper_exit(tools, decision['order_id'], 'conviction_loss:' + doc['exit']['kind'] + ' seq ' + str(decision['thesis_seq']),
                               invest_auth=decision_id, expected_position=decision['position'])
    body = _paper_result(result)
    measured_now = P._now(tools)
    if body['state'] == 'queued' and _key(body.get('request_id')):
        if measured_now is not None and measured_now >= entry['at'] and IA.advance(
                conn, decision_id, 'reserved', 'queued', now=measured_now, request_id=body['request_id']):
            return _reply(IA.get(conn, decision_id))
        recovered = IA.get(conn, decision_id)
        if recovered and recovered['request_id'] == body['request_id']:
            return _reply(recovered)
        return dict(_reply(entry), state='unknown', reason='decision_queue_receipt_pending')
    if measured_now is not None:
        recovered = _recover(tools, conn, measured_now, entry)
        if recovered and recovered['state'] != 'reserved':
            return _reply(recovered)
        if body['state'] in ('refused', 'duplicate'):
            reason = body.get('reason') or 'paper_request_refused'
            with closing(P.ro(tools.db_path)) as office:
                settled = IA.refuse_unqueued(conn, office, decision_id, now=measured_now, reason=reason)
            if settled is not None:
                return _reply(settled)
            return dict(_reply(entry), state='unknown', reason='decision_reconcile_unavailable')
    return dict(_reply(entry), state=body['state'], reason=body.get('reason', 'paper_request_unavailable'))


def _buy(tools, conn, now, *, network, mint, pool, thesis_seq, strategy, idempotency_key):
    if not (_token(network, mint, pool) and pool is not None and _seq(thesis_seq) and strategy in T.STRATEGIES and _key(idempotency_key)):
        return _refusal('buy_arguments_invalid')
    if CH.EVM_ADDRESS.fullmatch(mint):
        mint = mint.lower()
    if CH.EVM_ADDRESS.fullmatch(pool):
        pool = pool.lower()
    if failure := _reconcile_failure(_reconcile_actor(tools, conn, now), network=network, mint=mint):
        return failure
    fields = dict(_owner(tools), network=network, mint=mint, pool=pool, thesis_seq=thesis_seq, strategy=strategy)
    prior = IA.by_key(conn, idempotency_key)
    if prior:
        if prior['decision']['digest'] != IA.digest('buy', **fields):
            return _refusal('idempotency_key_reused')
        doc = _known_thesis(conn, network, mint, thesis_seq, now, age_s=BUY_AGE_S, action='buy')
        return _deliver(tools, conn, prior, now, doc, retry=True)
    if IA.revision_decided(conn, network=network, mint=mint, thesis_seq=thesis_seq):
        return _refusal('decision_exists')

    def recheck(journal, at):
        return _buy_refusal(journal, tools, network, mint, thesis_seq, strategy, at)

    reason = recheck(conn, now)
    if reason:
        return _refusal(reason)
    if P.path_of(tools, 'desk_db') is None:
        return dict(state='unknown', reason='desk_config_unknown')
    ticket, verdict, reason = TicketWriter(tools.cfg).ticket_for_pair(network, mint, pool, 'omo_invest', now)
    if verdict != 'PASS' or not _key(ticket):
        return _refusal('ticket_not_pass:' + (reason if isinstance(reason, str) and reason else 'unavailable'))
    latest_now = P._now(tools)
    if latest_now is None:
        return dict(state='unknown', reason='clock_unavailable')
    doc = _known_thesis(conn, network, mint, thesis_seq, latest_now, age_s=BUY_AGE_S, action='buy')
    if doc is None:
        return _refusal('buy_revision_required')
    entry = IA.reserve(conn, idempotency_key=idempotency_key, op='buy', now=latest_now, recheck=recheck,
                       ticket_id=ticket, basis=_basis(doc), **fields)
    if 'decision' not in entry:
        return entry
    return _deliver(tools, conn, entry, latest_now, doc, retry=entry['decision']['ticket_id'] != ticket)


def invest_buy(tools, network, mint, pool, thesis_seq, strategy, idempotency_key):
    return _call(tools, lambda conn, now: _buy(tools, conn, now, network=network, mint=mint, pool=pool,
                                               thesis_seq=thesis_seq, strategy=strategy, idempotency_key=idempotency_key), write=True)


def _frozen_position(row):
    return {key: row[key] for key in _POSITION_FIELDS if key != 'order_id'}


def _exit_thesis(conn, position, order_id, seq, now):
    doc = _known_thesis(conn, position['network'], position['mint'], seq, now, age_s=SELL_AGE_S, action='exit')
    return doc if _exit_evidence_current(doc, position, order_id, now) else None


def _exit_evidence_current(doc, position, order_id, now):
    proof = (doc or {}).get('exit', {})
    expected = IA._position(position)
    until = proof.get('evidence_valid_until')
    return (expected is not None and proof.get('order_id') == order_id
            and IA._position(proof.get('position')) == expected
            and _seq(proof.get('entry_thesis_seq')) and _seq(proof.get('basis_seq'))
            and finite(until) and now < until)


def _exit_basis(conn, tools, order_id, position, now, proof):
    with closing(_ledger(tools)) as ledger:
        entry = _entry_basis(conn, ledger, tools, dict(position, order_id=order_id), now)
    if entry is None or entry['thesis_seq'] != proof['entry_thesis_seq']:
        return None
    basis = IA.position_basis(conn, order_id) or entry
    return basis if basis['seq'] == proof['basis_seq'] else None


def queue_thesis_refusal(conn, decision, now, tools):
    """Check the recorded decision against current evidence under the queue's journal lock."""
    if decision['op'] == 'buy':
        doc = _known_thesis(conn, decision['network'], decision['mint'], decision['thesis_seq'], now,
                            age_s=BUY_AGE_S, action='buy')
        return _buy_thesis_refusal(doc, decision['strategy'], now)
    order_id = decision['order_id']
    doc = _exit_thesis(conn, decision['position'], order_id, decision['thesis_seq'], now)
    if doc is None:
        return 'exit_revision_required'
    basis = _exit_basis(conn, tools, order_id, decision['position'], now, doc['exit'])
    if basis is None or basis['strategy'] != decision['strategy']:
        return 'position_basis_changed'
    return None


def _sell(tools, conn, now, *, order_id, thesis_seq, idempotency_key):
    if not (_key(order_id) and _seq(thesis_seq) and _key(idempotency_key)):
        return _refusal('sell_arguments_invalid')
    if failure := _reconcile_failure(_reconcile_actor(tools, conn, now)):
        return failure
    owner = _owner(tools)
    prior = IA.by_key(conn, idempotency_key)
    if prior:
        frozen = prior['decision']
        if (frozen['op'] != 'sell' or frozen['order_id'] != order_id or frozen['thesis_seq'] != thesis_seq
                or any(frozen[key] != expected for key, expected in owner.items())):
            return _refusal('idempotency_key_reused')
        doc = _exit_thesis(conn, frozen['position'], order_id, thesis_seq, now)
        return _deliver(tools, conn, prior, now, doc, retry=True)
    if IA.revision_decided(conn, order_id=order_id, thesis_seq=thesis_seq):
        return _refusal('decision_exists')
    with closing(_ledger(tools)) as ledger:
        rows = _open_positions(ledger, order_id=order_id)
    if not rows:
        return _refusal('position_not_open')
    position = _frozen_position(rows[0])
    doc = _exit_thesis(conn, position, order_id, thesis_seq, now)
    if doc is None:
        return _refusal('exit_revision_required')
    basis = _exit_basis(conn, tools, order_id, position, now, doc['exit'])
    if basis is None:
        return dict(state='unknown', reason='position_basis_unavailable')

    def recheck(journal, at):
        current_doc = _exit_thesis(journal, position, order_id, thesis_seq, at)
        if current_doc is None:
            return 'exit_revision_required'
        if _exit_basis(journal, tools, order_id, position, at, current_doc['exit']) != basis:
            return 'position_basis_changed'
        with closing(_ledger(tools)) as live:
            current = _open_positions(live, order_id=order_id)
            return None if current and _frozen_position(current[0]) == position else 'position_not_open'

    authority = dict(owner, **{key: position[key] for key in ('network', 'mint', 'pool')})
    entry = IA.reserve(conn, idempotency_key=idempotency_key, op='sell', now=now, recheck=recheck,
                       order_id=order_id, position=position, thesis_seq=thesis_seq, strategy=basis['strategy'], **authority)
    return _deliver(tools, conn, entry, now, doc, retry=False) if 'decision' in entry else entry


def invest_sell(tools, order_id, thesis_seq, idempotency_key):
    return _call(tools, lambda conn, now: _sell(tools, conn, now, order_id=order_id, thesis_seq=thesis_seq,
                                                idempotency_key=idempotency_key), write=True)


def _entry_basis(conn, ledger, tools, row, now, replay_entry=None):
    order_id = row['order_id']
    position = IA._position(_frozen_position(row))
    if position is None:
        return None
    stored = IA.position_basis(conn, order_id, seq=1)
    if replay_entry is None:
        proof = IA.proven_open_entry_basis(conn, ledger, actor_id=tools.actor, order_id=order_id,
                                          expected_position=position, now=now)
        return proof if stored is None or stored == proof else None
    if replay_entry['order_id'] != order_id or IA._position(_frozen_position(replay_entry)) != position:
        return None
    proof = dict(replay_entry['basis'], order_id=order_id, seq=1, at=position['filled_at'], reason='frozen_replay_entry')
    return proof if stored == proof else None


def _thesis_write(tools, conn, now, network, mint, expected_seq, revision, *, replay_entry=None, replay_run_id=None,
                  check=False):
    if not _token(network, mint):
        return T.revision_refusal('revision_invalid:identity', revision)
    exit_request = revision.get('exit') if isinstance(revision, dict) and revision.get('action') == 'exit' else None
    exit_order = exit_request.get('order_id') if isinstance(exit_request, dict) else None
    if check and not conn.in_transaction:
        conn.execute('BEGIN')
    with (nullcontext() if check else write_transaction(conn)), closing(_ledger(tools)) as ledger:
        positions = _open_positions(ledger, network=network, mint=mint)
        for row in positions:
            row['basis'] = IA.position_basis(conn, row['order_id'])
            if row['order_id'] == exit_order:
                entry = _entry_basis(conn, ledger, tools, row, now, replay_entry)
                if entry is None:
                    return dict(state='unknown', reason='position_basis_unavailable')
                row['entry_basis'] = entry
                row['basis_history'] = IA.position_basis_history(conn, exit_order) or [entry]
                row['basis'] = row['basis'] or entry
        if any(row['basis'] is None for row in positions if exit_order is None or row['order_id'] == exit_order):
            return dict(state='unknown', reason='position_basis_unavailable')
        response = T.append(conn, network=network, mint=mint, actor_id=tools.actor, expected_seq=expected_seq,
                            revision=revision, now=now, positions=positions, replay_run_id=replay_run_id, check=check)
        if response['state'] != 'appended' or response['doc']['action'] == 'exit':
            return response
        doc = response['doc']
        for row in positions:
            basis = row['basis']
            if doc['strategy'] == basis['strategy']:
                continue
            claims = (doc['readiness']['material_supporting_claims'] if doc['strategy'] == 'investment'
                      else basis['material_supporting_claims'])
            conn.execute('INSERT INTO invest_position_basis VALUES(?,?,?,?,?,?,?,?)',
                         (row['order_id'], basis['seq'] + 1, now, doc['strategy'], canonical_json(claims).decode('utf-8'),
                          canonical_json(basis['bull_at']).decode('utf-8'), response['seq'], doc['strategy_reason']))
        return response


def mark_thesis_access(tools, network, mint):
    coin = _identity(dict(network=network, mint=mint))
    if coin is not None:
        tools.plugin_state.setdefault('thesis_access', {})[coin] = monotonic_ns()


def bounded_thesis_write(tools, write, *, network=None, mint=None, revision=None):
    """Track per-coin appends and refusals within the current wake."""
    coin = _identity(dict(network=network, mint=mint))
    attempts = tools.plugin_state.setdefault('thesis_attempts', dict(lock=Lock(), shape=0, total=0, appends={}, final=None))
    with attempts['lock']:
        if attempts['final'] is not None:
            return attempts['final']
        appended = attempts['appends'].get(coin, 0)
        if appended >= _THESIS_APPEND_LIMIT:
            return P.out(_refusal('revision_append_limit', limit=_THESIS_APPEND_LIMIT,
                                  message='Use the last saved revision. A later wake can append another.'), True)
        response = write()
        body = _paper_result(response)
        if body['state'] == 'appended' and coin is not None:
            attempts['appends'][coin] = appended + 1
            mark_thesis_access(tools, *coin)
        if body['state'] != 'refused':
            return response
        if coin is None:
            subject = revision.get('identity') if isinstance(revision, dict) else None
            hint = _identity(subject) if isinstance(subject, dict) else None
            tools.plugin_state.setdefault('unattributed_thesis_coins', set()).add(hint)
        else:
            tools.plugin_state.setdefault('refused_thesis_coins', set()).add(coin)
        attempts['total'] += 1
        attempts['shape'] += int(T.is_shape_refusal(body))
        if attempts['shape'] < _THESIS_SHAPE_REFUSAL_LIMIT and attempts['total'] < _THESIS_REFUSAL_LIMIT:
            return response
        hint = body.get('message', 'Check the last refusal and repair the revision in a later wake.')
        attempts['final'] = P.out(_refusal(_THESIS_EXHAUSTED, last_reason=body.get('reason'), message=hint,
                                          errors=body.get('errors', [])), True)
        tools.wake_end_reason = _THESIS_EXHAUSTED
        return attempts['final']


def bounded_thesis_check(tools, validate, *, network, mint):
    coin = _identity(dict(network=network, mint=mint))
    lock, calls = tools.plugin_state.setdefault('thesis_checks', (Lock(), {}))
    with lock:
        count = calls.get(coin, 0)
        if count >= _THESIS_CHECK_LIMIT:
            return P.out(_refusal('revision_check_limit', limit=_THESIS_CHECK_LIMIT,
                                  message='This coin reached the dry-run limit for this wake.'), True)
        calls[coin] = count + 1
    return validate()


def _submit_thesis(tools, network, mint, expected_seq, revision, extra, *, check):
    if extra:
        return P.out(T.revision_refusal('revision_invalid:arguments', revision), True)
    return _call(tools, lambda conn, now: _thesis_write(tools, conn, now, network, mint, expected_seq, revision, check=check),
                 write=not check, check=check)


def invest_thesis_write(tools, network=None, mint=None, expected_seq=None, revision=None, **extra):
    return bounded_thesis_write(tools, lambda: _submit_thesis(tools, network, mint, expected_seq, revision, extra, check=False),
                                network=network, mint=mint, revision=revision)


def invest_thesis_check(tools, network=None, mint=None, expected_seq=None, revision=None, **extra):
    return bounded_thesis_check(tools, lambda: _submit_thesis(tools, network, mint, expected_seq, revision, extra, check=True),
                                network=network, mint=mint)


def _read(tools, network, mint, read):
    def observe(conn, now):
        if not _token(network, mint):
            return _refusal('revision_invalid:identity')
        row = read(conn)
        mark_thesis_access(tools, network, mint)
        return dict(state='known' if row is not None else 'absent', result=row)

    return _call(tools, observe)


def thesis_read_result(conn, network, mint, *, seq=None, fields=None, offset=0, limit=6):
    if (fields is not None and (not isinstance(fields, list) or not 1 <= len(fields) <= _THESIS_FIELDS_MAX
            or not all(isinstance(path, str) and _THESIS_FIELD.fullmatch(path) for path in fields))
            or type(offset) is not int or not 0 <= offset <= T.LIST_MAX
            or type(limit) is not int or not 1 <= limit <= _THESIS_PAGE_MAX):
        return _refusal('thesis_fields_invalid', message='Use up to eight dotted fields, offset 0–40, and limit 1–20.',
                        example={'fields': ['claims.0.citations', 'milestones', 'valuation.bull_history'], 'limit': 2})
    row = T.latest(conn, network, mint) if seq is None else T.revision(conn, network, mint, seq)
    if row is None or fields is None:
        return dict(state='known' if row else 'absent', result=row)
    selected, missing = {}, []
    unset = object()
    for path in dict.fromkeys(fields):
        value = row['doc']
        for key in path.split('.'):
            if isinstance(value, dict):
                value = value.get(key, unset)
            elif isinstance(value, list) and key.isascii() and key.isdigit() and int(key) < len(value):
                value = value[int(key)]
            else:
                value = unset
            if value is unset:
                break
        if value is unset:
            missing.append(path)
        else:
            selected[path] = value
    remaining = max((len(value) - offset for value in selected.values() if isinstance(value, list)), default=0)
    for page_size in range(min(limit, max(1, remaining)), 0, -1):
        end = offset + page_size
        projected = {path: value[offset:end] if isinstance(value, list) else value for path, value in selected.items()}
        next_offsets = {path: end for path, value in selected.items() if isinstance(value, list) and end < len(value)}
        response = dict(state='known', result=dict(row, doc=projected, next_offsets=next_offsets, missing_fields=missing))
        if len(json.dumps(response, default=str)) <= P.MAX_OUTPUT:
            return response
    return _refusal('thesis_projection_too_large',
                    message='One page still exceeds the reply limit. Read fewer fields or select a narrower dotted path.')


def invest_thesis_read(tools, network, mint, seq=None, fields=None, offset=0, limit=6):
    def read(conn, _now):
        if not _token(network, mint):
            return _refusal('revision_invalid:identity')
        response = thesis_read_result(conn, network, mint, seq=seq, fields=fields, offset=offset, limit=limit)
        if response['state'] != 'refused':
            mark_thesis_access(tools, network, mint)
        return response
    return _call(tools, read)


def invest_thesis_diff(tools, network, mint, seq_a, seq_b):
    return _read(tools, network, mint, lambda conn: T.diff(conn, network, mint, seq_a, seq_b))


def invest_claim_history(tools, network, mint, claim_id):
    return _read(tools, network, mint, lambda conn: T.claim_history(conn, network, mint, claim_id))


def invest_portfolio(tools):
    def observe(conn, now):
        try:
            uri = P.path_of(tools, 'omo_pipeline_db').resolve().as_uri() + '?mode=rw'
            with closing(sqlite3.connect(uri, uri=True, timeout=.1)) as writer:
                report = _reconcile_actor(tools, writer, now)
        except (OSError, sqlite3.Error):
            report = dict(state='unknown')
        mismatches = report.get('mismatches', [])
        with closing(_ledger(tools)) as ledger:
            positions = _open_positions(ledger)
            for row in positions:
                latest = T.latest(conn, row['network'], row['mint'])
                status = latest['doc'] if latest else {}
                basis = IA.position_basis(conn, row['order_id'])
                row.update(pricing_state=pricing_state(ledger, row['order_id'], now), basis_strategy=basis['strategy'] if basis else None,
                           last_action=status.get('action'), latest_seq=latest['seq'] if latest else None,
                           overdue_claims=[item['id'] for item in status.get('claims', ()) if item['review_by'] <= now])
        active = IA.active_decisions(conn, actor_id=tools.actor, book_id=P.INVEST_BOOK, limit=51)
        pending = report['state'] != 'known'
        reply = dict(state='known', positions=positions, nonterminal_decisions=[_reply(entry) for entry in active[:50]],
                     deferred_urgent=Q.deferred_urgent(conn),
                     reconcile_pending=pending, reconcile_mismatch_count=None if pending else len(mismatches),
                     reconcile_mismatches=mismatches[:50], reconcile_mismatches_limited=len(mismatches) > 50)
        if len(active) > 50:
            reply['nonterminal_decisions_limited'] = True
        return reply

    return _call(tools, observe)


def invest_scorecard(tools):
    from .invest_scorecard import scorecard

    def read(conn, now):
        with closing(_ledger(tools)) as ledger:
            report = scorecard(ledger, conn, now=now)
        if report['state'] == 'known':
            gaps = report['mark_gaps']
            report['mark_gap_count'] = len(gaps)
            report['mark_gaps_limited'] = len(gaps) > 50
            report['mark_gaps'] = sorted(gaps, key=lambda item: (-item['gap_s'], item['order_id']))[:50]
        return report

    return _call(tools, read)


def _follow_status(tools, trader_id, now):
    path = CD.j7_path(tools)
    if path is None:
        return 'unknown', None
    try:
        with closing(P.ro(path)) as conn:
            conn.row_factory = sqlite3.Row
            snapshots = j7_roster_audit._snapshots(conn, now, j7_roster_audit.DEFAULT_MAX_AGE_S)
    except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError):
        return 'unknown', None
    kind = 'pump' if trader_id.startswith('pump:') else 'fomo'
    accounts = {snap['account'] for snap in snapshots}
    complete = {snap['account']: snap['identities'] for snap in snapshots
                if snap['kind'] == kind and snap['state'] == 'complete' and isinstance(snap['identities'], dict)}
    for identities in complete.values():
        if trader_id in identities:
            return 'followed', identities[trader_id]
    return ('absent', None) if accounts and accounts == complete.keys() else ('unknown', None)


def invest_trader_set(tools, trader_id, action, reason, receipts=None):
    def change(conn, now):
        valid_id = isinstance(trader_id, str) and (
            j7._PUMP_WALLET.fullmatch(trader_id.removeprefix('pump:')) if trader_id.startswith('pump:')
            else j7._FOMO_ID.fullmatch(trader_id))
        if not valid_id or action not in ('add', 'drop') or not (
                isinstance(reason, str) and 0 < len(reason) <= 500 and reason.strip()):
            return _refusal('trader_change_invalid')
        handle = None
        if action == 'add':
            status, handle = _follow_status(tools, trader_id, now)
            if status == 'unknown':
                return dict(state='unknown', reason='j7_follow_unknown')
            if status == 'absent':
                request = tools._request(kind='j7_follow', detail=json.dumps(dict(trader_id=trader_id)), why=reason)
                return _refusal('trader_not_followed', follow_request_recorded=not request.get('isError', True))
        return TR.set_trader(conn, actor_id=tools.actor, trader_id=trader_id, handle=handle,
                             action=action, reason=reason, receipts=[] if receipts is None else receipts, now=now)

    return _call(tools, change, write=True)


def invest_traders_read(tools, trader_id=None):
    def read(conn, now):
        if trader_id is not None and not _key(trader_id):
            return _refusal('trader_id_invalid')
        items = TR.traders(conn)
        history = TR.trader_log(conn, trader_id=trader_id)
        return dict(state='known', traders=items, history=history[-50:], history_limited=len(history) > 50)

    return _call(tools, read)


def invest_trader_observe(tools, signal_id):
    def observe(conn, now):
        if not _key(signal_id):
            return _refusal('j7_signal_invalid')
        path = CD.j7_path(tools)
        if path is None:
            return dict(state='unknown', reason='j7_signal_unavailable')
        try:
            with closing(P.ro(path)) as upstream:
                row = upstream.execute('''SELECT trader_id,chain,token,side,trade_at,j7_at,recv_at
                                          FROM j7_signals WHERE signal_id=? AND recv_at<=?''',
                                       (signal_id, now)).fetchone()
        except (OSError, sqlite3.Error):
            return dict(state='unknown', reason='j7_signal_unavailable')
        if row is None:
            return _refusal('j7_signal_unavailable')
        trader_id, network, mint, kind, trade, relayed, received = row
        if not finite(received):
            return _refusal('j7_signal_invalid')
        observed = next((at for at in (trade, relayed, received) if finite(at) and at <= received), received)
        with write_transaction(conn):
            if not any(trader['trader_id'] == trader_id for trader in TR.traders(conn)):
                return _refusal('trader_not_listed')
            return TR.observe(conn, trader_id=trader_id, network=network, mint=mint, kind=kind, source_ref=signal_id, at=observed)

    return _call(tools, observe, write=True)


def register(host):
    if host.cfg.get('role') != P.INVEST_ROLE or host.cfg.get('ledger_epoch') != P.INVEST_BOOK:
        return
    from . import invest_research, invest_wake
    from ..services import omo_continuity, omo_agenda, omo_subagents
    omo_continuity.register(host)
    omo_agenda.register(host)
    omo_subagents.register(host)

    for name in _RAW_TOOLS:
        host.tools.pop(name, None)
    invest_research.register(host)
    strings = ('network', 'mint', 'pool', 'strategy', 'idempotency_key', 'order_id', 'claim_id',
               'trader_id', 'action', 'reason', 'signal_id')
    numbers = ('thesis_seq', 'expected_seq', 'seq', 'seq_a', 'seq_b', 'offset', 'limit')
    properties = {key: {'type': 'string'} for key in strings}
    properties.update({key: {'type': 'integer'} for key in numbers})
    properties['revision'] = T.revision_schema()
    properties['receipts'] = {'type': 'array', 'items': {'type': 'string'}}
    properties['fields'] = {'type': 'array', 'items': {'type': 'string', 'pattern': '^' + _THESIS_FIELD.pattern + '$'},
                            'minItems': 1, 'maxItems': _THESIS_FIELDS_MAX}
    properties['offset'].update(minimum=0, maximum=T.LIST_MAX)
    properties['limit'].update(minimum=1, maximum=_THESIS_PAGE_MAX)
    definitions = (
        (invest_buy, 'Paper buy for the latest explicit thesis decision on an exact pool. Reuse the same key for retries.',
         ('network', 'mint', 'pool', 'thesis_seq', 'strategy', 'idempotency_key'), ()),
        (invest_sell, 'Paper sell for an open position and its exact latest conviction-loss revision. A price move alone cannot authorize a sell.',
         ('order_id', 'thesis_seq', 'idempotency_key'), ()),
        (invest_thesis_write, 'Append an exact-coin thesis using host receipt IDs. Use watch with a reason for a no-trade decision. '
         'On watch, hold or exit, a rejected claim is recorded only as an unverified note with a repair hint. '
         'Minimal watch revision: ' + json.dumps(T.watch_example(), separators=(',', ':')) +
         '. Use revision field enums from the schema. A full reassessment still needs a fresh contradicting search.',
         ('network', 'mint', 'expected_seq', 'revision'), ()),
        (invest_thesis_check, 'Check an exact-coin draft with the save validator. Returns valid, dropped claims, or repair hints without saving.',
         ('network', 'mint', 'expected_seq', 'revision'), ()),
        (invest_thesis_read, 'Read a saved thesis. Select up to eight dotted fields, such as claims, milestones or valuation.bull_history. '
         'Use offset and limit for lists, then follow next_offsets. A page may be smaller than the requested limit.',
         ('network', 'mint'), ('seq', 'fields', 'offset', 'limit')),
        (invest_thesis_diff, 'Read the change between two saved thesis revisions.', ('network', 'mint', 'seq_a', 'seq_b'), ()),
        (invest_claim_history, 'Read the saved history for one claim.', ('network', 'mint', 'claim_id'), ()),
        (invest_portfolio, 'Read open paper positions, mark coverage, and pending decisions.', (), ()),
        (invest_scorecard, 'Read the paper scorecard, net P&L, mark gaps, and queue coverage.', (), ()),
        (invest_trader_set, 'Add an exactly followed trader with receipts or drop a trader with a reason.',
         ('trader_id', 'action', 'reason'), ('receipts',)),
        (invest_traders_read, 'Read the Investor trader list and recorded reasons.', (), ('trader_id',)),
        (invest_trader_observe, 'Append an unscored observation from an exact stored J7 signal.', ('signal_id',), ()),
    )
    for handler, description, required, optional in definitions:
        host.add_tool(handler.__name__, description, {key: properties[key] for key in required + optional}, list(required),
                      handler, group='invest')
    invest_wake.register(host, _call)
    if 'invest_replay_case' in host.cfg:
        from . import invest_replay

        invest_replay.replay_mode(host, host.cfg['invest_replay_case'])
