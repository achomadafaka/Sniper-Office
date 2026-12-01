from contextlib import closing
import json
import sqlite3

import pytest

from sniper_office import quota_measurement
from sniper_office.desk import cluster_watch, filler, j7
from sniper_office.services import invest_ingest as I, invest_queue as Q, invest_receipts as R
from sniper_office.services import invest_thesis as T, invest_traders as TR


ACTOR = 'omo-investor'
MINT = 'A' * 32
POOL = 'B' * 32
OTHER_POOL = 'C' * 32
OTHER_MINT = 'D' * 32
NOW = 100_000.


@pytest.fixture
def databases(tmp_path):
    with (
        closing(sqlite3.connect(tmp_path / 'journal.db', isolation_level=None)) as journal,
        closing(sqlite3.connect(tmp_path / 'j7.db', isolation_level=None)) as signals,
        closing(sqlite3.connect(tmp_path / 'ledger.db', isolation_level=None)) as ledger,
        closing(sqlite3.connect(tmp_path / 'cluster.db', isolation_level=None)) as cluster,
    ):
        signals.executescript(j7.SCHEMA)
        ledger.executescript(filler.SCHEMA)
        cluster.executescript(cluster_watch.SCHEMA)
        proof = R.record(journal, actor_id=ACTOR, kind='trader_signal', source_url=None, text='', now=NOW-180,
                         query={}, scope=dict(network='solana', mint=MINT),
                         structured=dict(trader_id='listed', signal_id='fixture_prior_signal'))
        assert TR.set_trader(journal, actor_id=ACTOR, trader_id='listed', action='add',
                             reason='Fixture tech evidence.', receipts=[proof], now=NOW-179)['state'] == 'recorded'
        yield journal, dict(j7=signals, ledger=ledger, cluster=cluster)


def _signal(conn, ident='sell-1', *, side='sell', mint=MINT, trader='listed', at=NOW-35,
            window=None, outcome=None, usd=None):
    conn.execute("""INSERT INTO j7_signals(signal_id,kind,trader_id,chain,token,side,text,trade_at,recv_at,watch_until,outcome_json,usd)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (ident, 'thesis' if side == 'thesis' else 'trade', trader, 'solana', mint, side,
                  'raw text must stay upstream', at, at+5, window, json.dumps(outcome) if outcome else None, usd))


def _trader_action(conn, action, at=NOW, trader='incoming'):
    receipts = []
    if action == 'add':
        receipts.append(R.record(conn, actor_id=ACTOR, kind='trader_signal', source_url=None, text='', now=at-1,
                                 query={}, scope=dict(network='solana', mint=MINT),
                                 structured=dict(trader_id=trader, signal_id=f'proof-{at}')))
    result = TR.set_trader(conn, actor_id=ACTOR, trader_id=trader, action=action,
                           reason='Fixture trader decision.', receipts=receipts, now=at)
    assert result['state'] == 'recorded'
    return result['seq']


def _order(conn, *, ident='held', mint=MINT, pool=POOL, at=NOW-60, book='omo-invest', voided=None):
    conn.execute("""INSERT INTO orders(order_id,book_id,epoch_id,network_id,mint,pool,state,
                    requested_at,filled_at,entry_price_usd,voided_at) VALUES(?,?,'fixture','solana',?,?,'open',?,?,1,?)""",
                 (ident, book, mint, pool, at-1, at, voided))


def _mark(conn, order_id, *, at=NOW-5, price=None, value=None, reason=None):
    conn.execute('INSERT INTO marks(order_id,at,price_usd,value_usd,reason) VALUES(?,?,?,?,?)',
                 (order_id, at, price, value, reason))


def _sources(conn):
    return dict(conn.execute("""SELECT s.source_key, q.priority FROM invest_queue_sources s
                                JOIN invest_queue q ON s.item_id=q.id"""))


def _thesis(conn, *, action='hold', at=NOW-30, seq=1, mint=MINT, claims=(), milestones=()):
    T.ensure_schema(conn)
    conn.execute('INSERT INTO invest_theses VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                 ('solana', mint, seq, at, ACTOR, 'unknown', 'investment', action, 'unknown', None,
                  'text outside queue', json.dumps({'claims': claims, 'milestones': milestones})))


def _config(path):
    return dict(actor=ACTOR, j7_db=str(path / 'j7.db'), ledger_db=str(path / 'ledger.db'),
                office_db=str(path / 'office.db'), quota_db=str(path / 'quota.db'),
                omo_pipeline_db=str(path / 'journal.db'), cluster_watch_db=str(path / 'cluster.db'),
                invest_global_guard_file=str(path / 'global.json'),
                invest_admission_file=str(path / 'admission.json'), clock_file=str(path / 'clock.json'),
                account_alias='codex-main', account_max_age_s=600, wakes_per_hour=6)


def _guard(cfg, state='ready', reason=None, at=NOW):
    with open(cfg['invest_global_guard_file'], 'w') as fh:
        json.dump(dict(state=state, reason=reason, at=at), fh)


def _quota(conn, usage=1, observed=NOW):
    quota_measurement.ensure_schema(conn)
    quota_measurement.record_account_snapshot(
        conn, snapshot_id=f'quota-{observed}', account_alias='codex-main', provider='codex', observed_at=observed,
        raw={'rateLimits': {'primary': {'usedPercent': usage, 'resetsAt': observed + 3600},
                            'secondary': {'usedPercent': 1, 'resetsAt': observed + 3600}}})


def test_ingest_runs_while_seat_parked(databases, tmp_path, monkeypatch):
    journal, sources = databases
    cfg = _config(tmp_path)
    _guard(cfg, 'paused', 'pressure', NOW-10_800)
    with closing(sqlite3.connect(cfg['office_db'])) as office:
        office.execute('CREATE TABLE desk_paper_requests (request_id TEXT)')
    _order(sources['ledger'])
    _signal(sources['j7'], at=NOW-9000)
    monkeypatch.setattr(I.common, 'clock_now', lambda path, host_now: host_now-2)

    result = I.tick(cfg, host_now=NOW)

    assert result['state'] == 'paused'
    assert json.loads((tmp_path / 'admission.json').read_text()) == result
    assert _sources(journal) == {'j7:sell-1': 1}
    assert Q.cursor(journal, 'j7') == 1
    assert journal.execute("SELECT at FROM invest_cursors WHERE source='j7'").fetchone()[0] == NOW-2
    assert result['at'] == NOW


def test_enqueue_and_cursor_are_atomic(databases, monkeypatch):
    journal, sources = databases
    _order(sources['ledger'])
    _signal(sources['j7'])
    advance = Q.advance_cursor

    def fail(conn, source, value, **kwargs):
        if source == 'j7':
            raise RuntimeError('checkpoint fault')
        return advance(conn, source, value, **kwargs)

    monkeypatch.setattr(Q, 'advance_cursor', fail)
    with pytest.raises(RuntimeError, match='checkpoint fault'):
        I.ingest(journal, sources, NOW)
    assert journal.execute('SELECT source_ref FROM invest_trader_observations').fetchall() == []
    assert Q.cursor(journal, 'j7') == 0
    assert not journal.execute("SELECT 1 FROM sqlite_master WHERE name='invest_queue_sources'").fetchone() or not _sources(journal)

    monkeypatch.setattr(Q, 'advance_cursor', advance)
    assert I.ingest(journal, sources, NOW+1) == 1
    assert I.ingest(journal, sources, NOW+2) == 0
    assert journal.execute('SELECT source_ref FROM invest_trader_observations').fetchall() == [('sell-1',)]


def test_trader_sell_queues_p1_investigation_not_an_exit(databases):
    journal, sources = databases
    _thesis(journal)
    _signal(sources['j7'])
    _signal(sources['j7'], 'unlisted', trader='wrong')
    _signal(sources['j7'], 'held-not-thesis', mint=OTHER_MINT)
    _signal(sources['j7'], 'thesis-2', side='thesis', mint=OTHER_MINT)
    _signal(sources['j7'], 'regular-buy', side='buy')

    assert I.ingest(journal, sources, NOW) == 3
    assert Q.cursor(journal, 'j7') == 5
    assert journal.execute("SELECT kind,priority,tier FROM invest_queue WHERE mint=?", (MINT,)).fetchone() == (
        'trader_sell', 1, 'targeted_investigation')
    refs = json.loads(journal.execute("SELECT refs FROM invest_queue WHERE mint=?", (MINT,)).fetchone()[0])
    assert {r['signal_id'] for r in refs} == {'sell-1', 'regular-buy'}
    assert _sources(journal)['j7:thesis-2'] == 3
    assert 'raw text' not in str(refs)
    assert sources['ledger'].execute('SELECT count(*) FROM request_outcomes').fetchone()[0] == 0


@pytest.mark.parametrize(('usd','listed','urgent'), [(199,True,False), (200,True,True), (200,False,False),
                                                   (None,True,False), ('invalid',True,False)])
def test_urgent_buy_requires_the_listed_trader_and_threshold(databases, usd, listed, urgent):
    journal, sources = databases
    _signal(sources['j7'], 'threshold', side='buy', trader='listed' if listed else 'unlisted', usd=usd)
    I.ingest(journal, sources, NOW)
    assert bool(Q.claimable(journal, now=NOW, urgent=True)) is urgent
    if listed:
        assert _sources(journal)['j7:threshold'] == (1 if urgent else 3)
    else:
        assert 'j7:threshold' not in _sources(journal)


def test_urgent_buys_merge_in_one_queue_item_and_hourly_admission_still_caps(databases, tmp_path):
    journal, sources = databases
    _signal(sources['j7'], 'small', side='buy', usd=249)
    I.ingest(journal, dict(sources, invest_urgent_buy_usd=250), NOW)
    assert not Q.claimable(journal, now=NOW, urgent=True)
    _signal(sources['j7'], 'equal', side='buy', usd=250)
    _signal(sources['j7'], 'large', side='buy', usd=350)
    I.ingest(journal, dict(sources, invest_urgent_buy_usd=250), NOW)
    I.ingest(journal, dict(sources, invest_urgent_buy_usd=250), NOW)
    [item] = Q.select_candidates(journal, now=NOW, urgent=True, limit=10)
    assert journal.execute('SELECT count(DISTINCT item_id),count(*) FROM invest_queue_sources').fetchone() == (1,3)
    assert item['priority'] == 1
    cfg = _config(tmp_path)
    _guard(cfg)
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as quota:
        _quota(quota)
        for number in range(6):
            quota.execute('INSERT INTO quota_wakes VALUES(?,?,?,?,?,?,?,?,?)',
                          (f'w{number}', ACTOR, 'codex-main', 'session', None, NOW-number, 1, 'known', '{}'))
        assert I.admission(cfg, quota, None, NOW)['reason'] == 'invest_hourly_cap'


def test_uncapped_investor_ignores_hourly_cap_but_keeps_provider_stop(tmp_path):
    cfg = dict(_config(tmp_path), uncapped=True)
    _guard(cfg)
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as quota:
        _quota(quota)
        for number in range(50):
            quota.execute('INSERT INTO quota_wakes VALUES(?,?,?,?,?,?,?,?,?)',
                          (f'w{number}', ACTOR, 'codex-main', 'session', None, NOW-number, 1, 'known', '{}'))
        assert I.admission(cfg, quota, None, NOW) == {'state': 'ready', 'reason': None, 'at': NOW}
        quota_measurement.record_account_snapshot(
            quota, snapshot_id='quota-stop', account_alias='codex-main', provider='codex', observed_at=NOW+1,
            raw={'ordinaryUsageAllowed': False})
        assert I.admission(cfg, quota, None, NOW+1)['reason'] == 'usage_exhausted'


def test_add_backfill_keeps_old_large_buys_routine(databases):
    journal, sources = databases
    _signal(sources['j7'], 'old-buy', side='buy', trader='incoming', usd=500, at=NOW-1800)
    I.ingest(journal, sources, NOW-600)
    _trader_action(journal, 'add', at=NOW-30)
    I.ingest(journal, sources, NOW)
    assert _sources(journal)['j7:old-buy'] == 3


@pytest.mark.parametrize(('age', 'expected'), [(1800,1), (1800.1,3), (-1,3), (None,3)])
def test_urgent_buy_uses_original_trade_time_and_j7_receive_time(databases, age, expected):
    journal, sources = databases
    _signal(sources['j7'], 'timed', side='buy', usd=1000)
    trade = None if age is None else NOW-30-age
    sources['j7'].execute("UPDATE j7_signals SET trade_at=?, j7_at=? WHERE signal_id='timed'", (trade,NOW-31))
    I.ingest(journal, sources, NOW)
    assert _sources(journal)['j7:timed'] == expected


def test_trader_add_backfills_skipped_j7_signals_with_live_rules(databases):
    journal, sources = databases
    _thesis(journal, mint=OTHER_MINT, at=NOW-3600)
    j7db = sources['j7']
    _signal(j7db, 'buy', side='buy', trader='incoming', at=NOW-21600-5)
    _signal(j7db, 'thesis', side='thesis', trader='incoming', at=NOW-360)
    _signal(j7db, 'known-sell', trader='incoming', mint=OTHER_MINT)
    _signal(j7db, 'unknown-sell', trader='incoming')
    _signal(j7db, 'too-old', side='buy', trader='incoming', at=NOW-21600-6)
    _signal(j7db, 'wrong-trader', side='buy', trader='unrelated')
    _signal(j7db, 'wrong-scope', side='buy', trader='incoming', mint='invalid')
    assert I.ingest(journal, sources, NOW-1) == 0
    assert Q.cursor(journal, 'j7') == 7
    added = _trader_action(journal, 'add')

    # The recorded add anchors the window even when the service is late.
    assert I.ingest(journal, sources, NOW+600) == 3
    assert _sources(journal) == {'j7:buy': 3, 'j7:thesis': 3, 'j7:known-sell': 1}
    assert journal.execute('SELECT kind,tier FROM invest_queue WHERE mint=?', (OTHER_MINT,)).fetchone() == (
        'trader_sell', 'targeted_investigation')
    assert Q.cursor(journal, 'j7_trader_adds') == added
    assert Q.cursor(journal, 'j7') == 7


def test_trader_backfill_respects_the_configured_window_in_tick(databases, tmp_path, monkeypatch):
    journal, sources = databases
    j7db = sources['j7']
    _signal(j7db, 'inside', side='buy', trader='incoming', at=NOW-65)
    _signal(j7db, 'outside', side='buy', trader='incoming', at=NOW-66)
    assert I.ingest(journal, sources, NOW-1) == 0
    _trader_action(journal, 'add')

    cfg = dict(_config(tmp_path), invest_backfill_s=60)
    monkeypatch.setattr(I.common, 'clock_now', lambda path, host_now: host_now)
    I.tick(cfg, host_now=NOW)
    assert _sources(journal) == {'j7:inside': 3}


def test_tick_applies_configured_urgent_buy_usd(databases, tmp_path, monkeypatch):
    journal, sources = databases
    _signal(sources['j7'], 'lower', side='buy', usd=200)
    _signal(sources['j7'], 'configured', side='buy', usd=300, mint=OTHER_MINT)
    monkeypatch.setattr(I.common, 'clock_now', lambda path, host_now: host_now)
    I.tick(dict(_config(tmp_path), invest_urgent_buy_usd=300), host_now=NOW)
    assert _sources(journal) == {'j7:lower': 3, 'j7:configured': 1}


def test_trader_backfill_and_live_signal_share_one_queue_source(databases, monkeypatch):
    journal, sources = databases
    _trader_action(journal, 'add')
    _signal(sources['j7'], 'overlap', side='buy', trader='incoming')
    enqueue = Q.enqueue
    attempts = []

    def record_attempt(conn, **kwargs):
        attempts.append(kwargs['source_key'])
        return enqueue(conn, **kwargs)

    monkeypatch.setattr(Q, 'enqueue', record_attempt)

    assert I.ingest(journal, sources, NOW) == 1
    assert I.ingest(journal, sources, NOW+1) == 0
    assert attempts == ['j7:overlap', 'j7:overlap']
    assert _sources(journal) == {'j7:overlap': 3}
    assert journal.execute('SELECT version FROM invest_queue').fetchall() == [(1,)]
    assert journal.execute('SELECT source_ref FROM invest_trader_observations').fetchall() == [('overlap',)]


def test_trader_backfill_caps_newest_eligible_signals_once_per_add(databases):
    journal, sources = databases
    j7db = sources['j7']
    for i in range(23):
        _signal(j7db, f'buy-{i}', side='buy', trader='incoming', at=NOW-200+i)
    _signal(j7db, 'unknown-sell', trader='incoming')
    assert I.ingest(journal, sources, NOW-1) == 0
    _trader_action(journal, 'add')

    assert I.ingest(journal, sources, NOW) == 20
    assert _sources(journal) == {f'j7:buy-{i}': 3 for i in range(3, 23)}
    assert I.ingest(journal, sources, NOW+1) == 0
    assert len(_sources(journal)) == 20


def test_trader_drop_does_not_backfill_and_readd_reuses_dedupe(databases):
    journal, sources = databases
    j7db = sources['j7']
    _signal(j7db, 'first', side='thesis', trader='incoming')
    assert I.ingest(journal, sources, NOW-1) == 0
    _trader_action(journal, 'add')
    assert I.ingest(journal, sources, NOW) == 1
    dropped = _trader_action(journal, 'drop', NOW+10)
    _signal(j7db, 'second', side='buy', trader='incoming', at=NOW+3)
    assert I.ingest(journal, sources, NOW+10) == 0
    assert Q.cursor(journal, 'j7_trader_adds') == dropped
    assert _sources(journal) == {'j7:first': 3}

    _trader_action(journal, 'add', NOW+20)
    assert I.ingest(journal, sources, NOW+20) == 1
    assert _sources(journal) == {'j7:first': 3, 'j7:second': 3}
    assert journal.execute('SELECT version FROM invest_queue').fetchall() == [(2,)]


def test_trader_backfill_cursor_rolls_back_on_checkpoint_failure(databases, monkeypatch):
    journal, sources = databases
    _signal(sources['j7'], 'skipped', side='buy', trader='incoming')
    assert I.ingest(journal, sources, NOW-1) == 0
    before = Q.cursor(journal, 'j7_trader_adds')
    added = _trader_action(journal, 'add')
    advance = Q.advance_cursor

    def fail(conn, source, value, **kwargs):
        if source == 'j7_trader_adds':
            assert 'j7:skipped' in _sources(conn)
            raise sqlite3.OperationalError('checkpoint fault')
        return advance(conn, source, value, **kwargs)

    monkeypatch.setattr(Q, 'advance_cursor', fail)
    assert I.ingest(journal, sources, NOW) == 0
    assert _sources(journal) == {}
    assert Q.cursor(journal, 'j7_trader_adds') == before
    monkeypatch.setattr(Q, 'advance_cursor', advance)
    assert I.ingest(journal, sources, NOW+1) == 1
    assert Q.cursor(journal, 'j7_trader_adds') == added


def test_delayed_outcome_links_to_base_observation_after_checkpoint(databases):
    journal, sources = databases
    _signal(sources['j7'], 'later', side='buy', window=NOW+15)
    assert I.ingest(journal, sources, NOW) == 1
    base = journal.execute('SELECT id FROM invest_trader_observations WHERE source_ref=?', ('later',)).fetchone()[0]
    sources['j7'].execute('UPDATE j7_signals SET outcome_json=? WHERE signal_id=?',
                          (json.dumps({'n_ticks': 2, 'ret_pct': 6, 'description': 'arbitrary text'}), 'later'))
    assert I.ingest(journal, sources, NOW+16) == 0
    assert I.ingest(journal, sources, NOW+17) == 0
    rows = journal.execute('SELECT kind,outcome_of,at,evidence FROM invest_trader_observations ORDER BY at').fetchall()
    assert len(rows) == 2
    kind, outcome_of, at, evidence = rows[1]
    assert (kind, outcome_of, at) == ('outcome', base, NOW+15)
    assert json.loads(evidence) == {'watch_window': {'n_ticks': 2, 'ret_pct': 6}}


def test_new_j7_at_older_evidence_time_survives_restart(databases, tmp_path):
    journal, sources = databases
    _order(sources['ledger'])
    _signal(sources['j7'], 'first')
    assert I.ingest(journal, sources, NOW) == 1
    _signal(sources['j7'], 'backlog', at=NOW-7000)
    with closing(sqlite3.connect(tmp_path / 'journal.db', isolation_level=None)) as restarted:
        assert I.ingest(restarted, sources, NOW+1) == 1
        assert Q.cursor(restarted, 'j7') == 2
        assert Q.stats(restarted, NOW+1)['oldest_due_lag_s'] == 6996


def test_unreadable_j7_preserves_cursor_and_later_retry(databases, caplog):
    journal, sources = databases
    _order(sources['ledger'])
    _signal(sources['j7'], 'first')
    assert I.ingest(journal, sources, NOW) == 1
    _signal(sources['j7'], 'second')
    with closing(sqlite3.connect(':memory:')) as invalid:
        assert I.ingest(journal, dict(sources, j7=invalid), NOW+15) == 0
    assert Q.cursor(journal, 'j7') == 1
    assert 'invest_source_unknown' in caplog.text
    assert I.ingest(journal, sources, NOW+16) == 1


def test_fast_omo_sources_not_ingested(databases):
    journal, sources = databases
    journal.execute('CREATE TABLE omo_dossiers (mint TEXT)')
    journal.execute('INSERT INTO omo_dossiers VALUES(?)', (OTHER_MINT,))
    sources['j7'].execute("""INSERT INTO desk_tickets(ticket_id,network_id,mint,stage,verdict,reason,ts,inputs_json)
                             VALUES('retired','solana',?,'hard_filter','PASS','fixture','2026-01-01','{}')""", (OTHER_MINT,))
    assert I.ingest(journal, sources, NOW) == 0
    assert _sources(journal) == {}


def test_first_ingest_after_utc_midnight_reseeds_urgent_without_new_events(databases):
    journal, sources = databases
    shared = '0x' + 'ab' * 20
    other = '0x' + 'cd' * 20

    def exhaust(network, mint, base, *, priority, rounds):
        owner = f'{ACTOR}:1'
        scope = dict(network=network, mint=mint, tier='health_check')
        Q.enqueue(journal, source_key=f'initial:{network}:{mint}', kind='held_review',
                  priority=2, now=base, **scope)
        for seq in range(rounds):
            started = base + seq * 40
            for retry in range(3):
                [row] = Q.claim(journal, owner=owner, now=started + retry * 10., limit=1, lease_s=10.)
                assert (row['network'], row['mint'], row['attempts']) == (network, mint, retry)
            source = f'late:{network}:{mint}:{seq}'
            Q.enqueue(journal, source_key=source, kind='mark_move', priority=priority, now=started + 25.,
                      refs=[{'event_id': source}], **scope)
            assert Q.reap(journal, now=started + 30.) == 1
        return source

    bsc = exhaust('bsc', shared, NOW, priority=1, rounds=4)
    base = exhaust('base', shared, NOW + 200, priority=1, rounds=4)
    routine = exhaust('bsc', other, NOW + 400, priority=2, rounds=1)
    before = journal.execute('SELECT count(*) FROM invest_queue_sources').fetchone()
    midnight = (int(NOW // 86400) + 1) * 86400

    assert I.ingest(journal, sources, midnight - 1.) == 0
    assert Q.stats(journal, midnight - 1.)['pending'] == 0
    assert I.ingest(journal, sources, midnight) == 2
    assert I.ingest(journal, sources, midnight + 1.) == 0
    active = journal.execute("SELECT network,mint,priority,refs,attempts FROM invest_queue WHERE state='pending' "
                             "ORDER BY network").fetchall()
    assert [(network, mint, priority, json.loads(refs), attempts) for network, mint, priority, refs, attempts in active] == [
        ('base', shared, 1, [{'event_id': base}], 0), ('bsc', shared, 1, [{'event_id': bsc}], 0),
    ]
    assert Q.deferred_urgent(journal) == 0 and Q.stats(journal, midnight + 1.)['deferred_routine'] == 1
    assert journal.execute('SELECT network,mint,count FROM invest_queue_daily_rollovers WHERE day=? ORDER BY network',
                           (int(midnight // 86400),)).fetchall() == [('base', shared, 1), ('bsc', shared, 1)]
    assert journal.execute('SELECT count(*) FROM invest_queue_deferred_links WHERE bucket=1').fetchone() == (2,)
    assert journal.execute('SELECT count(*) FROM invest_queue_sources').fetchone() == before
    assert all(Q.enqueue(journal, source_key=key, kind='mark_move', priority=1, tier='health_check',
                         network=network, mint=mint, now=midnight + 1.) is None
               for key, network, mint in ((base, 'base', shared), (bsc, 'bsc', shared), (routine, 'bsc', other)))


def test_move_wake_ignores_stale_marks_and_fires_once_per_bucket(databases):
    journal, sources = databases
    ledger = sources['ledger']
    _order(ledger, at=NOW-500)
    _order(ledger, ident='other-venue', book='omo-1', pool=OTHER_POOL, at=NOW-100)
    _mark(ledger, 'other-venue', price=5, value=5)
    _mark(ledger, 'held', at=NOW-121, price=3, value=3)
    assert I.ingest(journal, sources, NOW) == 0
    _mark(ledger, 'held', at=NOW+1, price=1.30, value=1.30)
    assert I.ingest(journal, sources, NOW) == 0
    assert I.ingest(journal, sources, NOW+1) == 1
    _mark(ledger, 'held', at=NOW+3, price=1.55, value=1.55)
    assert I.ingest(journal, sources, NOW+3) == 0
    _mark(ledger, 'held', at=NOW+4, price=.70, value=.70)
    assert I.ingest(journal, sources, NOW+4) == 1
    assert _sources(journal) == {'mark:held:+1': 1, 'mark:held:-1': 1}


def test_two_fresh_mark_buckets_persist_between_ingest_ticks(databases):
    journal, sources = databases
    ledger = sources['ledger']
    _order(ledger, at=NOW-500)
    _mark(ledger, 'held', at=NOW-10, price=1.32, value=1.32)
    _mark(ledger, 'held', at=NOW-5, price=1.61, value=1.61)
    _mark(ledger, 'held', at=NOW-3, price=1.00, value=1.00)
    assert I.ingest(journal, sources, NOW) == 2
    assert _sources(journal) == {'mark:held:+1': 1, 'mark:held:+2': 1}


def test_mark_gap_ignores_invalid_and_other_order_marks_and_rearms(databases):
    journal, sources = databases
    ledger = sources['ledger']
    filled_at = NOW-3600
    _order(ledger, at=filled_at)
    _order(ledger, ident='other-pool', at=filled_at, book='other', pool=OTHER_POOL)
    order = dict(order_id='held', pool=POOL, filled_at=filled_at, state='open')
    _mark(ledger, 'other-pool', price=1, value=1)
    _mark(ledger, 'held', at=NOW-10, price=0, value=1)
    _mark(ledger, 'held', at=NOW-10, price=1, value=float('inf'))
    _mark(ledger, 'held', at=NOW-5, reason='provider_unknown')
    _mark(ledger, 'held', at=NOW-4000, price=1, value=1)

    assert I.own_pool_mark_gap(ledger, order, NOW) is None
    assert I.own_pool_mark_gap(ledger, order, NOW+1) == dict(order_id='held', last_valid_mark_at=None, gap_s=3601)
    assert I.ingest(journal, sources, NOW+1) == 1
    assert I.ingest(journal, sources, NOW+20) == 0
    _mark(ledger, 'held', at=NOW+25, price=1, value=1)
    assert I.own_pool_mark_gap(ledger, order, NOW+25) is None
    assert I.own_pool_mark_gap(ledger, order, NOW+3626)['last_valid_mark_at'] == NOW+25
    assert I.ingest(journal, sources, NOW+3626) == 1


def test_review_watch_deadlines_and_critical_contradiction(databases):
    journal, sources = databases
    _order(sources['ledger'], at=NOW-14410)
    _mark(sources['ledger'], 'held', price=1, value=1)
    _thesis(journal, at=NOW-86410, action='watch', mint=OTHER_MINT)
    proof = R.record(journal, actor_id=ACTOR, kind='chain', source_url=None, text='', now=NOW-30, query={},
                     scope=dict(network='solana', mint=MINT), observed_at=NOW-40, observed_basis='measured')
    _thesis(journal, claims=[
        dict(id='C1', scope='subject', importance='critical', label='contradicted', status='invalidated', review_by=NOW-10,
             citations=[dict(receipt=proof, about='coin', stance='contradicts')]),
        dict(id='C2', scope='subject', importance='critical', label='verified_fact', status='intact', review_by=NOW-10),
        dict(id='C3', scope='comparative', importance='critical', label='contradicted', status='invalidated', review_by=NOW-10),
    ], milestones=[dict(id='M1', status='pending', deadline=NOW-5)])

    assert I.ingest(journal, sources, NOW) == 5
    keys = _sources(journal)
    assert any(k.startswith(f'claim_contradicted:solana:{MINT}:C1:') and v == 0 for k, v in keys.items())
    refs = json.loads(journal.execute('SELECT refs FROM invest_queue WHERE mint=?', (MINT,)).fetchone()[0])
    assert dict(thesis_seq=1, claim_id='C1', order_id='held', pool=POOL, receipt_id=proof) in refs
    assert any(k.startswith(f'claim:solana:{MINT}:C2:') for k in keys)
    assert not any(':C3:' in k for k in keys)
    assert any(k.startswith(f'milestone:solana:{MINT}:M1:') for k in keys)
    assert any(k.startswith(f'review:solana:{MINT}:') for k in keys)
    assert any(k.startswith(f'watch:solana:{OTHER_MINT}:') and v == 4 for k, v in keys.items())
    assert I.ingest(journal, sources, NOW+2) == 0


def test_critical_claim_cannot_queue_p0_without_exact_pool_and_persisted_proof(databases):
    journal, sources = databases
    _order(sources['ledger'])
    search = R.record(journal, actor_id=ACTOR, kind='search', source_url=None, text='', now=NOW-40, query={},
                      scope=dict(network='solana', mint=MINT))
    proof = R.record(journal, actor_id=ACTOR, kind='chain', source_url=None, text='', now=NOW-40, query={},
                     scope=dict(network='solana', mint=OTHER_MINT), observed_at=NOW-41, observed_basis='measured')
    for mint, receipt, claim_id in ((MINT, search, 'C1'), (OTHER_MINT, proof, 'C2')):
        _thesis(journal, mint=mint, claims=[dict(id=claim_id, scope='subject', importance='critical',
            label='contradicted', status='invalidated', review_by=NOW-10,
            citations=[dict(receipt=receipt, about='coin', stance='contradicts')])])
    assert I.ingest(journal, sources, NOW) == 2
    assert journal.execute('SELECT DISTINCT priority FROM invest_queue').fetchall() == [(2,)]


def test_reconcile_mismatch_is_deduped_and_bound_to_persisted_scope(databases):
    journal, sources = databases
    scope = dict(decision_id='decision-1', network='solana', mint=MINT, pool=POOL, order_id=None,
                 request_id=None, source='office', reason='reconcile_mismatch')
    report = dict(state='known', mismatches=[dict(scope, found_mint=OTHER_MINT, found_pool=OTHER_POOL)])
    assert I.ingest(journal, dict(sources, reconcile=report), NOW) == 1
    assert I.ingest(journal, dict(sources, reconcile=report), NOW+15) == 0
    row = journal.execute('SELECT network,mint,priority,refs FROM invest_queue').fetchone()
    assert row[:3] == ('solana', MINT, 0)
    assert json.loads(row[3]) == [scope]


def test_cluster_danger_requires_exact_held_pool_and_dated_evidence(databases):
    journal, sources = databases
    creator = 'E' * 32
    _order(sources['ledger'])
    cluster = sources['cluster']
    cluster.execute('INSERT INTO blacklist VALUES(?,?,?,?)', ('creator', creator, 'fixture', NOW-10))
    # A linked creator and drain from another pool must never affect the held pool.
    cluster.execute("""INSERT INTO observations(mint,pool,creator,at,first_at,doc,drained_at,peak)
                       VALUES(?,?,?,?,?,?,?,100)""",
                    (MINT, OTHER_POOL, creator, NOW-5, NOW-100, json.dumps({'creator': creator}), NOW-5))
    assert I.ingest(journal, sources, NOW) == 0
    cluster.execute("""INSERT INTO observations(mint,pool,creator,at,first_at,doc,drained_at,peak)
                       VALUES(?,?,?,?,?,?,?,100)""",
                    (MINT, POOL, creator, NOW+5, NOW-100, json.dumps({'creator': creator}), NOW+5))
    assert I.ingest(journal, sources, NOW) == 0
    assert I.ingest(journal, sources, NOW+5) == 2
    row = journal.execute('SELECT priority,refs FROM invest_queue').fetchone()
    assert row[0] == 0
    assert {r['pool'] for r in json.loads(row[1])} == {POOL}
    cluster.execute('UPDATE observations SET at=? WHERE pool=?', (NOW+15, POOL))
    assert I.ingest(journal, sources, NOW+15) == 0


def test_ingest_skips_malformed_cluster_payload_without_stalling_other_rows_or_sources(databases):
    journal, sources = databases
    _order(sources['ledger'])
    _order(sources['ledger'], ident='second', mint=OTHER_MINT)
    cluster = sources['cluster']
    rows = [(MINT, POOL, None, NOW-4, NOW-100, '[]', None, 100),
            (OTHER_MINT, POOL, None, NOW-3, NOW-100, '{}', NOW-3, 100)]
    cluster.executemany('''INSERT INTO observations(mint,pool,creator,at,first_at,doc,drained_at,peak)
                           VALUES(?,?,?,?,?,?,?,?)''', rows)
    _signal(sources['j7'])
    assert I.ingest(journal, sources, NOW) == 2
    work = journal.execute('SELECT mint,priority FROM invest_queue ORDER BY priority').fetchall()
    assert work == [(OTHER_MINT, 0), (MINT, 1)]


def test_ledger_danger_requires_own_pool_proof_and_frozen_liquidity_rail(databases):
    journal, sources = databases
    ledger = sources['ledger']
    _order(ledger)
    _order(ledger, ident='foreign', mint=OTHER_MINT)
    _order(ledger, ident='price-alone', mint=OTHER_MINT)
    for order_id, pair, liquidity in [('held', POOL, 900), ('foreign', OTHER_POOL, 900), ('price-alone', POOL, 5000)]:
        ledger.execute("""UPDATE orders SET state='closed',closed_at=?,exit_reason='liquidity_pull',
                          exit_fill_kind='priced_at_trigger_fetch',fill_proof=?,policy_json=?,exit_proof=?
                          WHERE order_id=?""",
                       (NOW-2, json.dumps({'pair': POOL, 'liquidity_usd': 10_000}),
                        json.dumps({'liq_pull_pct': 80}),
                        json.dumps({'pair': pair, 'liquidity_usd': liquidity, 'rail': 'liquidity_pull',
                                    'state': 'known', 'exit_at': NOW-2}), order_id))
    assert I.ingest(journal, sources, NOW) == 1
    assert _sources(journal) == {f'ledger_danger:held:{NOW-2}': 0}
    assert I.ingest(journal, sources, NOW+20) == 0


def test_identified_mismatch_does_not_block_admission(databases, tmp_path, monkeypatch):
    journal, sources = databases
    cfg = _config(tmp_path)
    _guard(cfg)
    with closing(sqlite3.connect(cfg['office_db'])) as office:
        office.execute('CREATE TABLE desk_paper_requests (request_id TEXT)')
    with closing(sqlite3.connect(cfg['quota_db'], isolation_level=None)) as quota:
        _quota(quota)
    monkeypatch.setattr(I.common, 'clock_now', lambda path, host_now: host_now)
    mismatch = dict(decision_id='decision-1', network='solana', mint=MINT, pool=POOL,
                    order_id='held', request_id='known-request', source='ledger', reason='reconcile_mismatch')
    monkeypatch.setattr(I.invest_auth, 'reconcile', lambda *args, **kw: dict(state='known', mismatches=[mismatch]))
    assert I.tick(cfg, host_now=NOW) == {'state': 'ready', 'reason': None, 'at': NOW}
    assert _sources(journal) == {'reconcile:decision-1:ledger': 0}


def test_broken_reconcile_input_still_ingests_and_pauses(databases, tmp_path, monkeypatch):
    journal, sources = databases
    cfg = _config(tmp_path)
    _guard(cfg)
    with closing(sqlite3.connect(cfg['quota_db'], isolation_level=None)) as quota:
        _quota(quota)
    _order(sources['ledger'])
    _signal(sources['j7'])
    monkeypatch.setattr(I.common, 'clock_now', lambda path, host_now: host_now)
    assert I.tick(cfg, host_now=NOW) == {'state': 'paused', 'reason': 'reconcile_unavailable', 'at': NOW}
    assert _sources(journal) == {'j7:sell-1': 1}


def test_admission_pauses_on_cap_guard_and_global_guard(tmp_path):
    cfg = _config(tmp_path)
    _guard(cfg)
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as quota:
        _quota(quota)
        assert I.admission(cfg, quota, None, NOW) == {'state': 'ready', 'reason': None, 'at': NOW}
        for number in range(6):
            quota.execute('INSERT INTO quota_wakes VALUES(?,?,?,?,?,?,?,?,?)',
                          (f'w{number}', ACTOR, 'codex-main', 'session', None, NOW-number, 1, 'known', '{}'))
        assert I.admission(cfg, quota, None, NOW) == {
            'state': 'paused', 'reason': 'invest_hourly_cap', 'at': NOW, 'operator_mail_only': True}
        _quota(quota, usage=99, observed=NOW+1)
        assert I.admission(cfg, quota, None, NOW+1) == {
            'state': 'paused', 'reason': 'invest_hourly_cap', 'at': NOW+1, 'operator_mail_only': True}
        _guard(cfg, 'paused', 'pressure')
        assert I.admission(cfg, quota, None, NOW+1) == {'state': 'paused', 'reason': 'pressure', 'at': NOW+1}


@pytest.mark.parametrize(('raw', 'error', 'alias', 'expected'), [
    ({'rateLimits': {'primary': {'usedPercent': 64, 'resetsAt': NOW + 60}}}, None, 'codex-main', None),
    ({}, None, 'codex-main', None),
    ({'ordinaryUsageAllowed': False}, None, 'codex-main', 'usage_exhausted'),
    ({'reason': 'usage_exhausted'}, None, 'codex-main', 'usage_exhausted'),
    ({}, 'usage_exhausted', 'codex-main', 'usage_exhausted'),
    (None, 'transport', 'codex-main', 'account_identity_unknown'),
    ({}, None, 'different-account', 'account_snapshot_stale_or_absent'),
])
def test_investor_admits_unknown_windows_but_requires_account_identity(tmp_path, raw, error, alias, expected):
    cfg = _config(tmp_path)
    _guard(cfg)
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as quota:
        quota_measurement.ensure_schema(quota)
        quota_measurement.record_account_snapshot(quota, snapshot_id='observed', provider='codex',
                                                  account_alias=alias, observed_at=NOW, raw=raw, error=error)
        assert I.admission(cfg, quota, None, NOW)['reason'] == expected
        assert quota_measurement.codex_account_guard(quota, account_alias='codex-main', now=NOW,
                                                    max_age_s=900)['allowed'] is False


def test_investor_provider_pause_expires_after_exactly_one_hour(tmp_path):
    cfg = _config(tmp_path)
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as quota:
        _quota(quota)
        quota_measurement.record_provider_limit(quota, actor_id=ACTOR, account_alias='codex-main', at=NOW)
        for offset, expected in [(1, 'provider_usage_limit'), (3599, 'provider_usage_limit'), (3600, None)]:
            _guard(cfg, at=NOW + offset)
            _quota(quota, observed=NOW + offset)
            assert I.admission(cfg, quota, None, NOW + offset)['reason'] == expected


def test_investor_refuses_missing_stale_or_mismatched_snapshot(tmp_path):
    cfg = _config(tmp_path)
    _guard(cfg)
    with closing(sqlite3.connect(':memory:', isolation_level=None)) as quota:
        quota_measurement.ensure_schema(quota)
        check = lambda: I.admission(cfg, quota, None, NOW)['reason']
        assert check() == 'account_snapshot_stale_or_absent'
        _quota(quota, observed=NOW - cfg['account_max_age_s'] - 1)
        assert check() == 'account_snapshot_stale_or_absent'
        sample = dict(snapshot_id='mismatched', account_alias='elsewhere', provider='codex', observed_at=NOW,
                      state='partial', ordinary_usage_allowed=True)
        quota.execute('INSERT INTO quota_account_snapshots VALUES(?,?,?,?)',
                      ('mismatched', 'codex-main', NOW, json.dumps(sample)))
        assert check() == 'account_identity_unknown'


def test_unknown_corrected_time_pauses_without_advancing_evidence(databases, tmp_path, monkeypatch):
    journal, sources = databases
    cfg = _config(tmp_path)
    _guard(cfg)
    _signal(sources['j7'], side='buy')
    monkeypatch.setattr(I.common, 'clock_now', lambda path, host_now: None)
    result = I.tick(cfg, host_now=NOW)
    assert result == {'state': 'paused', 'reason': 'clock_unavailable', 'at': NOW}
    assert Q.cursor(journal, 'j7') == 0
