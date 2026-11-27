from datetime import datetime, timezone
import json

import pytest

from test_feed import MINT, NOW, POOL, addr, rig


def _prints(now, buyers=20, *, buy_usd=160):
    stamp = datetime.fromtimestamp(now - 2, timezone.utc).isoformat()
    return [dict(id=str(i), attributes=dict(block_timestamp=stamp, kind='buy' if i < buyers else 'sell',
                tx_from_address=addr(i + 25), from_token_address='quote' if i < buyers else MINT,
                to_token_address=MINT if i < buyers else 'quote', volume_in_usd=buy_usd if i < buyers else 20))
            for i in range(buyers + 8)]


def test_early_watch_promotes_after_two_cuts_and_preserves_original(rig, monkeypatch):
    world, make, t, _ = rig
    feed = make()
    world.mcap = 4900
    world.created_ms = (NOW - 360) * 1000
    original = feed.net.get
    original_fetch = feed.net.fetch

    def get(url, body=None):
        if '/latest/dex/pairs/solana/' in url:
            return {'pairs': [world.pair()]}, None
        return original(url, body)

    def fetch(url, body):
        if url.endswith('/trades'):
            return 200, {'data': _prints(t[0])}, None
        return original_fetch(url, body)

    monkeypatch.setattr(feed.net, 'get', get)
    monkeypatch.setattr(feed.net, 'fetch', fetch)
    feed.cycle()
    assert feed.db.execute('SELECT verdict FROM desk_tickets').fetchall() == [('WATCH',)]
    world.mcap = 11000
    world.liq_sol = 110  # $16,500. The Omo floor is $15,000.
    for advance in (30, 29):
        t[0] += advance
        feed.cycle()
        assert feed.db.execute('SELECT verdict FROM desk_tickets ORDER BY id').fetchall() == [('WATCH',)]
    t[0] += 1
    feed.cycle()
    rows = feed.db.execute('SELECT verdict,reason FROM desk_tickets ORDER BY id').fetchall()
    assert rows == [('WATCH', 'early_watch:mcap_below_5000'), ('PASS', 'early_watch_confirmed')]
    receipt = json.loads(feed.db.execute("SELECT inputs_json FROM desk_tickets WHERE verdict='PASS'").fetchone()[0])
    proof = receipt['evidence']['discovery']['early_watch']
    assert proof['second_cap_at'] - proof['first_cap_at'] >= 30
    assert proof['flow']['adjusted_buyers'] == 20
    assert feed.db.execute('SELECT count(*) FROM early_watch').fetchone()[0] == 0


@pytest.mark.parametrize('knob,value', [('whale', 51), ('loss_back', 80_000_000), ('liq_sol', 3)])
def test_other_hard_failures_never_enter_the_watch(rig, knob, value):
    world, make, _, _ = rig
    world.mcap = 4900
    setattr(world, knob, value)
    feed = make()
    feed.cycle()
    assert feed.db.execute('SELECT verdict FROM desk_tickets').fetchall() == [('SKIP',)]
    assert feed.db.execute('SELECT count(*) FROM early_watch').fetchone()[0] == 0


@pytest.mark.parametrize('blocker', ['expiry', 'bundle', 'blacklist'])
def test_established_watch_drops_at_expiry_or_on_a_rug_signal(rig, monkeypatch, blocker):
    from sniper_office.desk import early_watch as E

    world, make, t, _ = rig
    world.mcap = 4900
    feed = make()
    feed.cycle()
    assert feed.db.execute('SELECT count(*) FROM early_watch').fetchone()[0] == 1
    t[0] += 3600 if blocker == 'expiry' else 30
    if blocker != 'expiry':
        observation = {'bundled_pct': 25.01} if blocker == 'bundle' else {'blacklist_hits': [{'kind': 'wallet'}]}
        monkeypatch.setattr(E.CW, 'report', lambda *a, **k: observation)
    assert feed.early_watch.cycle() == 0
    assert feed.db.execute('SELECT count(*) FROM early_watch').fetchone()[0] == 0


def test_flow_collapses_known_shared_funders_and_rejects_capped_window():
    from sniper_office.desk import early_watch as E

    rows = _prints(NOW)
    assert E.flow(rows, MINT, NOW)['qualified']
    assert not E.flow(rows, MINT, NOW, shared={addr(25), addr(26)})['qualified']
    assert E.flow(rows * 11, MINT, NOW) is None
    assert not E.flow(_prints(NOW, buy_usd=149), MINT, NOW)['qualified']
