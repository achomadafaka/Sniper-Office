import json
from contextlib import closing
import sqlite3

from sniper_office.desk import j7, paper as P
from sniper_office.services import invest_receipts as R
from test_desk_plugin import call
from test_investor_tools import MINT, NETWORK, connect, office


TRADER = 'fomo-stable-id'
SIGNAL = 'stored-tech-trade'


def j7_fixture(tmp_path, tools, now, *, identities, state='complete'):
    path = tmp_path / 'investor-j7.sqlite'
    tools.cfg['j7_db'] = str(path)
    with closing(j7.open_db(path)) as conn, conn:
        conn.execute('INSERT INTO j7_roster_snapshot VALUES(1,?,?,?,?,?,?)',
                     ('fomo', now, state, len(identities), len(identities), json.dumps(identities)))
        conn.execute('''INSERT INTO j7_signals(signal_id,kind,trader_id,handle,chain,token,side,trade_at,j7_at,recv_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?)''',
                     (SIGNAL, 'fomo', TRADER, 'Friendly name', NETWORK, MINT, 'buy', now - 12, now - 4, now))
    return path


def trader_receipt(tools, now):
    with connect(tools) as journal:
        return R.record(journal, actor_id=tools.actor, kind='trader_signal', source_url=None, text='', now=now,
                        query={}, scope=dict(network=NETWORK, mint=MINT),
                        structured=dict(trader_id=TRADER, signal_id=SIGNAL), observed_at=now - 12,
                        observed_basis='published')


def change(tools, trader_id=TRADER, *, action='add', receipts=None):
    return call(tools, 'invest_trader_set', trader_id=trader_id, action=action,
                reason='Review settled tech positions.', receipts=receipts or [])


def test_unknown_trader_is_a_request_not_a_list_entry(office, tmp_path, monkeypatch):
    rig, tools, _ = office
    j7_fixture(tmp_path, tools, rig.now, identities={'different-id': TRADER})
    recorded = []
    monkeypatch.setattr(tools, '_request', lambda **payload: recorded.append(payload) or P.out(dict(state='recorded')))
    error, receipt = change(tools)
    assert error and receipt['reason'] == 'trader_not_followed' and receipt['follow_request_recorded']
    assert [(row['kind'], json.loads(row['detail'])) for row in recorded] == [('j7_follow', {'trader_id': TRADER})]
    assert call(tools, 'invest_traders_read')[1]['traders'] == []


def test_unreadable_follow_coverage_is_unknown_and_does_not_request(office, tmp_path, monkeypatch):
    rig, tools, _ = office
    j7_fixture(tmp_path, tools, rig.now, identities={}, state='partial')
    monkeypatch.setattr(tools, '_request', lambda **payload: (_ for _ in ()).throw(AssertionError(payload)))
    error, reply = change(tools)
    assert error and reply['reason'] == 'j7_follow_unknown'


def test_trader_change_and_observation_use_exact_local_j7_id(office, tmp_path):
    rig, tools, _ = office
    j7_fixture(tmp_path, tools, rig.now, identities={TRADER: 'Friendly name'})
    receipt_id = trader_receipt(tools, rig.now)
    error, added = change(tools, receipts=[receipt_id])
    assert not error and added['state'] == 'recorded' and added['handle'] == 'Friendly name'
    error, observed = call(tools, 'invest_trader_observe', signal_id=SIGNAL)
    assert not error and observed['kind'] == 'buy' and observed['at'] == rig.now - 12
    assert call(tools, 'invest_trader_observe', signal_id=SIGNAL)[1]['id'] == observed['id']
    assert call(tools, 'invest_trader_observe', signal_id='unseen')[1]['reason'] == 'j7_signal_unavailable'
    assert change(tools, action='drop')[1]['state'] == 'recorded'
    listing = call(tools, 'invest_traders_read', trader_id=TRADER)[1]
    assert listing['traders'] == [] and [row['action'] for row in listing['history']] == ['add', 'drop']
    assert call(tools, 'invest_trader_observe', signal_id=SIGNAL)[1]['reason'] == 'trader_not_listed'
