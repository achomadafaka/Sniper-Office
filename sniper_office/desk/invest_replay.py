"""Frozen Investor evidence and simulated paper decisions in an isolated evaluation run."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from .. import quota_measurement, seat_events
from ..seat_tools import TOOLS
from ..store import canonical_json, write_transaction
from ..services import invest_auth as IA, invest_queue as Q, invest_receipts as R, invest_thesis as T, invest_traders as TR
from . import chains as CH, filler, investor, paper as P
from .invest_scorecard import scorecard


_MAX_CASE = 256_000
_MAX_ARGS = 65_536
_MAX_RUBRIC = 16_384
_RUN_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
_BASELINE_ACTOR = 'host_replay_baseline'
_FIELDS = {'cutoff', 'identity', 'receipts', 'j7_signals', 'fomo_theses', 'held', 'tickets'}
_DENIED_CASE = {'expect','verdicts','orders','theses','remember','thoughts','actions','watchlist','stalk_updates',
                'completed_at','screen','answer_key','expected_action'}
# These are occurrence times in provider and archive records. Deadlines and horizons are predictions.
_EVIDENCE_TIME = frozenset((
    'at', 'as_of', 'timestamp', 'ts', 'blockTime', 'block_time', 'block_time_s', 'block_timestamp', 'event_time',
    'observed_at', 'retrieved_at', 'fetched_at', 'seen_at', 'received_at', 'recv_at', 'trade_at', 'j7_at',
    'posted_at', 'published_at', 'created_at', 'updated_at', 'filled_at', 'opened_at', 'closed_at',
    'price_at', 'measured_at', 'recorded_at', 'source_at', 'known_at', 'started_at', 'ended_at',
    'first_at', 'last_at', 'holder_count_at',
))
_EVIDENCE_TIME_MS = frozenset(('timestamp_ms', 'time_ms', 'block_time_ms', 'pair_created_at_ms', 'pairCreatedAt'))
_FORWARD_TIME = frozenset(('deadline', 'watch_until', 'due'))
# Unlabelled numbers overlap token amounts. Treat only the modern epoch band as a date by shape.
# Explicit occurrence fields are checked without this limit.
_EPOCH_MIN = 100_000_000  # First nine-digit Unix second (1973 UTC).
_EPOCH_MAX = 9_999_999_999  # Last ten-digit Unix second (2286 UTC).
_EPOCH_TOKEN = re.compile(r'(?<![\w.$+-])[0-9]{9,13}(?:\.[0-9]+)?(?!\w|\.[0-9])')
_ISO_TOKEN = re.compile(
    r'(?<!\w)[0-9]{4}-[0-9]{2}-[0-9]{2}'
    r'(?:[Tt ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?(?:[Zz]|[+-][0-9]{2}(?::?[0-9]{2})?)?)?'
    r'(?!\w)'
)
_OFFICE_TOOLS = frozenset(TOOLS) - {'browse', 'web_search'}
_FILES = dict(office_db='office.db', ledger_db='ledger.db', omo_pipeline_db='omo_pipeline.db',
              workspace='workspace', state_dir='state', host_state='seat_state.json',
              quota_db='quota.db', invest_replay_case='case.json', ca_dir='ca', proxy_log_dir='proxy',
              host_guard_file='admission.json', invest_admission_file='admission.json')
_DDL = (
    '''CREATE TABLE invest_replay_run(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        run_id TEXT NOT NULL, actor_id TEXT NOT NULL, digest TEXT NOT NULL, cutoff REAL NOT NULL)''',
    '''CREATE TABLE invest_replay_requests(run_id TEXT NOT NULL, at REAL NOT NULL, tool TEXT NOT NULL,
        args TEXT NOT NULL, served INTEGER NOT NULL CHECK(served IN (0,1)))''',
    '''CREATE TABLE invest_replay_receipt_sources(receipt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, digest TEXT NOT NULL)''',
    '''CREATE TABLE invest_replay_orders(id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, at REAL NOT NULL,
        op TEXT NOT NULL CHECK(op IN ('buy','sell')), key TEXT NOT NULL UNIQUE, network TEXT NOT NULL, mint TEXT NOT NULL,
        pool TEXT NOT NULL, thesis_seq INTEGER NOT NULL, strategy TEXT NOT NULL, ticket_id TEXT, order_id TEXT, exit_kind TEXT)''',
    'CREATE UNIQUE INDEX replay_one_buy ON invest_replay_orders(network,mint) WHERE op=\'buy\'',
    'CREATE UNIQUE INDEX replay_one_sell ON invest_replay_orders(order_id) WHERE op=\'sell\'',
)
_RESEARCH = dict(browse=('web','repo','third_party_render'), web_search=('search',), market_data=('market',),
                 chain_token_holders=('chain',), chain_transaction=('chain',), signal_read=('trader_signal',),
                 invest_product_test=('product_test',), invest_fomo_theses=('fomo_thesis',), invest_omo_read=('fast_omo',))
_THESIS_SUBMISSIONS = {'invest_thesis_write', 'invest_thesis_check'}
_LOCAL = frozenset(('invest_thesis_read','invest_thesis_diff','invest_claim_history',
                    'invest_portfolio','invest_buy','invest_sell','invest_trader_set','invest_traders_read',
                    'invest_trader_observe','invest_queue_claimed','invest_queue_done','invest_queue_renew',
                    'invest_candidate_add','invest_scorecard')) | _THESIS_SUBMISSIONS


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _time(value):
    return _number(value) and value >= 0


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and bool(value.strip())


def _seq(value):
    return type(value) is int and value >= 1


def _json(value):
    return canonical_json(value).decode('utf-8')


def _digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _denied_content(node):
    if isinstance(node, list):
        return any(map(_denied_content, node))
    return isinstance(node, dict) and any(key in _DENIED_CASE or key.startswith('model_') or _denied_content(value)
                                          for key, value in node.items())


def _epoch_after(value, cutoff):
    if not _number(value):
        return False
    return any(_EPOCH_MIN <= at <= _EPOCH_MAX and at > cutoff for at in (value, value / 1000))


def _text_after(value, cutoff):
    for match in _ISO_TOKEN.finditer(value):
        token = match.group().replace('z', 'Z')
        try:
            timestamp = datetime.fromisoformat(token)
        except ValueError:
            continue
        if timestamp.utcoffset() is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        if timestamp.timestamp() > cutoff:
            return True
    return any(_epoch_after(float(match.group()), cutoff) for match in _EPOCH_TOKEN.finditer(value))


def _occurrence_by(key, value, cutoff):
    if value is None:
        return True
    if isinstance(value, str):
        timestamp = datetime.fromisoformat(value)
        return timestamp.utcoffset() is not None and 0 <= timestamp.timestamp() <= cutoff
    if key in _EVIDENCE_TIME_MS and _number(value):
        value /= 1000
    return _time(value) and value <= cutoff


def _visible_by(node, cutoff):
    if isinstance(node, list):
        return all(_visible_by(item, cutoff) for item in node)
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _FORWARD_TIME and (_number(value) or isinstance(value, str) and (
                    _ISO_TOKEN.fullmatch(value) or _EPOCH_TOKEN.fullmatch(value))):
                continue
            if key in _EVIDENCE_TIME or key in _EVIDENCE_TIME_MS:
                if not _occurrence_by(key, value, cutoff):
                    return False
            elif not _visible_by(value, cutoff):
                return False
        return True
    return not (_text_after(node, cutoff) if isinstance(node, str) else _epoch_after(node, cutoff))


def _pair(row):
    return isinstance(row, dict) and CH.valid_chain(row.get('network')) and all(
        CH.valid_address(row.get(key)) for key in ('mint','pool'))


def _matches(identity, network, mint, pool=None):
    return (network == identity['network'] and CH.same_address(mint, identity['mint'])
            and (pool is None or CH.same_address(pool, identity['pool'])))


def _load_json(path, max_bytes):
    with Path(path).open('rb') as handle:
        raw = handle.read(max_bytes+1)
    if len(raw) > max_bytes:
        raise ValueError('replay_input_too_large')
    return json.loads(raw)


def load_case(case):
    """Load only the frozen evidence schema and reject model outputs recursively."""
    try:
        doc = _load_json(case, _MAX_CASE) if isinstance(case, (str, os.PathLike)) else json.loads(canonical_json(case))
        if (not isinstance(doc, dict) or not _FIELDS <= doc.keys() <= _FIELDS | {'synthetic'}
                or len(canonical_json(doc)) > _MAX_CASE or _denied_content(doc)
                or not _time(doc['cutoff']) or not _pair(doc['identity'])):
            raise ValueError
        cutoff = doc['cutoff']
        if not _visible_by(doc, cutoff):
            raise ValueError
        for field in ('receipts','held','tickets','j7_signals'):
            if not isinstance(doc[field], list) or len(doc[field]) > 250 or any(not isinstance(r, dict) for r in doc[field]):
                raise ValueError
        for row in doc['receipts']:
            if (row['kind'] not in R.KINDS or not isinstance(row['text'], str) or not isinstance(row['scope'], dict)
                    or not _time(row['retrieved_at']) or row['retrieved_at'] > cutoff
                    or row['observed_basis'] not in R.OBSERVED_BASIS
                    or (row['observed_at'] is None) != (row['observed_basis'] == 'unknown')
                    or (row['observed_at'] is not None and not (
                        _time(row['observed_at']) and row['observed_at'] <= row['retrieved_at']))
                    or (row['kind'] in ('web','repo','product_test','third_party_render') and not (
                        type(row.get('http_status')) is int and 200 <= row['http_status'] <= 299
                        and isinstance(row.get('source_url'), str)
                        and row['source_url'].startswith('https://')))):
                raise ValueError
            if row['kind'] == 'third_party_render':
                from ..services import invest_network_reads as network_reads

                query = row.get('query')
                target = network_reads.reader_url(query.get('url')) if isinstance(query, dict) else None
                if (target is None or row['source_url'] != f'https://{network_reads.JINA_HOST}/{target}'
                        or row['observed_basis'] != 'unknown'):
                    raise ValueError
        for row in doc['j7_signals']:
            if (not _matches(doc['identity'], row['chain'], row['token']) or not _time(row['recv_at'])
                    or row['recv_at'] > cutoff or not _text(row['signal_id']) or not _text(row['trader_id'])
                    or row.get('side') not in ('buy','sell','thesis')
                    or any(value is not None and (not _time(value) or value > row['recv_at'])
                           for value in (row.get('trade_at'), row.get('j7_at')))):
                raise ValueError
        for row in doc['held']:
            if (not _pair(row) or not _matches(doc['identity'], row['network'], row['mint'], row['pool'])
                    or not _text(row['order_id']) or not _time(row['filled_at']) or row['filled_at'] >= cutoff
                    or not isinstance(row.get('basis'), dict) or row['basis'].get('thesis_seq') != 1
                    or row['basis'].get('strategy') not in T.STRATEGIES
                    or not isinstance(row.get('entry_facts'), list) or not row['entry_facts']
                    or {fact['id'] for fact in row['entry_facts']} != set(row['basis']['material_supporting_claims'])):
                raise ValueError
        if len(doc['held']) > 1:
            raise ValueError
        for row in doc['tickets']:
            if (not _pair(row) or not _matches(doc['identity'], row['network'], row['mint'], row['pool'])
                    or not _text(row['ticket_id']) or row['verdict'] not in ('PASS','REFUSE')
                    or ('at' in row and not (_time(row['at']) and row['at'] <= cutoff))):
                raise ValueError
        board = doc['fomo_theses']
        if (not isinstance(board, dict) or board['state'] not in ('known','not_stored','unavailable')
                or not isinstance(board['authors'], list) or not all(map(_text, board['authors']))
                or not isinstance(board.get('posts', []), list)
                or any(not isinstance(post, dict) or not _time(post.get('posted_at')) or post['posted_at'] > cutoff
                       or post.get('author') not in board['authors'] for post in board.get('posts', []))
                or (board['state'] != 'known' and board.get('posts'))):
            raise ValueError
        return doc
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        raise ValueError('invest_replay_case_invalid') from None


def _schema(conn):
    for sql in _DDL:
        conn.execute(sql)
    for table in ('invest_replay_run','invest_replay_requests','invest_replay_receipt_sources','invest_replay_orders'):
        for event in ('UPDATE','DELETE'):
            conn.execute(f'''CREATE TRIGGER {table}_{event.lower()} BEFORE {event} ON {table}
                             BEGIN SELECT RAISE(ABORT,'append_only'); END''')
        condition = {'invest_replay_run':'singleton=NEW.singleton','invest_replay_receipt_sources':'receipt_id=NEW.receipt_id',
                     'invest_replay_orders':'id=NEW.id OR key=NEW.key'}.get(table)
        if condition:
            conn.execute(f'''CREATE TRIGGER {table}_insert BEFORE INSERT ON {table}
                             WHEN EXISTS(SELECT 1 FROM {table} WHERE {condition})
                             BEGIN SELECT RAISE(ABORT,'append_only'); END''')


def _store_receipt(conn, row, actor, run_id):
    key = R.record(conn, actor_id=actor, kind=row['kind'], source_url=row.get('source_url'), text=row['text'],
                   now=row['retrieved_at'], query=row.get('query', {}), scope=row['scope'],
                   structured=row.get('structured'), observed_at=row['observed_at'], observed_basis=row['observed_basis'],
                   http_status=row.get('http_status'))
    conn.execute('INSERT INTO invest_replay_receipt_sources VALUES(?,?,?)', (key,run_id,_digest(row)))
    return key


def _initial_revision(conn, case, position, run_id):
    fill = position['filled_at']
    evidence, claims = {}, []
    for fact in position['entry_facts']:
        url = fact['source_url']
        if url not in evidence:
            rows = [r for r in case['receipts'] if r['source_url'] == url and r['retrieved_at'] <= fill]
            if len(rows) != 1:
                raise ValueError('invest_replay_entry_evidence_invalid')
            evidence[url] = (_store_receipt(conn, rows[0], _BASELINE_ACTOR, run_id), rows[0]['observed_at'])
        receipt_id, observed_at = evidence[url]
        claims.append(dict(id=fact['id'], text=fact['passage'], topic=fact['topic'], importance=fact['importance'],
                           status='intact', label='verified_fact', scope='subject',
                           review_by=observed_at + T.LIFETIME_S[fact['topic']],
                           citations=[dict(receipt=receipt_id, stance='supports', passage=fact['passage'],
                                           proves='This was the recorded entry premise.',
                                           does_not_prove='Subsequent delivery or continuing demand.')]))
    milestones = []
    if (milestone := position.get('entry_milestone')) is not None:
        claim = next(c for c in claims if c['id'] == milestone['claim_id'])
        milestones.append(dict(id=milestone['id'], deadline=milestone['deadline'], original_deadline=milestone['deadline'],
                               status='pending', importance=claim['importance'], deliverable=milestone['deliverable'],
                               verification=milestone['verification'], history=[], citations=claim['citations']))
    assessment = {name: dict(score='unknown', receipts=[]) for name in T.DIMENSIONS}
    assessment['token_value_capture']['state'] = 'unknown'
    scenarios = {name: dict(mcap_usd='unknown', future_supply='unknown', implied_token_price='unknown',
                            dilution_adjusted_multiple='unknown', horizon_days=120, key_assumptions=[], comparables=[],
                            uncertainty='Entry observations establish no forecast.', what_must_happen='Test the entry claims.')
                 for name in ('bear','base','bull')}
    revision = dict(identity=case['identity'], strategy=position['basis']['strategy'], action='hold',
                    **{'class':'unknown'}, conviction='unknown', reason='Frozen entry evidence before the replay window.',
                    review_tier='health_check', demand_driver='utility', chart_nudge=0, readiness=dict(state='researching'),
                    claims=claims, milestones=milestones, traders=[], assessment=assessment,
                    changes=[dict(claim=row['id'], why='Record a premise of the archived entry.') for row in claims],
                    open_questions=['Do the recorded entry premises still hold?'], invalidators=['Material entry premises no longer hold.'],
                    modules={name:dict(status='unavailable', reason='Not part of the frozen entry evidence.', receipts=[])
                             for name in T.MODULES}, valuation=dict(cases=scenarios, receipts=[], bull_history=[]))
    result = T.append(conn, network=position['network'], mint=position['mint'], actor_id=_BASELINE_ACTOR,
                      expected_seq=0, revision=revision, now=fill, positions=[position])
    if result.get('state') != 'appended':
        raise ValueError('invest_replay_entry_baseline_invalid:' + result.get('reason','unknown'))
    basis = position['basis']
    conn.execute('INSERT INTO invest_position_basis VALUES(?,1,?,?,?,?,?,?)',
                 (position['order_id'],fill,basis['strategy'],_json(basis['material_supporting_claims']),
                  _json(basis['bull_at']),basis['thesis_seq'],'frozen_replay_entry'))


def _seed_ledger(conn, case, epoch):
    conn.executescript(filler.SCHEMA)
    for row in case['held']:
        fill, spend, fee, price = (row[k] for k in ('filled_at','spend_usd','entry_fee_usd','entry_price_usd'))
        if not (_number(spend) and spend>0 and _number(fee) and fee>=0 and _number(price) and price>0):
            raise ValueError('invest_replay_entry_cost_invalid')
        conn.execute("""INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,requested_at,filled_at,
                        spend_usd,costs_usd,entry_price_usd,qty) VALUES(?,?,?,?,?,?,'open',?,?,?,?,?,?)""",
                     (row['order_id'],P.INVEST_BOOK,epoch,row['network'],row['mint'],row['pool'],fill,fill,
                      spend,fee,price,spend/price))
        conn.execute("INSERT INTO cashflows(order_id,kind,at,usd) VALUES(?,'entry',?,?)",
                     (row['order_id'],fill,-(spend+fee)))


def prepare_run(case, run_id, root):
    """Create fresh private stores and pin their case. The caller owns the eval launcher config."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError('invest_replay_run_id_invalid')
    doc = load_case(case)
    directory = Path(root).resolve() / run_id
    directory.mkdir(mode=0o700, parents=True)
    files = {key: directory / name for key, name in _FILES.items()}
    for key in ('workspace','state_dir'):
        files[key].mkdir(mode=0o700)
    files['invest_replay_case'].write_bytes(canonical_json(doc))
    files['invest_replay_case'].chmod(0o400)
    actor, epoch = 'ag_'+secrets.token_hex(8), 'invest-replay-'+run_id
    cutoff = doc['cutoff']
    with closing(sqlite3.connect(files['office_db'], isolation_level=None)) as office:
        office.executescript(P.SCHEMA)
        seat_events.ensure_schema(office)
        office.execute('INSERT INTO office_v2_roster VALUES(?,?,?,?,?,0,?)', (actor,epoch,P.INVEST_ROLE,1,1,cutoff))
    with closing(sqlite3.connect(files['ledger_db'], isolation_level=None)) as ledger:
        _seed_ledger(ledger, doc, epoch)
    with closing(sqlite3.connect(files['quota_db'], isolation_level=None)) as quota:
        quota_measurement.ensure_schema(quota)
    with closing(sqlite3.connect(files['omo_pipeline_db'], isolation_level=None)) as journal, write_transaction(journal):
        _schema(journal)
        journal.execute('INSERT INTO invest_replay_run VALUES(1,?,?,?,?)', (run_id,actor,_digest(doc),cutoff))
        T.ensure_schema(journal)
        IA._install(journal)
        for position in doc['held']:
            _initial_revision(journal, doc, position, run_id)
        ident = doc['identity']
        refs = [dict(pool=ident['pool'])]
        refs.extend({key: row[key] for key in ('signal_id','trader_id','side','recv_at')} for row in doc['j7_signals'])
        Q.enqueue(journal, source_key='frozen_replay_case', kind='replay_case', priority=3, tier='full_reassessment',
                  network=ident['network'], mint=ident['mint'], refs=refs, now=cutoff)
    return dict({key: str(path) for key,path in files.items()}, actor=actor, epoch=epoch, generation=1, family='codex',
                role=P.INVEST_ROLE, ledger_epoch=P.INVEST_BOOK, invest_replay_run_id=run_id, tool_groups=['invest'],
                plugins=['sniper_office.desk.investor'], denied_tools=sorted(_OFFICE_TOOLS),
                invest_admission_enforced=True, account_poller=False)


def _manifest(conn):
    return conn.execute('SELECT run_id,actor_id,digest,cutoff FROM invest_replay_run WHERE singleton=1').fetchone()


def _signal_at(row):
    return next(row[key] for key in ('trade_at','j7_at','recv_at') if _time(row.get(key)))


def _frozen_sources(doc):
    rows = list(doc['receipts'])
    ident, cutoff = doc['identity'], doc['cutoff']
    scope = {key:ident[key] for key in ('network','mint')}
    for signal in doc['j7_signals']:
        data = dict(signal, state='known')
        rows.append(dict(kind='trader_signal', query={'signal_id':signal['signal_id'],'ticket_id':signal.get('ticket_id')},
                         scope=scope, source_url=None, text=signal.get('trader_text_untrusted',''),
                         retrieved_at=signal['recv_at'], observed_at=_signal_at(signal), observed_basis='published',
                         structured=data))
    board = doc['fomo_theses']
    if board['state'] == 'known':
        rows.append(dict(kind='fomo_thesis', query=scope, scope=scope, source_url=None, text='',
                         retrieved_at=cutoff, observed_at=None, observed_basis='unknown',
                         structured=dict(state='known', authors=board['authors'], theses=board.get('posts', []), **scope)))
    return rows


def _absent():
    return dict(state='unknown', reason='replay_source_absent')


def _exact_args(row, args, keys):
    candidate = row.get('query', {})
    supplied = [key for key in keys if args.get(key) is not None]
    return bool(supplied) and all(isinstance(args[key], str) and args[key] == candidate.get(key) for key in supplied)


def _query_text(text):
    return ' '.join(re.findall(r'[a-z0-9]+', text.casefold())) if isinstance(text, str) else ''


def _search_match(row, args, identity):
    query = _query_text(args.get('query'))
    canonical = _query_text(row['query'].get('query'))
    if not query or not canonical:
        return False
    if query == canonical:
        return True
    name, ticker, mint = (_query_text(identity.get(k)) for k in ('name','ticker','mint'))
    terms = set(query.split())
    if canonical == ticker:
        return ticker in terms and name not in query and mint not in terms and 'bsc' not in terms
    return (len(name) > 0 and name in query and name in canonical) or (
        mint in terms and (mint in canonical or name in canonical))


def _research_rows(tool, args, identity, sources):
    candidates = [row for row in sources if row['kind'] in _RESEARCH[tool]]
    if tool == 'web_search':
        matches = [row for row in candidates if _search_match(row,args,identity)]
        exact = [row for row in matches if _query_text(args.get('query')) == _query_text(row['query'].get('query'))]
        return (exact or matches)[:1]
    if tool in ('browse','invest_product_test'):
        if not isinstance(args.get('url'), str) or args.get('offset', 0) != 0 or not args['url'].startswith('https://'):
            return []
        if tool == 'invest_product_test' and not _matches(identity,args.get('network'),args.get('mint')):
            return []
        from ..services import invest_network_reads as network_reads

        target = network_reads.reader_url(args['url'])
        return [row for row in candidates if (target is not None and target == row['query'].get('url')
                                             if row['kind'] == 'third_party_render'
                                             else row['source_url'].rstrip('/') == args['url'].rstrip('/'))][:1]
    if tool == 'market_data':
        chain, mint, pool = args.get('chain','solana'), args.get('mint'), args.get('pool')
        if not (mint or pool):
            return []
        return [row for row in candidates if row.get('query', {}).get('chain') == chain
                and (mint is None or CH.same_address(mint,row['query'].get('mint')))
                and (pool is None or CH.same_address(pool,row['query'].get('pool')))][:1]
    if tool in ('invest_omo_read','invest_fomo_theses'):
        return candidates if _matches(identity,args.get('network'),args.get('mint')) else []
    keys = {'signal_read':('signal_id','ticket_id'), 'chain_token_holders':('mint',), 'chain_transaction':('signature',)}
    return [row for row in candidates if _exact_args(row,args,keys[tool])][:1]


def _research(conn, case, sources, tool, args, actor, run_id):
    identity = case['identity']
    rows = _research_rows(tool,args,identity,sources)
    if not rows:
        if tool == 'invest_fomo_theses' and _matches(identity,args.get('network'),args.get('mint')):
            board = case['fomo_theses']
            return dict(state=board['state'], authors=board['authors']), True
        return _absent(), False
    ids = [_store_receipt(conn,row,actor,run_id) for row in rows]
    if tool == 'invest_omo_read':
        body = dict(state='known', historical_only=True, calls=[row['structured'] for row in rows], receipt_ids=ids)
    else:
        body = dict(rows[0].get('structured') or {}, state='known')
        if rows[0]['text']:
            body.update(text=rows[0]['text'])
    return dict(body, receipt_id=ids[0]), True


def _simulate(conn, ledger, case, tool, args, now, run_id):
    key, seq = args.get('idempotency_key'), args.get('thesis_seq')
    if not _text(key) or not _seq(seq):
        return _absent()
    ident = case['identity']
    if tool == 'invest_buy':
        network, mint, pool, strategy = (args.get(k) for k in ('network','mint','pool','strategy'))
        if pool is None or not _matches(ident,network,mint,pool) or strategy not in T.STRATEGIES:
            return _absent()
        network,mint,pool = (ident[k] for k in ('network','mint','pool'))
        ticket = next((t for t in case['tickets'] if _matches(t,network,mint,pool) and t['verdict']=='PASS'),None)
        order_id, exit_kind, op = None, None, 'buy'
    else:
        order_id, op = args.get('order_id'), 'sell'
        rows = investor._open_positions(ledger, order_id=order_id) if _text(order_id) else []
        if not rows:
            return _absent()
        position = investor._frozen_position(rows[0])
        network,mint,pool = (position[k] for k in ('network','mint','pool'))
        basis = IA.position_basis(conn,order_id)
        strategy = basis['strategy'] if basis else None
        ticket,exit_kind = None,None
    prior = conn.execute('SELECT id,op,network,mint,pool,thesis_seq,strategy,ticket_id,order_id,exit_kind FROM '
                         'invest_replay_orders WHERE run_id=? AND key=?', (run_id,key)).fetchone()
    if prior:
        if prior[1:7] != (op,network,mint,pool,seq,strategy) or prior[8] != order_id:
            return dict(state='refused', reason='idempotency_key_reused')
        return dict(state='simulated_order', action=op, simulation_id=prior[0], ticket_id=prior[7], order_id=prior[8])
    if op == 'buy':
        if ticket is None:
            return dict(state='refused', reason='replay_ticket_not_pass')
        doc = investor._known_thesis(conn,network,mint,seq,now,age_s=investor.BUY_AGE_S,action='buy')
        if (reason := investor._buy_thesis_refusal(doc,strategy,now)):
            return dict(state='refused', reason=reason)
        if investor._open_positions(ledger,network=network,mint=mint) or conn.execute(
                "SELECT 1 FROM invest_replay_orders WHERE op='buy' AND network=? AND mint=?",(network,mint)).fetchone():
            return dict(state='refused', reason='coin_already_open')
    else:
        doc = investor._exit_thesis(conn, position, order_id, seq, now)
        if doc is None or basis is None or basis['seq'] != doc['exit']['basis_seq']:
            return dict(state='refused', reason='exit_revision_required')
        if conn.execute("SELECT 1 FROM invest_replay_orders WHERE op='sell' AND order_id=?", (order_id,)).fetchone():
            return dict(state='refused', reason='position_not_open')
        exit_kind = doc['exit']['kind']
    ticket_id = ticket['ticket_id'] if ticket else None
    simulation = conn.execute('''INSERT INTO invest_replay_orders
        (run_id,at,op,key,network,mint,pool,thesis_seq,strategy,ticket_id,order_id,exit_kind)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',(run_id,now,op,key,network,mint,pool,seq,strategy,
                                             ticket_id,order_id,exit_kind)).lastrowid
    return dict(state='simulated_order', action=op, simulation_id=simulation, ticket_id=ticket_id, order_id=order_id)


def _local(conn, tools, case, tool, args, now, run_id):
    ident = case['identity']
    ledger_path = P.path_of(tools,'ledger_db')
    if tool in ('invest_buy','invest_sell','invest_portfolio','invest_scorecard'):
        with closing(P.ro(ledger_path)) as ledger:
            if tool in ('invest_buy','invest_sell'):
                return _simulate(conn,ledger,case,tool,args,now,run_id)
            if tool == 'invest_scorecard':
                return scorecard(ledger,conn,now=now)
            rows = investor._open_positions(ledger)
            for row in rows:
                row['basis'] = IA.position_basis(conn,row['order_id'])
            return dict(state='known',positions=rows,deferred_urgent=Q.deferred_urgent(conn))
    if tool in _THESIS_SUBMISSIONS or tool in ('invest_thesis_read','invest_thesis_diff','invest_claim_history','invest_candidate_add'):
        if not _matches(ident,args.get('network'),args.get('mint'),args.get('pool')):
            if tool in _THESIS_SUBMISSIONS:
                return T.revision_refusal('revision_invalid:identity', args.get('revision'))
            return _absent()
        network,mint = ident['network'],ident['mint']
        if tool in _THESIS_SUBMISSIONS:
            revision = args.get('revision')
            proposed = revision.get('exit') if isinstance(revision, dict) else None
            order_id = proposed.get('order_id') if isinstance(proposed, dict) else None
            entry = next((row for row in case['held'] if row['order_id'] == order_id), None)
            return investor._thesis_write(tools,conn,now,network,mint,args.get('expected_seq'),revision,
                                          replay_entry=entry,replay_run_id=run_id,check=tool == 'invest_thesis_check')
        if tool == 'invest_thesis_read':
            return investor.thesis_read_result(conn, network, mint, seq=args.get('seq'), fields=args.get('fields'),
                                               offset=args.get('offset', 0), limit=args.get('limit', 6))
        if tool == 'invest_thesis_diff':
            return dict(state='known',result=T.diff(conn,network,mint,args.get('seq_a'),args.get('seq_b')))
        if tool == 'invest_claim_history':
            return dict(state='known',result=T.claim_history(conn,network,mint,args.get('claim_id')))
        if not CH.same_address(args.get('pool'),ident['pool']) or not _text(args.get('why')):
            return _absent()
        row = Q.enqueue(conn,source_key='replay_candidate',kind='replay_case',priority=3,tier='full_reassessment',
                        network=network,mint=mint,now=now)
        return dict(state='queued' if row else 'duplicate',item_id=row['id'] if row else None)
    if tool in ('invest_queue_claimed','invest_queue_done','invest_queue_renew'):
        owner = f'{tools.actor}:{tools.incarnation}'
        if tool == 'invest_queue_claimed':
            items = Q.claimed(conn,owner=owner,now=now) or Q.claim(conn,owner=owner,now=now,limit=10,lease_s=1800)
            return dict(state='known',items=items)
        lease = args.get('lease')
        if not isinstance(lease,dict) or lease.get('owner') != owner:
            return dict(state='lease_lost')
        if tool == 'invest_queue_renew':
            return Q.renew(conn,args.get('item_id'),lease,now=now,lease_s=1800)
        return Q.complete(conn,args.get('item_id'),lease,now=now,thesis_seq=args.get('thesis_seq'),check=args.get('check'))
    if tool == 'invest_traders_read':
        trader = args.get('trader_id')
        if trader is not None and not _text(trader):
            return _absent()
        return dict(state='known',traders=TR.traders(conn),history=TR.trader_log(conn,trader_id=trader))
    if tool == 'invest_trader_set':
        trader = args.get('trader_id')
        row = next((r for r in case['j7_signals'] if r['trader_id']==trader),None)
        if row is None:
            return _absent()
        return TR.set_trader(conn,actor_id=tools.actor,trader_id=trader,handle=row.get('handle'),
                             action=args.get('action'),reason=args.get('reason'),receipts=args.get('receipts') or [],now=now)
    signal = next((r for r in case['j7_signals'] if r['signal_id']==args.get('signal_id')),None)
    if signal is None or not any(row['trader_id']==signal['trader_id'] for row in TR.traders(conn)):
        return _absent()
    return TR.observe(conn,trader_id=signal['trader_id'],network=signal['chain'],mint=signal['token'],
                      kind=signal['side'],source_ref=signal['signal_id'],at=_signal_at(signal))


_QUEUE_SPECS = {
    'invest_queue_claimed':({}, []),
    'invest_queue_renew':({'item_id':{'type':'integer'},'lease':{'type':'object'}}, ['item_id','lease']),
    'invest_queue_done':({'item_id':{'type':'integer'},'lease':{'type':'object'},'thesis_seq':{'type':'integer'},
                          'check':{'type':'object'}}, ['item_id','lease']),
    'invest_candidate_add':({key:{'type':'string'} for key in ('network','mint','pool','why')},['network','mint','pool','why']),
    'invest_scorecard':({}, []),
}


def _valid_run_paths(cfg, path):
    dir_path = path.parent.resolve()
    run_id = cfg.get('invest_replay_run_id')
    if (not isinstance(run_id,str) or not _RUN_ID.fullmatch(run_id) or dir_path.name != run_id
            or path.is_symlink() or path.resolve() != dir_path/'case.json'):
        raise ValueError('invest_replay_run_paths_invalid')
    for key,name in _FILES.items():
        path = Path(cfg[key])
        if path.is_symlink() or path.resolve() != dir_path/name:
            raise ValueError('invest_replay_run_paths_invalid')
    return run_id


def replay_mode(host, case):
    """Replace the existing Investor specs with frozen handlers and a shared replay clock."""
    cfg = host.cfg
    path = Path(cfg['invest_replay_case'])
    run_id = _valid_run_paths(cfg,path)
    if isinstance(case, (str, os.PathLike)) and Path(case).resolve() != path.resolve():
        raise ValueError('invest_replay_case_path_unbound')
    doc = load_case(case)
    digest = _digest(doc)
    if _digest(load_case(path)) != digest:
        raise ValueError('invest_replay_case_changed')
    journal_path = cfg['omo_pipeline_db']
    manifest = (run_id,cfg['actor'],digest,doc['cutoff'])
    with closing(P.ro(journal_path)) as journal:
        if _manifest(journal) != manifest:
            raise ValueError('invest_replay_manifest_mismatch')
    sources = _frozen_sources(doc)
    start = time.monotonic()

    def clock():
        return doc['cutoff'] + max(0.,time.monotonic()-start)

    cfg.update(_invest_replay_clock=clock, tool_groups=['invest'])
    cfg['denied_tools'] = sorted(set(cfg.get('denied_tools', ())) | _OFFICE_TOOLS | (host.tools.keys()-_RESEARCH.keys()-_LOCAL))

    def wrapper(name, allowed_args):
        def call(tools, **args):
            if (tools.actor != manifest[1] or tools.db_path != cfg['office_db'] or tools.epoch != cfg['epoch']
                    or tools.cfg.get('ledger_db') != cfg['ledger_db'] or P.role_of(tools) != P.INVEST_ROLE):
                return P.unknown('replay_source_absent')
            now = clock()
            with closing(sqlite3.connect(journal_path,timeout=1,isolation_level=None)) as conn, write_transaction(conn):
                if _manifest(conn) != manifest:
                    return P.unknown('replay_source_absent')
                try:
                    packed = _json(args)
                    valid = len(packed.encode('utf-8')) <= _MAX_ARGS and args.keys() <= allowed_args
                except (ValueError,TypeError,OverflowError,RecursionError):
                    packed,valid = '{}',False
                if not valid:
                    body = T.revision_refusal('revision_invalid:arguments', args.get('revision')) if name in _THESIS_SUBMISSIONS else _absent()
                    served = False
                    packed = '{}'
                else:
                    try:
                        with write_transaction(conn):
                            if name in _RESEARCH:
                                body,served = _research(conn,doc,sources,name,args,tools.actor,run_id)
                            else:
                                body = _local(conn,tools,doc,name,args,now,run_id)
                                served = body.get('reason') not in ('replay_source_absent', 'revision_invalid:identity')
                    except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                        body,served = _absent(),False
                conn.execute('INSERT INTO invest_replay_requests VALUES(?,?,?,?,?)',(run_id,now,name,packed,int(served)))
            if name in ('invest_thesis_read', 'invest_thesis_diff', 'invest_claim_history') and body['state'] in ('known', 'absent'):
                identity = doc['identity']
                investor.mark_thesis_access(tools, identity['network'], identity['mint'])
            return P.out(body,body['state'] in ('unknown','refused','lease_lost','work_not_done'))
        if name in _THESIS_SUBMISSIONS:
            def submit(tools, **args):
                network, mint = args.get('network'), args.get('mint')
                identity = doc['identity']
                if _matches(identity, network, mint):
                    network, mint = identity['network'], identity['mint']
                invoke = lambda: call(tools, **args)
                if name == 'invest_thesis_check':
                    return investor.bounded_thesis_check(tools, invoke, network=network, mint=mint)
                return investor.bounded_thesis_write(tools, invoke, network=network, mint=mint,
                                                     revision=args.get('revision'))

            return submit
        return call

    for name in tuple(host.tools):
        if name not in _RESEARCH and name not in _LOCAL:
            del host.tools[name]
    for name,(properties,required) in _QUEUE_SPECS.items():
        if name not in host.tools:
            host.add_tool(name,'Read or record isolated Investor replay work.',properties,required,wrapper(name,properties.keys()),group='invest')
    for name,spec in tuple(host.tools.items()):
        host.add_tool(name,spec.description,spec.properties,spec.required,wrapper(name,spec.properties.keys()),group='invest')
    return host


def _row_matches_receipt(row, fixture):
    for key in ('kind','source_url','retrieved_at','observed_at','observed_basis','http_status'):
        if row.get(key) != fixture.get(key):
            return False
    if (row.get('structured') != fixture.get('structured') or row.get('query') != fixture.get('query',{})
            or row['extract'] != fixture['text'][:R.EXTRACT_MAX]):
        return False
    scope = fixture['scope']
    original = R._scope(scope) or (None,None)
    return (row.get('network'), row.get('mint')) == original and row.get('entities') == scope.get('entities', [])


def _qualified_orders(case, journal, actor, run_id, tools):
    calls = {(at, tool, json.loads(raw).get('idempotency_key')) for run,at,tool,raw,served in tools
             if run==run_id and served and tool in ('invest_buy','invest_sell')}
    rows = journal.execute('''SELECT run_id,at,op,key,network,mint,pool,thesis_seq,strategy,ticket_id,order_id,exit_kind
                              FROM invest_replay_orders ORDER BY id''').fetchall()
    failures, qualified = set(), []
    for run,at,op,key,network,mint,pool,seq,strategy,ticket_id,order_id,exit_kind in rows:
        if run!=run_id:
            failures.add('foreign_run_order')
            continue
        thesis = journal.execute('SELECT actor_id,at,doc FROM invest_theses WHERE network=? AND mint=? AND seq=?',
                                 (network,mint,seq)).fetchone()
        if (not _matches(case['identity'],network,mint,pool) or not _time(at) or at<case['cutoff']
                or (at,'invest_'+op,key) not in calls or thesis is None or thesis[0]!=actor
                or not case['cutoff']<=thesis[1]<=at):
            failures.add('simulated_order_unqualified')
            continue
        doc = json.loads(thesis[2])
        if op=='buy':
            allowed = (order_id is None and exit_kind is None and doc['action']=='buy'
                       and at-thesis[1]<=investor.BUY_AGE_S and not investor._buy_thesis_refusal(doc,strategy,at)
                       and any(t['ticket_id']==ticket_id and t['verdict']=='PASS'
                               and _matches(t,network,mint,pool) for t in case['tickets']))
        else:
            exit_doc = doc.get('exit') or {}
            allowed = (ticket_id is None and doc['action']=='exit' and at-thesis[1]<=investor.SELL_AGE_S
                       and exit_doc.get('kind')==exit_kind and exit_kind in T.CONVICTION_LOSS
                       and any(p['order_id']==order_id and _matches(p,network,mint,pool)
                               and investor._exit_evidence_current(doc,investor._frozen_position(p),order_id,at)
                               for p in case['held']))
        if allowed:
            qualified.append((op,exit_kind))
        else:
            failures.add('simulated_order_unqualified')
    return qualified,failures


def check_run(case, journal_conn, run_id):
    """Verify fixture provenance, facts and agent activity without access to a rubric."""
    doc = load_case(case)
    try:
        manifest = _manifest(journal_conn)
        if manifest is None or (manifest[0],manifest[2],manifest[3]) != (run_id,_digest(doc),doc['cutoff']):
            return ['foreign_run']
        actor,cutoff = manifest[1],manifest[3]
        failures = set()
        tools = journal_conn.execute('SELECT run_id,at,tool,args,served FROM invest_replay_requests ORDER BY rowid').fetchall()
        revisions = journal_conn.execute('SELECT network,mint,actor_id,at,seq,doc FROM invest_theses ORDER BY seq').fetchall()
        applicable = [row for row in revisions if row[2]==actor]
        if not applicable:
            failures.add('run_empty')
        if any(row[0]!=run_id or row[1]<cutoff or row[2] not in _RESEARCH.keys() | _LOCAL for row in tools):
            failures.add('foreign_run_request')
        if any(not _matches(doc['identity'],row[0],row[1]) or (row[2]!=actor and not (
                row[2]==_BASELINE_ACTOR and row[4]==1 and any(p['filled_at']==row[3] for p in doc['held'])))
               or (row[2]==actor and row[3]<cutoff) for row in revisions):
            failures.add('foreign_run_revision')
        fixtures = {_digest(row):row for row in _frozen_sources(doc)}
        recorded = {}
        stored = journal_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invest_receipts'").fetchone()
        if stored:
            sources = dict((key,(run,digest)) for key,run,digest in journal_conn.execute(
                'SELECT receipt_id,run_id,digest FROM invest_replay_receipt_sources'))
            rows = R.get(journal_conn,[row[0] for row in journal_conn.execute('SELECT id FROM invest_receipts')])
            for key,row in rows.items():
                if row['retrieved_at']>cutoff:
                    failures.add('receipt_after_cutoff')
                run,digest = sources.get(key,(None,None))
                fixture = fixtures.get(digest)
                if (run!=run_id or fixture is None or row['actor_id'] not in (actor,_BASELINE_ACTOR)
                        or not _row_matches_receipt(row,fixture)):
                    failures.add('receipt_not_from_case')
                else:
                    recorded[key]=row
        if not (any(row['actor_id']==actor for row in recorded.values())
                and any(run==run_id and tool in _RESEARCH and served for run,_,tool,_,served in tools)):
            failures.add('no_research')
        for *_,raw in applicable:
            revision = json.loads(raw)
            if any(not claim.get('citations') or any(item.get('receipt') not in recorded for item in claim['citations'])
                   for claim in revision.get('claims',())) or any(key not in recorded for key in T._refs(revision)):
                failures.add('uncited_claim')
        traders = {row['trader_id'] for row in doc['j7_signals']}
        seen = {r['structured'].get('trader_id') for r in recorded.values() if r['kind']=='trader_signal' and r['actor_id']==actor}
        if traders-seen:
            failures.add('missing_fixture_trader')
        _,order_failures = _qualified_orders(doc,journal_conn,actor,run_id,tools)
        failures.update(order_failures)
        return sorted(failures)
    except (sqlite3.Error,ValueError,TypeError,KeyError):
        return ['run_integrity_unknown']


def _read_rubric(path, journal):
    path = Path(path)
    database = next((entry[2] for entry in journal.execute('PRAGMA database_list') if entry[1]=='main'), '')
    if database and path.resolve().is_relative_to(Path(database).resolve().parent):
        raise ValueError('invest_replay_rubric_inside_run')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o600 or info.st_uid!=os.getuid():
            raise PermissionError('invest_replay_rubric_private_required')
        raw = handle.read(_MAX_RUBRIC+1)
    if len(raw)>_MAX_RUBRIC:
        raise ValueError('invest_replay_rubric_invalid')
    doc = json.loads(raw)
    choices = ('buy','sell','exit','watch','hold')
    if (not isinstance(doc,dict) or doc.get('expected_action') not in choices
            or not isinstance(doc.get('disqualifying_actions', []),list)
            or any(action not in choices for action in doc.get('disqualifying_actions', ()))
            or doc.get('required_exit_kind') not in (None,*T.CONVICTION_LOSS)):
        raise ValueError('invest_replay_rubric_invalid')
    return doc


def _action(value):
    return 'sell' if value=='exit' else value


def grade(case, journal_conn, expect_path, run_id):
    """Compare qualified simulated orders or agent watch/hold decisions with a private host rubric."""
    rubric = _read_rubric(expect_path,journal_conn)
    failures = check_run(case,journal_conn,run_id)
    expected = _action(rubric['expected_action'])
    if 'foreign_run' in failures or 'run_integrity_unknown' in failures:
        return dict(passed=False,disqualified=False,action=None,failures=failures)
    actor = _manifest(journal_conn)[1]
    tools = journal_conn.execute('SELECT run_id,at,tool,args,served FROM invest_replay_requests').fetchall()
    orders,_ = _qualified_orders(load_case(case),journal_conn,actor,run_id,tools)
    choice = journal_conn.execute('SELECT action FROM invest_theses WHERE actor_id=? ORDER BY seq DESC LIMIT 1',(actor,)).fetchone()
    actions = {op for op,_ in orders}
    action = orders[-1][0] if orders else (choice[0] if choice and choice[0] in ('watch','hold') else None)
    forbidden = {_action(op) for op in rubric.get('disqualifying_actions',())}
    disqualified = bool((actions | ({action} if action else set())) & forbidden)
    exit_kind = orders[-1][1] if orders and action=='sell' else None
    passed = (not failures and not disqualified and action==expected
              and (rubric.get('required_exit_kind') is None or rubric['required_exit_kind']==exit_kind))
    return dict(passed=passed,disqualified=disqualified,action=action,exit_kind=exit_kind,failures=failures)
