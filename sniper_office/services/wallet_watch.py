"""OMO's own wallet watch: discovery, evaluation, a monitoring list, and event routing over J7 signals.

Paper only. Nothing here copies trades, signs, moves funds or executes. A buy is a discovery signal,
a sell an investigation signal. Neither authorises a trade.

Every decision is one row in ww_journal: hash-chained, append-only, with a reason and evidence.
List state is replayed from the journal. Events are deduplicated by J7 signal_id and read through a
persistent cursor that is saved in the same transaction as the events it covers.
"""

import hashlib
import json
import math
import sqlite3

from ..store import canonical_json, write_transaction

ACTIONS = ('discover', 'evaluate', 'add', 'remove', 'categorize', 'arm', 'disarm', 'research')
CATEGORIES = ('research', 'notify')
VERDICTS = ('research', 'notify', 'reject')
ROUTES = {'buy': 'discovery', 'sell': 'investigation'}
# Any key that would name execution, signing or transfer is refused. The module has no such capability.
FORBIDDEN = frozenset(('copy', 'copy_trade', 'execute', 'execution', 'sign', 'signing', 'transfer', 'send',
                       'trade', 'order', 'private_key', 'seed', 'mnemonic', 'wallet_key'))
# ponytail: J7 can deliver a late row with an older recv_at; re-read this window each pass. Ceiling: a row
# committed more than LOOKBACK_S after its recv_at is missed. Raise it if J7 writers lag more than that.
LOOKBACK_S = 600.0
SCHEMA = '''
CREATE TABLE IF NOT EXISTS ww_journal(
    seq INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, wallet TEXT,
    payload_json TEXT NOT NULL, prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL UNIQUE);
CREATE INDEX IF NOT EXISTS ww_journal_wallet ON ww_journal(wallet, seq);
CREATE TRIGGER IF NOT EXISTS ww_journal_no_update BEFORE UPDATE ON ww_journal
    BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER IF NOT EXISTS ww_journal_no_delete BEFORE DELETE ON ww_journal
    BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TABLE IF NOT EXISTS ww_events(
    event_id TEXT PRIMARY KEY, recv_at REAL NOT NULL, wallet TEXT NOT NULL, side TEXT NOT NULL,
    route TEXT NOT NULL, token TEXT NOT NULL, chain TEXT NOT NULL, usd REAL, notify INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', resolved_seq INTEGER);
CREATE INDEX IF NOT EXISTS ww_events_pending ON ww_events(state, notify, recv_at);
CREATE TABLE IF NOT EXISTS ww_cursor(
    source TEXT PRIMARY KEY, recv_at REAL NOT NULL, event_id TEXT NOT NULL);
'''


def open_db(path):
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript(SCHEMA)
    return conn


def _text(value, size=128):
    return isinstance(value, str) and 0 < len(value.strip()) and len(value) <= size and value.isprintable()


def _refused(reason):
    return dict(state='refused', reason=reason)


def _append(conn, actor, action, wallet, at, payload):
    if action not in ACTIONS or not _text(actor, 64) or type(at) not in (int, float) or not math.isfinite(at):
        return _refused('invalid_action')
    if FORBIDDEN & payload.keys():
        return _refused('execution_capability_refused')
    if not _text(payload.get('reason'), 600):
        return _refused('reason_required')
    body = canonical_json(dict(payload, action=action, actor=actor, wallet=wallet, at=at))
    with write_transaction(conn):
        prior = conn.execute('SELECT row_hash FROM ww_journal ORDER BY seq DESC LIMIT 1').fetchone()
        prev = '' if prior is None else prior[0]
        digest = hashlib.sha256(body + prev.encode('ascii')).hexdigest()
        cur = conn.execute('INSERT INTO ww_journal(at,actor,action,wallet,payload_json,prev_hash,row_hash) '
                           'VALUES(?,?,?,?,?,?,?)',
                           (at, actor, action, wallet, body.decode('utf-8'), prev, digest))
        return dict(state='recorded', seq=cur.lastrowid, action=action, wallet=wallet, row_hash=digest)


def state(conn):
    """Replay the journal into the current list: wallet -> listed, category, armed."""
    out = {}
    for action, wallet, raw in conn.execute('SELECT action,wallet,payload_json FROM ww_journal ORDER BY seq'):
        if action not in ('add', 'remove', 'categorize', 'arm', 'disarm'):
            continue
        payload = json.loads(raw)
        cur = out.setdefault(wallet, dict(listed=False, category=None, armed=False))
        if action == 'add':
            cur.update(listed=True, category=payload['category'])
        elif action == 'remove':
            cur.update(listed=False, armed=False)
        elif action == 'categorize':
            cur['category'] = payload['category']
        else:
            cur['armed'] = action == 'arm'
    return out


def _current(conn, wallet):
    return state(conn).get(wallet, dict(listed=False, category=None, armed=False))


def discover(conn, *, actor, wallet, source, reason, evidence, at):
    return _append(conn, actor, 'discover', wallet, at, dict(source=source, reason=reason, evidence=evidence))


def evaluate(conn, *, actor, wallet, verdict, reason, evidence, at):
    if verdict not in VERDICTS:
        return _refused('verdict_invalid')
    return _append(conn, actor, 'evaluate', wallet, at, dict(verdict=verdict, reason=reason, evidence=evidence))


def add(conn, *, actor, wallet, category, reason, evidence, at):
    if category not in CATEGORIES or not evidence:
        return _refused('category_or_evidence_invalid')
    if _current(conn, wallet)['listed']:
        return _refused('already_listed')
    return _append(conn, actor, 'add', wallet, at, dict(category=category, reason=reason, evidence=evidence))


def categorize(conn, *, actor, wallet, category, reason, evidence, at):
    if category not in CATEGORIES or not _current(conn, wallet)['listed']:
        return _refused('not_listed_or_category_invalid')
    return _append(conn, actor, 'categorize', wallet, at, dict(category=category, reason=reason, evidence=evidence))


def arm(conn, *, actor, wallet, reason, at):
    if not _current(conn, wallet)['listed']:
        return _refused('not_listed')
    return _append(conn, actor, 'arm', wallet, at, dict(reason=reason))


def disarm(conn, *, actor, wallet, reason, at):
    if not _current(conn, wallet)['listed']:
        return _refused('not_listed')
    return _append(conn, actor, 'disarm', wallet, at, dict(reason=reason))


def remove(conn, *, actor, wallet, reason, at):
    if not _current(conn, wallet)['listed']:
        return _refused('not_listed')
    return _append(conn, actor, 'remove', wallet, at, dict(reason=reason))


def ingest(conn, j7_conn, *, now):
    """Pull new J7 signals into ww_events. Idempotent: replays inside the lookback are dropped by event_id."""
    row = conn.execute('SELECT recv_at,event_id FROM ww_cursor WHERE source=?', ('j7_signals',)).fetchone()
    since = (row[0] - LOOKBACK_S) if row else 0.0
    rows = j7_conn.execute('SELECT signal_id,trader_id,side,token,chain,usd,recv_at FROM j7_signals '
                           'WHERE recv_at>=? ORDER BY recv_at,signal_id', (since,)).fetchall()
    if not rows:
        return dict(state='idle', new=0, seen=0)
    lists = state(conn)
    new = 0
    with write_transaction(conn):
        for event_id, wallet, side, token, chain, usd, recv_at in rows:
            if side not in ROUTES:
                continue
            cur = lists.get(wallet, {})
            notify = int(bool(cur.get('listed') and cur.get('armed') and cur.get('category') == 'notify'))
            ins = conn.execute('INSERT OR IGNORE INTO ww_events(event_id,recv_at,wallet,side,route,token,chain,usd,notify) '
                               'VALUES(?,?,?,?,?,?,?,?,?)',
                               (event_id, recv_at, wallet, side, ROUTES[side], token, chain, usd, notify))
            new += ins.rowcount
        last = rows[-1]
        conn.execute('INSERT INTO ww_cursor(source,recv_at,event_id) VALUES(?,?,?) '
                     'ON CONFLICT(source) DO UPDATE SET recv_at=excluded.recv_at,event_id=excluded.event_id '
                     'WHERE excluded.recv_at>ww_cursor.recv_at OR (excluded.recv_at=ww_cursor.recv_at AND excluded.event_id>ww_cursor.event_id)',
                     ('j7_signals', last[6], last[0]))
    return dict(state='ingested', new=new, seen=len(rows))


def pending(conn, limit=50):
    """Events OMO has not resolved yet. Notify events first, then oldest first."""
    rows = conn.execute('SELECT event_id,recv_at,wallet,side,route,token,chain,usd,notify FROM ww_events '
                        'WHERE state=? ORDER BY notify DESC, recv_at, event_id LIMIT ?', ('pending', limit)).fetchall()
    cols = ('event_id', 'recv_at', 'wallet', 'side', 'route', 'token', 'chain', 'usd', 'notify')
    return [dict(zip(cols, r)) for r in rows]


def resolve(conn, *, actor, event_id, verdict, reason, evidence, at):
    """Record OMO's research of one event in the journal, then mark the event done."""
    if verdict not in VERDICTS:
        return _refused('verdict_invalid')
    ev = conn.execute('SELECT wallet,state FROM ww_events WHERE event_id=?', (event_id,)).fetchone()
    if ev is None or ev[1] != 'pending':
        return _refused('event_not_pending')
    with write_transaction(conn):
        rec = _append(conn, actor, 'research', ev[0], at, dict(event_id=event_id, verdict=verdict, reason=reason, evidence=evidence))
        if rec['state'] == 'recorded':
            conn.execute("UPDATE ww_events SET state='researched', resolved_seq=? WHERE event_id=?", (rec['seq'], event_id))
    return rec


def explain(conn, wallet):
    """Every journal row for one wallet, in order, with its reason and evidence."""
    rows = conn.execute('SELECT seq,at,actor,action,payload_json,row_hash FROM ww_journal WHERE wallet=? ORDER BY seq',
                        (wallet,)).fetchall()
    return [dict(json.loads(p), seq=s, row_hash=h) for s, p, h in ((r[0], r[4], r[5]) for r in rows)]


def verify(conn):
    """Re-derive the hash chain. Returns (ok, first_bad_seq)."""
    prev = ''
    for seq, payload, prev_hash, digest in conn.execute('SELECT seq,payload_json,prev_hash,row_hash FROM ww_journal ORDER BY seq'):
        if prev_hash != prev or hashlib.sha256(payload.encode('utf-8') + prev.encode('ascii')).hexdigest() != digest:
            return False, seq
        prev = digest
    return True, None


def profile(j7_conn, trader_id, *, limit=5000):
    """Read-only history for one trader from j7_signals: volume, chains, and how concentrated the trading is.
    Specialisation is the share of buys on the top chain and the top token. Counts only; no outcome is inferred."""
    rows = j7_conn.execute('SELECT side,chain,token,usd FROM j7_signals WHERE trader_id=? ORDER BY recv_at DESC LIMIT ?',
                           (trader_id, limit)).fetchall()
    buys = [r for r in rows if r[0] == 'buy']
    sells = len(rows) - len(buys)
    chains, tokens = {}, {}
    for _, chain, token, _ in buys:
        chains[chain] = chains.get(chain, 0) + 1
        tokens[token] = tokens.get(token, 0) + 1
    top = lambda d: max(d.items(), key=lambda kv: kv[1]) if d else (None, 0)
    chain, chain_n = top(chains)
    token, token_n = top(tokens)
    usd = sorted(r[3] for r in buys if r[3] is not None)
    return dict(trader_id=trader_id, buys=len(buys), sells=sells,
                median_buy_usd=usd[len(usd) // 2] if usd else None,
                top_chain=chain, top_chain_share=round(chain_n / len(buys), 3) if buys else None,
                top_token=token, top_token_share=round(token_n / len(buys), 3) if buys else None,
                distinct_tokens=len(tokens))
