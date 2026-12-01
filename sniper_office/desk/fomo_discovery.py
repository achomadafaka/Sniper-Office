"""Offline discovery leads from stored FOMO holder samples. A lead is a trader to verify, never a trader to copy.

Ranking uses only holder-sample fields: per-coin realized P&L and held value. A sample sees only the largest holders,
so winners look more common than they are. Verify each lead with a profile and trade reads before it counts.
"""

MIN_COINS = 2   # a lead must show up in at least two sampled coins and realize a gain in at least one


def _num(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def candidates(holder_docs, exclude=()):
    seen = {}
    skip = set(exclude)
    for doc in holder_docs:
        if not isinstance(doc, dict) or doc.get('state') != 'known' or not doc.get('mint'):
            continue
        for h in doc.get('holders') or []:
            uid = h.get('user_id') if isinstance(h, dict) else None
            if not uid or h.get('is_dev') or uid in skip:
                continue
            row = seen.setdefault(uid, dict(handle=None, mints=set(), positive=0, realized=0.0, value=0.0))
            if doc['mint'] in row['mints']:
                continue          # one sample per coin, even if it was read twice
            row['mints'].add(doc['mint'])
            row['handle'] = row['handle'] or h.get('handle')
            pnl = _num(h.get('realized_pnl_usd'))
            if pnl is not None:
                row['realized'] += pnl
                row['positive'] += pnl > 0
            value = _num(h.get('value_usd'))
            if value is not None:
                row['value'] += value
    out = [dict(user_id=uid, handle=r['handle'], coins=len(r['mints']), coins_realized_positive=r['positive'],
                realized_pnl_usd=round(r['realized'], 2), held_value_usd=round(r['value'], 2), verified=False)
           for uid, r in seen.items() if len(r['mints']) >= MIN_COINS and r['positive'] >= 1]
    out.sort(key=lambda c: (-c['coins_realized_positive'], -c['realized_pnl_usd'], c['user_id']))
    return dict(candidates=out, note='Leads from holder samples. Not verified, not a recommendation to copy.')


def demo():
    docs = [
        dict(state='known', mint='M1', holders=[dict(user_id='a', handle='alpha', realized_pnl_usd=50.0, value_usd=10.0),
                                                dict(user_id='d', handle='dev', is_dev=True, realized_pnl_usd=900.0)]),
        dict(state='known', mint='M2', holders=[dict(user_id='a', realized_pnl_usd=30.0), dict(user_id='b', realized_pnl_usd=-5.0)]),
        dict(state='known', mint='M3', holders=[dict(user_id='b', realized_pnl_usd=-1.0)]),
    ]
    out = candidates(docs)
    assert [c['user_id'] for c in out['candidates']] == ['a'] and out['candidates'][0]['realized_pnl_usd'] == 80.0, out
    return out


if __name__ == '__main__':
    print(demo())


def holder_changes(prev_doc, now_doc, *, value_move=0.5):
    """Compare two holder samples of one coin. Sample changes are not sales: a holder can drop out of the top list."""
    if not isinstance(now_doc, dict) or now_doc.get('state') != 'known':
        return dict(state='unknown', reason='current_sample_unavailable')

    def index(doc):
        return {h['user_id']: h for h in doc.get('holders') or [] if isinstance(h, dict) and h.get('user_id')}

    now = index(now_doc)
    if not isinstance(prev_doc, dict) or prev_doc.get('state') != 'known':
        return dict(state='baseline', holders=len(now))
    prev = index(prev_doc)
    moved = []
    for uid in sorted(now.keys() & prev.keys()):
        before, after = _num(prev[uid].get('value_usd')), _num(now[uid].get('value_usd'))
        if before and after is not None and before > 0 and abs(after - before) / before >= value_move:
            moved.append(dict(user_id=uid, before_usd=round(before, 2), after_usd=round(after, 2)))
    new = sorted(now.keys() - prev.keys())
    return dict(state='changed' if (new or moved or prev.keys() - now.keys()) else 'no_change',
                new=new, dropped=sorted(prev.keys() - now.keys()), moved=moved,
                new_dev_holders=[uid for uid in new if now[uid].get('is_dev')],
                note='Top-holder sample only. Drops can be sample movement, not sales.')
