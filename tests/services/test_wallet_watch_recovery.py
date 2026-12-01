import subprocess
import sys
import textwrap

from sniper_office.desk import j7
from sniper_office.services import wallet_watch as W


def test_kill_mid_ingest_then_recover_without_loss_or_dupes(tmp_path):
    jdb = str(tmp_path / 'j7.db')
    wdb = str(tmp_path / 'ww.db')
    j = j7.open_db(jdb)
    for i in range(50):
        j.execute('INSERT INTO j7_signals(signal_id,kind,trader_id,chain,token,side,usd,recv_at) VALUES(?,?,?,?,?,?,?,?)',
                  (f's{i:03d}', 'fomo', 't1', 'bsc', '0xt', 'buy', 100.0, 1000.0 + i))
    j.close()
    W.open_db(wdb).close()
    # child ingests, then dies hard before its transaction commits
    child = textwrap.dedent(f'''
        import os, sqlite3, sys
        sys.path.insert(0, {repr(str(tmp_path.parents[2]))})
        from sniper_office.services import wallet_watch as W
        ww = W.open_db({wdb!r}); j = sqlite3.connect({jdb!r})
        n = {{'c': 0}}
        def trace(sql):
            if sql.startswith('INSERT OR IGNORE INTO ww_events'):
                n['c'] += 1
                if n['c'] == 20:
                    os._exit(9)
        ww.set_trace_callback(trace)
        W.ingest(ww, j, now=2000.0)
    ''')
    r = subprocess.run([sys.executable, '-c', child], capture_output=True)
    assert r.returncode == 9
    ww = W.open_db(wdb)
    assert ww.execute('SELECT count(*) FROM ww_events').fetchone()[0] == 0  # rolled back, no partial state
    j = j7.open_db(jdb)
    assert W.ingest(ww, j, now=2001.0)['new'] == 50
    assert W.ingest(ww, j, now=2002.0)['new'] == 0
    assert ww.execute('SELECT count(*) FROM ww_events').fetchone()[0] == 50
    assert ww.execute('SELECT count(*) FROM ww_cursor').fetchone()[0] == 1


def test_profile_reports_concentration(tmp_path):
    j = j7.open_db(str(tmp_path / 'j.db'))
    for i, (side, chain, tok, usd) in enumerate([('buy', 'bsc', 'A', 100.), ('buy', 'bsc', 'A', 300.),
                                                 ('buy', 'sol', 'B', 200.), ('sell', 'bsc', 'A', 50.)]):
        j.execute('INSERT INTO j7_signals(signal_id,kind,trader_id,chain,token,side,usd,recv_at) VALUES(?,?,?,?,?,?,?,?)',
                  (f'p{i}', 'fomo', 'tp', chain, tok, side, usd, float(i)))
    p = W.profile(j, 'tp')
    assert p['buys'] == 3 and p['sells'] == 1 and p['top_chain'] == 'bsc'
    assert p['top_chain_share'] == 0.667 and p['top_token'] == 'A' and p['median_buy_usd'] == 200.0
