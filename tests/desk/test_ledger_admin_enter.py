import json
import sqlite3

import pytest

from sniper_office.desk import ledger_admin as A, paper as P
from sniper_office.desk.candidate_tickets import TicketWriter

NOW = 1_800_000_000
MINT = '0x' + 'Ab' * 20
POOL = '0x' + 'Cd' * 20


@pytest.fixture
def cli(tmp_path, monkeypatch):
    office = tmp_path / 'office.db'
    with sqlite3.connect(office) as db:
        db.execute('CREATE TABLE office_v2_roster(actor_id, role, sealed)')
        db.execute("INSERT INTO office_v2_roster VALUES('omo-paper', 'omo', 0)")
    offset = tmp_path / 'clock.json'
    offset.write_text(json.dumps(dict(at=NOW - 1, offset_s=2)))
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps(dict(policy=dict(omo=dict(seal=True, gate=True, since=NOW - 10), rug_rails={}))))
    paper = tmp_path / 'paper.json'
    paper.write_text(json.dumps(dict(
        actor='omo-paper', role='omo', ledger_epoch='omo-1', clock_file=str(offset),
        office_db=str(office), desk_db=str(tmp_path / 'desk.db'), book_policy=str(policy),
    )))
    config = tmp_path / 'pipeline.json'
    config.write_text(json.dumps(dict(paper_seat_config=str(paper), networks=['bsc'])))
    monkeypatch.setattr(A.time, 'time', lambda: NOW)

    def args(**changes):
        flags = dict(config=config, book='omo-1', network='bsc', mint=MINT, pool=POOL,
                     override='sell_probe_unknown', reason='Specific entry thesis', operator_note='Confirmed scope')
        flags.update(changes)
        return ['enter', *(item for key, value in flags.items() for item in ('--' + key.replace('_', '-'), str(value)))]

    return args, office, policy


def test_enter_uses_effective_omo_paper_identity_and_same_audit(cli, monkeypatch, capsys):
    args, _, _ = cli
    calls = []

    def ticket(self, network, mint, pool, source, at, *, operator_override):
        assert (network, mint, pool, source, at) == ('bsc', MINT.lower(), POOL.lower(), 'omo_screen', NOW - 2)
        assert self.cfg['actor'] == 'omo-paper'
        assert operator_override == dict(
            kind='sell_probe_unknown', operator=A.pwd.getpwuid(A.os.geteuid()).pw_name,
            reason='Specific entry thesis', note='Confirmed scope', at=NOW,
            book='omo-1', network='bsc', mint=MINT.lower(), pool=POOL.lower(),
        )
        calls.append(operator_override)
        return 'fresh-ticket', 'PASS', None

    def order(cfg, actor, ticket_id, verdict, cycle_id, *, clock, operator_override):
        assert (actor, ticket_id, cfg['ledger_epoch']) == ('omo-paper', 'fresh-ticket', 'omo-1')
        assert clock() == NOW
        assert verdict['thesis'] == operator_override['reason']
        assert cycle_id.startswith('operator-')
        assert operator_override == calls[0]
        return dict(state='queued', request_id='paper-request', filled=False)

    monkeypatch.setattr(TicketWriter, 'ticket_for_pair', ticket)
    monkeypatch.setattr(P, 'host_order', order)
    assert A.main(args()) in (None, 0)
    receipt = json.loads(capsys.readouterr().out)
    assert receipt.pop('operator_override') == calls[0]
    assert receipt == dict(
        state='queued', request_id='paper-request', filled=False, ticket_id='fresh-ticket',
    )


@pytest.mark.parametrize('changes', [
    dict(book='scalp-1'),
    dict(network='ethereum'),
    dict(mint='alias'),
    dict(pool=MINT),
    dict(override='any_gate'),
    dict(operator_note=' '),
])
def test_enter_rejects_unscoped_input_before_ticket(cli, monkeypatch, changes):
    args, _, _ = cli

    def unexpected(*a, **kw):
        pytest.fail('invalid operator action reached ticket writer')

    monkeypatch.setattr(TicketWriter, 'ticket_for_pair', unexpected)
    with pytest.raises(SystemExit) as error:
        A.main(args(**changes))
    assert error.value.code == 2


def test_enter_refuses_disabled_gate_and_sealed_actor_before_ticket(cli, monkeypatch, capsys):
    args, office, policy = cli

    def unexpected(*a, **kw):
        pytest.fail('inactive operator action reached ticket writer')

    monkeypatch.setattr(TicketWriter, 'ticket_for_pair', unexpected)
    original = policy.read_text()
    policy.write_text(json.dumps(dict(policy=dict(omo=dict(seal=True, gate=False, since=1), rug_rails={}))))
    with pytest.raises(SystemExit):
        A.main(args())
    assert 'pipeline_policy_inactive' in capsys.readouterr().err

    policy.write_text(original)
    with sqlite3.connect(office) as db:
        db.execute('UPDATE office_v2_roster SET sealed=1')
    with pytest.raises(SystemExit):
        A.main(args())
    assert 'pipeline_seat_not_omo' in capsys.readouterr().err


def test_enter_never_queues_a_refused_exact_ticket(cli, monkeypatch, capsys):
    args, _, _ = cli
    monkeypatch.setattr(TicketWriter, 'ticket_for_pair', lambda *a, **kw: ('blocked-ticket', 'SKIP', 'sell_probe_kill'))

    def unexpected(*a, **kw):
        pytest.fail('refused ticket reached queue')

    monkeypatch.setattr(P, 'host_order', unexpected)
    assert A.main(args()) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt.pop('operator_override')['kind'] == 'sell_probe_unknown'
    assert receipt == dict(
        state='refused', ticket_id='blocked-ticket', reason='sell_probe_kill',
    )
