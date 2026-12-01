"""Investor queue admission, lease tools, and local candidate intake."""

from contextlib import closing, contextmanager
import json
import logging
from pathlib import Path
import re
import sqlite3

from ..services import invest_queue as Q
from ..services import omo_agenda as A
from ..services.omo_prefetch import identity
from ..store import write_transaction
from . import chains as CH, market as M, paper as P


LOG = logging.getLogger(__name__)
_TIMEOUT_S = 1.
_DAY_S = 86400
_SUI_OBJECT = re.compile(r'0x[0-9a-fA-F]{1,64}\Z')


def _investor(cfg):
    return cfg.get('role') == P.INVEST_ROLE and cfg.get('ledger_epoch') == P.INVEST_BOOK


def _bound(office, actor, epoch, generation, incarnation):
    if type(incarnation) is not int or incarnation < 1:
        return False
    row = office.execute(
        'SELECT role,epoch_id,generation,incarnation,sealed FROM office_v2_roster WHERE actor_id=?', (actor,),
    ).fetchone()
    return row is not None and tuple(row) == (P.INVEST_ROLE, epoch, generation, incarnation, 0)


def _rw(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=rw', uri=True, timeout=_TIMEOUT_S)


@contextmanager
def _roster_fence(journal, office):
    """Keep roster transitions fenced until the journal write commits."""
    try:
        with write_transaction(journal):
            office.execute('BEGIN IMMEDIATE')
            yield
    finally:
        office.rollback()


def _positive(cfg, key, default):
    number = cfg.get(key, default)
    if type(number) is not int or not 0 < number < 2**63:
        raise ValueError('invest_queue_config_invalid')
    return number


def _wake_scope(seat):
    return seat.actor, seat.cfg.get('epoch'), seat.cfg.get('generation')


def _admitted(cfg):
    return _investor(cfg) and cfg.get('invest_admission_enforced') is True


def _exhausted_coins(tools, leases):
    leased = {coin for _, _, coin in leases}
    refused = set(tools.plugin_state.get('refused_thesis_coins', ()))
    hints = tools.plugin_state.get('unattributed_thesis_coins', set())
    refused.update(hints & leased)
    if hints - leased and not refused & leased:
        access = tools.plugin_state.get('thesis_access', {})
        last = max(leased & access.keys(), key=access.__getitem__, default=None)
        refused.update(leased if last is None else (last,))
    return refused


def _release_leases(path, seat, leases, *, refused_coins=()):
    now = P._now(seat)
    if now is None:
        LOG.warning('invest_queue_release_clock_unavailable actor=%s', seat.actor)
        return
    failed = []
    try:
        with closing(_rw(path)) as journal, write_transaction(journal):
            for item_id, lease, coin in leases:
                outcome = Q.release(journal, item_id, lease, now=now, exhausted=coin in refused_coins)
                if outcome['state'] == 'failed':
                    failed.append(item_id)
    except (OSError, sqlite3.Error, ValueError):
        LOG.warning('invest_queue_release_unavailable actor=%s', seat.actor)
        return
    if failed:
        LOG.warning('invest_queue_revision_exhaustion actor=%s item_ids=%s', seat.actor, failed)


def wake_source(seat, urgent):
    """Choose work without mutating it. Claim that selection after session recovery."""
    # Autonomous questions are durable obligations, not optional background
    # work. Give a due agenda item first refusal so a hot coin queue cannot
    # starve OMO's broader research agenda.
    if (agenda := agenda_wake_source(seat, urgent)) is not None:
        return agenda
    if not _admitted(seat.cfg):
        return None
    path = P.path_of(seat, 'omo_pipeline_db')
    office_path = P.path_of(seat, 'office_db')
    now = P._now(seat)
    scope = _wake_scope(seat)
    if path is None or office_path is None or now is None:
        return None
    try:
        if not _bound(seat.office, *scope, seat.state.get('incarnation')):
            return None
        with closing(P.ro(path)) as journal:
            selected = Q.select_candidates(journal, now=now, urgent=urgent,
                                           limit=_positive(seat.cfg, 'invest_batch_max', 10))
    except (OSError, sqlite3.Error, ValueError):
        LOG.warning('invest_queue_selection_unavailable actor=%s', seat.actor)
        return None
    if not selected:
        return None

    def prepare(current):
        if (not _admitted(current.cfg) or _wake_scope(current) != scope
                or P.path_of(current, 'omo_pipeline_db') != path or P.path_of(current, 'office_db') != office_path):
            return None
        now = P._now(current)
        if now is None:
            return None
        incarnation = current.state.get('incarnation')
        try:
            with closing(_rw(path)) as journal, closing(_rw(office_path)) as office, _roster_fence(journal, office):
                if not _bound(office, *scope, incarnation):
                    return None
                claimed = Q.claim(journal, owner=f'{current.actor}:{incarnation}', now=now, limit=len(selected),
                                  lease_s=_positive(current.cfg, 'invest_lease_s', 1800), urgent=urgent,
                                  selection=selected)
                if claimed:
                    stats = {key: value for key, value in Q.stats(journal, now).items()
                             if type(value) in (int, float)}
                    prompt = json.dumps(dict(items=[Q.prompt_item(item) for item in claimed], stats=stats), allow_nan=False)
                    leases = tuple((item['id'], item['lease'], (item['network'], item['mint'])) for item in claimed)
                    receipt_leases = [dict(network=item['network'], mint=item['mint'], item_id=item['id'],
                                           lease_epoch=item['lease_epoch']) for item in claimed]
                    return dict(prompt=prompt, receipt_leases=receipt_leases, release=lambda: _release_leases(path, current, leases),
                                release_exhausted=lambda tools: _release_leases(
                                    path, current, leases, refused_coins=_exhausted_coins(tools, leases)))
        except (OSError, sqlite3.Error, ValueError):
            LOG.warning('invest_queue_prepare_unavailable actor=%s', current.actor)
        return None

    return dict(type='invest_queue', urgent=urgent, prepare=prepare)


def agenda_wake_source(seat, urgent):
    """Wake on durable non-coin research objectives, including after restart."""
    if not _admitted(seat.cfg):
        return None
    path = P.path_of(seat, 'omo_pipeline_db')
    now = P._now(seat)
    if path is None or now is None:
        return None
    try:
        with closing(P.ro(path)) as conn:
            installed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='omo_agenda'").fetchone()
            pending = (conn.execute("SELECT 1 FROM omo_agenda WHERE due_at<=? AND (status='pending' OR (status='claimed' AND lease_until<=?)) LIMIT 1", (now, now)).fetchone()
                       if installed else None)
    except (OSError, sqlite3.Error):
        return None
    if pending is None:
        return None
    scope = _wake_scope(seat)

    def prepare(current):
        if _wake_scope(current) != scope or P.path_of(current, 'omo_pipeline_db') != path:
            return None
        current_now = P._now(current)
        if current_now is None:
            return None
        try:
            with closing(_rw(path)) as conn:
                items = A.claim(conn, owner=f'{current.actor}:{current.state.get("incarnation")}', now=current_now,
                                limit=_positive(current.cfg, 'invest_batch_max', 10))
        except (OSError, sqlite3.Error, ValueError):
            return None
        if not items:
            return None
        prompt = json.dumps({'agenda': [dict((k, item[k]) for k in ('id','question','why_now','expected_value','evidence_plan','attempts')) for item in items]}, separators=(',', ':'))
        owner = f'{current.actor}:{current.state.get("incarnation")}'
        def release():
            try:
                with closing(_rw(path)) as conn, write_transaction(conn):
                    conn.execute("UPDATE omo_agenda SET status='pending',owner=NULL,lease_until=NULL WHERE status='claimed' AND owner=?", (owner,))
            except (OSError, sqlite3.Error):
                LOG.warning('omo_agenda_release_unavailable actor=%s', current.actor)
        return {'prompt': prompt, 'release': release}

    return dict(type='omo_agenda', urgent=urgent, prepare=prepare)


def _tool_call(call, tools, run, *, write=False):
    def bound(journal, now):
        if not _investor(tools.cfg):
            return dict(state='refused', reason='invest_role_required')
        scope = tools.actor, tools.epoch, tools.generation, tools.incarnation
        owner = f'{tools.actor}:{tools.incarnation}'
        if write:
            with closing(_rw(tools.db_path)) as office, _roster_fence(journal, office):
                if _bound(office, *scope):
                    return run(journal, now, owner)
        else:
            with closing(P.ro(tools.db_path)) as office:
                if _bound(office, *scope):
                    return run(journal, now, owner)
        return dict(state='refused', reason='invest_role_required')

    return call(tools, bound, write=write)


def _claimed(conn, owner, now):
    fields = ('network', 'mint', 'lease', 'lease_until', 'claimed_at', 'baseline_seq')
    rows = Q.claimed(conn, now=now, owner=owner)
    items = [dict(Q.prompt_item(row), refs=[], refs_truncated=True, **{field: row[field] for field in fields})
             for row in rows]
    reply = dict(state='known', items=items)
    remaining = P.MAX_OUTPUT - len(json.dumps(reply))
    if remaining < 0:
        # Keep authority tokens available even when the metadata itself fills the reply.
        items = [dict(id=row['id'], lease=row['lease']) for row in rows]
        return dict(state='known', items=items, limited=True, limit_reason='queue_metadata_too_large')
    per_item = remaining // max(1, len(items))
    for row, item in zip(rows, items):
        refs = row['claimed_refs']
        room = per_item
        for ref in refs:
            cost = len(json.dumps(ref)) + 2  # Include the JSON separator.
            if cost > room:
                break
            item['refs'].append(ref)
            room -= cost
        if len(item['refs']) == len(refs):
            del item['refs_truncated']
    return reply


def _update_lease(conn, item_id, lease, owner, apply):
    if not isinstance(lease, dict) or lease.get('owner') != owner:
        return dict(state='refused', reason='lease_lost')
    result = apply(conn, item_id, lease)
    if result['state'] in ('lease_lost', 'work_not_done'):
        return dict(result, state='refused', reason=result['state'])
    return result


def _candidate_scope(network, mint, pool):
    if not CH.valid_chain(network) or network not in CH.GECKO.keys() | CH.FOMO.keys():
        return None, 'network'
    if not isinstance(mint, str):
        return None, 'mint'
    if not isinstance(pool, str) or CH.same_address(mint, pool):
        return None, 'pool'
    if network == 'solana':
        valid_mint, valid_pool = M._addr_ok(network, mint), M._addr_ok(network, pool)
    elif network == 'sui':
        valid_mint, valid_pool = CH.MOVE_TYPE.fullmatch(mint), _SUI_OBJECT.fullmatch(pool)
    else:
        valid_mint, valid_pool = CH.EVM_ADDRESS.fullmatch(mint), CH.EVM_ADDRESS.fullmatch(pool)
    if not valid_mint or not valid_pool:
        return None, 'mint' if not valid_mint else 'pool'
    scope = identity(network, mint, pool)
    return scope, None if scope else 'scope'


def _candidate(conn, tools, now, network, mint, pool, why):
    scope, field = _candidate_scope(network, mint, pool)
    if field is None and (not isinstance(why, str) or not 0 < len(why) <= 1024 or not why.isprintable() or not why.strip()):
        field = 'why'
    if field is not None:
        hints = dict(network='Use a supported network slug.', mint='Use the exact token address for this network.',
                     pool='Use the exact pool address for this network. It must differ from the token address.',
                     why='Use 1 to 1024 printable characters with non-whitespace text.', scope='Check the exact network, token and pool.')
        return dict(state='refused', reason='candidate_invalid', field=field, message=hints[field])
    network, mint, pool = scope
    cap = _positive(tools.cfg, 'invest_candidates_max', 5)
    day = int(now // _DAY_S)
    prefix = f'self:{tools.actor}:{day}:'
    source = f'{prefix}{network}:{mint}'
    Q.ensure_schema(conn)
    prior = conn.execute('SELECT item_id FROM invest_queue_sources WHERE source_key=?', (source,)).fetchone()
    if prior is not None:
        return dict(state='duplicate', id=prior[0])
    count = conn.execute('SELECT count(*) FROM invest_queue_sources WHERE source_key>=? AND source_key<?',
                         (prefix, prefix[:-1] + ';')).fetchone()[0]
    if count >= cap:
        return dict(state='refused', reason='invest_candidates_cap')
    item = Q.enqueue(conn, source_key=source, kind='self_candidate', priority=3, tier='full_reassessment',
                     network=network, mint=mint, refs=[dict(pool=pool, why=why)], now=now)
    return dict(state='queued', id=item['id'], version=item['version'])


def register(host, call):
    if not _investor(host.cfg):
        return
    if _admitted(host.cfg):
        host.add_wake_source(wake_source)
        host.add_wake_source(agenda_wake_source)

    def invest_queue_claimed(tools):
        return _tool_call(call, tools, lambda conn, now, owner: _claimed(conn, owner, now))

    def invest_queue_renew(tools, item_id, lease):
        def renew(conn, now, owner):
            lease_s = _positive(tools.cfg, 'invest_lease_s', 1800)
            return _update_lease(conn, item_id, lease, owner,
                                 lambda db, key, token: Q.renew(db, key, token, now=now, lease_s=lease_s))
        return _tool_call(call, tools, renew, write=True)

    def invest_queue_done(tools, item_id, lease, thesis_seq=None, check=None):
        def complete(conn, now, owner):
            return _update_lease(conn, item_id, lease, owner,
                                 lambda db, key, token: Q.complete(db, key, token, now=now,
                                                                   thesis_seq=thesis_seq, check=check))
        return _tool_call(call, tools, complete, write=True)

    def invest_candidate_add(tools, network, mint, pool, why):
        return _tool_call(call, tools, lambda conn, now, _: _candidate(conn, tools, now, network, mint, pool, why),
                          write=True)

    string = {'type': 'string'}
    integer = {'type': 'integer'}
    lease = {'type': 'object', 'properties': dict(owner=string, epoch=integer, token=string),
             'required': ['owner', 'epoch', 'token'], 'additionalProperties': False}
    check = {'type': 'object', 'properties': dict(
              checked={'type': 'array', 'minItems': 1, 'maxItems': Q.MAX_CHECKED,
                       'items': dict(string, minLength=1, maxLength=Q.MAX_CHECKED_TEXT)},
              conclusion=dict(string, enum=list(Q.CHECK_CONCLUSIONS))),
             'required': ['checked', 'conclusion'], 'additionalProperties': False}
    definitions = (
        (invest_queue_claimed, 'Read the current incarnation’s live queue leases and their frozen review references.',
         {}, []),
        (invest_queue_renew, 'Renew work using the exact item ID and lease from invest_queue_claimed.',
         dict(item_id=integer, lease=lease), ['item_id', 'lease']),
        (invest_queue_done, 'Complete work for the tier shown in invest_queue_claimed. For health_check, pass check '
         f'with conclusion no_material_change or escalate and 1 to {Q.MAX_CHECKED} non-blank checked strings '
         f'of at most {Q.MAX_CHECKED_TEXT} characters each. For targeted_investigation or full_reassessment, pass '
         'the seq returned by invest_thesis_write for this exact coin, after the current claim, at the same review tier.',
         dict(item_id=integer, lease=lease, thesis_seq=integer, check=check), ['item_id', 'lease']),
        (invest_candidate_add, 'Queue research for an exact coin and pool within the daily candidate cap.',
         dict(network=string, mint=string, pool=string, why=string), ['network', 'mint', 'pool', 'why']),
    )
    for handler, description, properties, required in definitions:
        host.add_tool(handler.__name__, description, properties, required, handler, group='invest')
