"""End-to-end demo: OMO discovers a wallet, evaluates it, arms it, gets a J7 event, researches it, removes it.

    python3 sniper_office/desk/wallet_watch_demo.py [workdir]

Uses a scratch directory and fixture J7 rows (real j7 schema). No FOMO or J7 call, no trade, no signing.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sniper_office.desk import j7  # noqa: E402
from sniper_office.services import wallet_watch as W  # noqa: E402

WALLET = 'fixture-trader-1'
T0 = 1795910400.0


def step(name, out):
    print(f'{name:<11} {json.dumps(out, sort_keys=True)}')
    return out


def main(workdir=None):
    work = Path(workdir or tempfile.mkdtemp(prefix='wallet_watch_demo_'))
    ww = W.open_db(work / 'wallet_watch.db')
    chain = j7.open_db(str(work / 'j7.db'))

    step('discover', W.discover(ww, actor='omo', wallet=WALLET, source='holder_analysis:fixture-token',
                                reason='Top early holder on a fixture token, bought before the first big candle.',
                                evidence=['fixture:holders/fixture-token#1'], at=T0))
    step('evaluate', W.evaluate(ww, actor='omo', wallet=WALLET, verdict='notify',
                                reason='Three early wins in fixture history; worth live alerts.',
                                evidence=['fixture:history/fixture-trader-1'], at=T0 + 1))
    step('add', W.add(ww, actor='omo', wallet=WALLET, category='notify',
                      reason='Meets the notify bar from the evaluation.', evidence=['fixture:history/fixture-trader-1'], at=T0 + 2))
    step('arm', W.arm(ww, actor='omo', wallet=WALLET, reason='Live alerts on.', at=T0 + 3))

    chain.execute('INSERT INTO j7_signals(signal_id,kind,trader_id,chain,token,side,usd,recv_at) VALUES(?,?,?,?,?,?,?,?)',
                  ('evt-buy-1', 'fomo', WALLET, 'bsc', '0xfixture', 'buy', 420.0, T0 + 10))
    step('ingest', W.ingest(ww, chain, now=T0 + 11))
    event = W.pending(ww)[0]
    print(f"notify      {event['event_id']} route={event['route']} notify={event['notify']}")
    assert event['notify'] == 1 and event['route'] == 'discovery'

    step('research', W.resolve(ww, actor='omo', event_id=event['event_id'], verdict='research',
                               reason='Buy is a discovery signal only: check the token and holders before any decision.',
                               evidence=['fixture:token-check/0xfixture'], at=T0 + 20))
    step('remove', W.remove(ww, actor='omo', wallet=WALLET, reason='Demo teardown: trader no longer in scope.', at=T0 + 30))

    print('audit:')
    for row in W.explain(ww, WALLET):
        print(f"  #{row['seq']} {row['action']:<9} by {row['actor']}: {row['reason']}")
    ok, bad = W.verify(ww)
    print(f'chain ok={ok} bad_seq={bad} list={W.state(ww)[WALLET]}')
    assert ok and W.state(ww)[WALLET]['listed'] is False
    assert [r['action'] for r in W.explain(ww, WALLET)] == ['discover', 'evaluate', 'add', 'arm', 'research', 'remove']
    print(f'workdir {work}')


if __name__ == '__main__':
    main(*sys.argv[1:2])
