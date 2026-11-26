from contextlib import closing
import json
import sqlite3

from test_feed import MINT, NOW, POOL, addr, rig


def test_screen_candidate_runs_full_filter_and_preserves_exact_pool(rig, monkeypatch):
    from sniper_office.desk import candidate_tickets as T

    world, make, _, root = rig
    active = make()
    config = root / 'desk_feed.json'
    config.write_text(json.dumps(active.cfg))
    cfg = dict(desk_db=active.cfg['desk_db'], desk_feed_config=str(config))
    monkeypatch.setattr(T, 'Feed', lambda cfg, clock: active)

    original = active.net.get

    def get(url, body=None):
        if '/latest/dex/pairs/solana/' in url:
            assert url.endswith('/' + POOL)
            return {'pairs': [dict(world.pair(), pairAddress=addr(2)), world.pair()]}, None
        return original(url, body)

    monkeypatch.setattr(active.net, 'get', get)
    writer = T.TicketWriter(cfg, clock=lambda: NOW)
    world.loss_back = 80_000_000
    ticket, verdict, reason = writer.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW)
    assert ticket and (verdict, reason) == ('SKIP', 'kill:sell_probe:round_trip_loss_pct')
    assert writer.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW) == (ticket, verdict, reason)
    world.loss_back = 99_000_000
    _, verdict, reason = writer.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW + 1)
    assert (verdict, reason) == ('PASS', 'pass')
    with closing(T.feed.open_db(cfg['desk_db'])) as db:
        rows = db.execute('SELECT pool,inputs_json FROM desk_tickets ORDER BY id').fetchall()
    assert len(rows) == 2 and all(pool == POOL for pool, _ in rows)
    assert all(json.loads(raw)['evidence']['discovery']['source'] == 'omo_screen' for _, raw in rows)


def test_j7_writer_requires_a_live_matching_roster_buy(rig, monkeypatch):
    from sniper_office.desk import candidate_tickets as T

    world, make, _, root = rig
    active = make()
    config = root / 'desk_feed.json'
    config.write_text(json.dumps(active.cfg))
    j7 = root / 'j7.db'
    signal = dict(signal_id='s', side='buy', usd=200)
    with closing(T.feed.open_db(j7)) as conn:
        conn.execute("""CREATE TABLE j7_signals(signal_id,token,chain,side,recv_at,watch_until,ticket_id)""")
        conn.execute('INSERT INTO j7_signals VALUES(?,?,?,?,?,?,?)', ('s', MINT, 'solana', 'buy', NOW - 10, NOW + 60, 'original'))
        T.feed.write_ticket(conn, dict(ticket_id='original', network_id='solana', mint=MINT, pool=None,
            verdict='PASS', reason='j7_signal', ts='now', inputs_json=json.dumps(
                dict(evidence=dict(signal=signal, trader=dict(tier='watch'))))))
    writer = T.TicketWriter(dict(desk_db=active.cfg['desk_db'], j7_db=str(j7), desk_feed_config=str(config)),
                            clock=lambda: NOW)
    assert writer.ticket_for_pair('solana', MINT, POOL, 'j7', NOW, signal_id='bad')[0] is None
    assert writer.ticket_for_pair('solana', addr(8), POOL, 'j7', NOW, signal_id='s')[0] is None
    assert writer.ticket_for_pair('solana', MINT, POOL, 'j7', NOW + 61, signal_id='s')[0] is None
    monkeypatch.setattr(T, 'Feed', lambda cfg, clock: active)
    original = active.net.get
    monkeypatch.setattr(active.net, 'get', lambda url, body=None:
                        ({'pairs': [world.pair()]}, None) if '/latest/dex/pairs/' in url else original(url, body))
    rid, verdict, _ = writer.ticket_for_pair('solana', MINT, POOL, 'j7', NOW, signal_id='s')
    assert verdict == 'PASS'
    with closing(sqlite3.connect(writer.desk)) as db:
        raw = db.execute('SELECT inputs_json FROM desk_tickets WHERE ticket_id=?', (rid,)).fetchone()[0]
    evidence = json.loads(raw)['evidence']
    assert evidence['discovery']['source'] == 'j7' and evidence['signal'] == signal
    assert evidence['checks']['sell_probe']['status'] == 'pass'


def test_evm_writer_runs_network_filter_before_recording_pass(tmp_path, monkeypatch):
    from sniper_office.desk import candidate_tickets as T

    mint, pool = '0x' + '1' * 40, '0x' + '2' * 40
    path = tmp_path / 'network_feed.json'
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps(dict(policy=dict(rug_rails={}))))
    path.write_text(json.dumps(dict(book_policy=str(policy), networks=[dict(id='base', gecko='base', chain_id=8453)])))
    snapshot = dict(pair=pool, liquidity_usd=100., price_usd=1., pair_created_at_ms=(NOW - 3600) * 1000)
    observed = []

    def read_pair(**kw):
        observed.append(kw)
        return snapshot, NOW, None

    scanner = T.network_feed.Scanner
    monkeypatch.setattr(T.network_feed, 'Scanner', lambda *a, **kw: scanner(*a, pair_reader=read_pair, **kw))
    writer = T.TicketWriter(dict(desk_db=str(tmp_path / 'desk.db'), network_feed_config=str(path)), clock=lambda: NOW)
    rid, verdict, reason = writer.ticket_for_pair('base', mint, pool, 'omo_screen', NOW)
    assert rid and (verdict, reason) == ('SKIP', 'rug_rail:liquidity_usd')
    assert observed == [dict(mint=mint, pool=pool, chain='base')]


def test_only_opted_in_omo_book_replaces_the_age_kill(rig, monkeypatch):
    from sniper_office.desk import candidate_tickets as T

    world, make, _, root = rig
    original = make()
    config = root / 'desk_feed.json'
    config.write_text(json.dumps(original.cfg))
    original.db.close()
    book = root / 'book_policy_omo.json'
    book.write_text(json.dumps(dict(policy=dict(omo_newborn_fade=True))))
    change = [-40]
    original_pair = world.pair
    monkeypatch.setattr(world, 'pair', lambda: dict(original_pair(), priceChange={'h1': change[0]}))

    def collector(cfg, clock):
        active = make(**cfg)
        get = active.net.get
        monkeypatch.setattr(active.net, 'get', lambda url, body=None:
                            ({'pairs': [world.pair()]}, None) if '/latest/dex/pairs/' in url else get(url, body))
        return active

    monkeypatch.setattr(T, 'Feed', collector)
    cfg = dict(desk_db=original.cfg['desk_db'], desk_feed_config=str(config), book_policy=str(book))
    omo = T.TicketWriter(dict(cfg, ledger_epoch='omo-1'), clock=lambda: NOW)
    other = T.TicketWriter(dict(cfg, ledger_epoch='default'), clock=lambda: NOW)
    world.created_ms = (NOW - 383 * 3600) * 1000
    assert omo.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW)[1:] == ('PASS', 'pass')
    assert other.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW + 1)[1:] == ('SKIP', 'kill:chart:pair_too_old')
    world.created_ms = (NOW - 2 * 3600) * 1000
    assert omo.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW + 2)[1:] == ('SKIP', 'kill:chart:not_newborn_fade')
    change[0] = -15
    assert omo.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW + 3)[1:] == ('PASS', 'pass')
    change[0] = -40
    world.created_ms = (NOW + 4 - 24 * 3600) * 1000
    assert omo.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW + 4)[1:] == ('PASS', 'pass')


def test_exact_evm_ticket_honors_omo_advisories_but_keeps_danger_rails(tmp_path, monkeypatch):
    from sniper_office.desk import candidate_tickets as T

    mint, pool = '0x' + '1' * 40, '0x' + '2' * 40
    config = tmp_path / 'network_feed.json'
    book = tmp_path / 'book_policy_omo.json'
    book.write_text(json.dumps(dict(policy=dict(
        rug_rails=dict(bundled_pct_max=30, round_trip_loss_pct_max=8, liquidity_usd_min=15000),
        rug_rails_advisory=['top10_pct_max', 'holders_min', 'bundled_pct_max', 'round_trip_loss_pct_max',
                            'liquidity_usd_min', 'blacklist']))))
    config.write_text(json.dumps(dict(book_policy=str(book), networks=[dict(id='elysium', gecko='elysium')])))
    snap = dict(pair=pool, price_usd=.01, liquidity_usd=30000, market_cap_usd=80000,
                volume_usd=dict(h24=60000), pair_created_at_ms=(NOW - 3600) * 1000)
    stored = dict(blacklist=dict(hits=[]), bundle=dict(bundled_pct=5))
    sale = dict(status='pass', round_trip_loss_pct=2)
    scanner = T.network_feed.Scanner
    monkeypatch.setattr(T.network_feed, 'Scanner', lambda *a, **kw: scanner(
        *a, pair_reader=lambda **args: (snap, NOW, None),
        holder_reader=lambda *args: dict(status='unknown'), **kw))
    monkeypatch.setattr(T.CW, 'entry_checks', lambda *args: stored)
    monkeypatch.setattr(T.network_feed.evm_sell, 'probe', lambda *args: sale)
    cfg = dict(desk_db=str(tmp_path / 'desk.db'), network_feed_config=str(config), book_policy=str(book))
    omo = T.TicketWriter(dict(cfg, ledger_epoch='omo-1'), clock=lambda: NOW)
    other = T.TicketWriter(dict(cfg, ledger_epoch='default'), clock=lambda: NOW)

    ticket, result, why = omo.ticket_for_pair('elysium', mint, pool, 'omo_screen', NOW)
    assert (result, why) == ('PASS', 'network_hard_filter_pass')
    with closing(sqlite3.connect(cfg['desk_db'])) as conn:
        raw, = conn.execute('SELECT inputs_json FROM desk_tickets WHERE ticket_id=?', (ticket,)).fetchone()
    assert {note['reason'] for note in json.loads(raw)['evidence']['would_block']} == {
        'would_block:rug_check_unknown:top10_pct', 'would_block:rug_check_unknown:holders',
    }
    assert other.ticket_for_pair('elysium', mint, pool, 'omo_screen', NOW + 1)[1:] == (
        'SKIP', 'rug_check_unknown:top10_pct')

    cases = [
        (stored['blacklist'], 'hits', [{'kind': 'creator'}], 'blacklisted:creator'),
        (stored['bundle'], 'bundled_pct', 50, 'rug_rail:bundled_pct'),
        (snap, 'liquidity_usd', 10000, 'rug_rail:liquidity_usd'),
        (sale, 'round_trip_loss_pct', 10, 'rug_rail:round_trip_loss_pct'),
    ]
    for i, (target, key, value, outcome) in enumerate(cases, 2):
        old = target[key]
        target[key] = value
        assert omo.ticket_for_pair('elysium', mint, pool, 'omo_screen', NOW + i)[1:] == ('SKIP', outcome)
        target[key] = old


def test_omo_exact_tickets_keep_the_old_top10_limit_and_no_funder_kill(rig, monkeypatch):
    from sniper_office.desk import candidate_tickets as T

    world, make, _, root = rig
    world.whale = 55   # over the scanner's 50 % top10 limit, under the old 60 %
    scanner = make()
    scanner.cycle()
    with closing(T.feed.open_db(scanner.cfg['desk_db'])) as db:
        assert db.execute('SELECT verdict,reason FROM desk_tickets').fetchone() == ('SKIP', 'kill:holders:top10_concentrated')
    config = root / 'desk_feed.json'
    config.write_text(json.dumps(scanner.cfg))
    seen = []

    def feed(cfg, clock):
        seen.append({k: cfg[k] for k in ('holders_top10_kill_pct', 'top_funder_kill_pct')})
        active = make(desk_db=str(root / 'omo.db'), **seen[-1])
        original = active.net.get
        monkeypatch.setattr(active.net, 'get', lambda url, body=None:
                            ({'pairs': [world.pair()]}, None) if '/latest/dex/pairs/' in url else original(url, body))
        return active

    monkeypatch.setattr(T, 'Feed', feed)
    writer = T.TicketWriter(dict(desk_db=str(root / 'omo.db'), desk_feed_config=str(config)), clock=lambda: NOW)
    _, verdict, reason = writer.ticket_for_pair('solana', MINT, POOL, 'omo_screen', NOW)
    assert (verdict, reason) == ('PASS', 'pass')
    assert seen == [dict(holders_top10_kill_pct=60., top_funder_kill_pct=None)]
