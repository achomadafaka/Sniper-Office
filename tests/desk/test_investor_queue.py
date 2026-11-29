from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier
from types import SimpleNamespace

import pytest

from sniper_office import plugins
from sniper_office.desk import investor, paper
from sniper_office.services import invest_queue as queue
from test_desk_plugin import call, seat, write_json


NOW = 1_800_000_000.
MINT = '0x' + 'ab' * 20
POOL = '0x' + 'de' * 20
ANOTHER_MINT = '0x' + 'cd' * 20
PRIVATE_REF = 'provider blob and instructions outside the wake prompt'


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    journal_path = tmp_path / 'invest.sqlite'
    cfg = dict(role=paper.INVEST_ROLE, ledger_epoch=paper.INVEST_BOOK, invest_admission_enforced=True,
               omo_pipeline_db=str(journal_path), invest_batch_max=2, invest_lease_s=60, invest_candidates_max=1)
    tools = seat(tmp_path, monkeypatch, role=paper.INVEST_ROLE, cfg=cfg, groups=['invest'])
    tools.cfg.update(epoch=tools.epoch, generation=tools.generation, office_db=tools.db_path)
    host = plugins.Host(tools.cfg)
    investor.register(host)
    tools.extra.update(host.tools)
    with closing(sqlite3.connect(tools.db_path)) as office, closing(sqlite3.connect(journal_path)) as journal:
        host_seat = SimpleNamespace(cfg=tools.cfg, office=office, actor=tools.actor, clock=lambda: NOW,
                                    state=dict(incarnation=tools.incarnation))
        yield host.wake_sources[0], host_seat, tools, journal


def enqueue(journal, source='local:probe', mint=MINT, priority=1, tier='health_check'):
    return queue.enqueue(journal, source_key=source, kind='held_review', priority=priority, tier=tier,
                         network='bsc', mint=mint, refs=[dict(source=PRIVATE_REF)], now=NOW)


def test_wake_prompts_carry_no_free_text_and_claim_only_after_recovery(bridge):
    wake_source, host, tools, journal = bridge
    first = enqueue(journal)
    enqueue(journal, source='local:other', mint=ANOTHER_MINT, priority=3)
    selected = wake_source(host, True)
    assert (selected['type'], selected['urgent']) == ('invest_queue', True)
    old_owner = f'{host.actor}:1'
    assert queue.claimed(journal, owner=old_owner, now=NOW) == []
    with host.office:
        host.office.execute('UPDATE office_v2_roster SET incarnation=2 WHERE actor_id=?', (host.actor,))
    host.state['incarnation'] = tools.incarnation = 2

    prompt = selected['prepare'](host)['prompt']
    doc = json.loads(prompt)
    assert doc['items'] == [dict(id=first['id'], kind='held_review', priority=1, tier='health_check', version=1)]
    assert doc['stats']['processing'] == 1 and doc['stats']['pending'] == 1
    assert all(type(value) in (int, float) for value in doc['stats'].values())
    assert not any(value in prompt for value in (PRIVATE_REF, MINT, POOL, 'lease_token', 'lease_epoch'))
    assert queue.claimed(journal, owner=old_owner, now=NOW) == []
    assert len(queue.claimed(journal, owner=f'{host.actor}:2', now=NOW)) == 1


def test_prepared_wake_does_not_replace_changed_selection(bridge):
    wake_source, host, _, journal = bridge
    first = enqueue(journal)
    selected = wake_source(host, True)
    merged = enqueue(journal, source='local:merge', priority=0, tier='full_reassessment')
    new = enqueue(journal, source='local:unselected', mint=ANOTHER_MINT)

    assert merged['id'] == first['id'] and merged['version'] == 2
    assert selected['prepare'](host) is None
    assert queue.claimed(journal, owner=f'{host.actor}:1', now=NOW) == []
    assert [(row['id'], row['version']) for row in queue.select_candidates(journal, now=NOW, limit=2, urgent=True)] == [
        (first['id'], 2), (new['id'], 1),
    ]


def test_prepared_wake_freezes_only_the_leases_from_its_selection(bridge):
    wake_source, host, _, journal = bridge
    old = enqueue(journal, source='other-active', mint=ANOTHER_MINT, priority=3)
    owner = f'{host.actor}:1'
    assert queue.claim(journal, owner=owner, now=NOW, limit=1, lease_s=60)[0]['id'] == old['id']
    item = enqueue(journal)

    prepared = wake_source(host, True)['prepare'](host)
    assert prepared['lease_scope'] == (host.actor, host.cfg['epoch'], host.cfg['generation'], 1)
    binding, = prepared['lease_bindings']
    assert binding['item_id'] == item['id'] and binding['network'] == 'bsc' and binding['mint'] == MINT.lower()
    live = next(row for row in queue.claimed(journal, owner=owner, now=NOW) if row['id'] == item['id'])
    assert binding['claimed_at'] == live['claimed_at'] == NOW
    assert binding['baseline_seq'] == live['baseline_seq'] == 0
    assert dict(binding['lease']) == live['lease']
    assert not any(data in prepared['prompt'] for data in (MINT, owner, live['lease']['token']))
    with pytest.raises(TypeError):
        binding['item_id'] = old['id']
    with pytest.raises(TypeError):
        binding['lease']['token'] = 'changed'

    prepared['release']()
    replacement, = wake_source(host, True)['prepare'](host)['lease_bindings']
    assert dict(binding['lease']) == live['lease'] and replacement['lease']['token'] != live['lease']['token']


@pytest.mark.parametrize('field', ['actor', 'epoch', 'generation'])
def test_selected_work_cannot_produce_frozen_bindings_under_another_scope(bridge, field):
    wake_source, host, _, journal = bridge
    item = enqueue(journal)
    selected = wake_source(host, True)
    if field == 'actor':
        host.actor = 'other-investor'
    else:
        host.cfg[field] = 'foreign-epoch' if field == 'epoch' else 2
    assert selected['prepare'](host) is None
    assert queue.select_candidates(journal, now=NOW, limit=1)[0]['id'] == item['id']


def test_prepared_release_returns_exact_leases_without_discarding_alerts(bridge):
    wake_source, host, _, journal = bridge
    first = enqueue(journal)
    prepared = wake_source(host, True)['prepare'](host)
    assert json.loads(prepared['prompt'])['items'][0]['id'] == first['id']
    merged = enqueue(journal, source='more-evidence', mint=MINT)
    assert merged['version'] == 2 and merged['state'] == 'processing'

    prepared['release']()
    assert queue.claimed(journal, owner=f'{host.actor}:1', now=NOW) == []
    assert queue.select_candidates(journal, now=NOW, limit=1, urgent=True)[0]['version'] == 2
    new = wake_source(host, True)['prepare'](host)
    prepared['release']()
    [current] = queue.claimed(journal, owner=f'{host.actor}:1', now=NOW)
    assert current['attempts'] == 0 and current['claimed_version'] == 2
    assert json.loads(new['prompt'])['items'][0]['version'] == 2


@pytest.mark.parametrize('change', [
    {'role': 'head'}, {'epoch_id': 'foreign'}, {'generation': 2}, {'incarnation': 2}, {'sealed': 1},
])
def test_prepare_refuses_stale_roster(bridge, change):
    wake_source, host, _, journal = bridge
    first = enqueue(journal)
    selected = wake_source(host, True)
    column, value = next(iter(change.items()))
    with host.office:
        host.office.execute(f'UPDATE office_v2_roster SET {column}=? WHERE actor_id=?', (value, host.actor))
    assert selected['prepare'](host) is None
    assert [row['id'] for row in queue.select_candidates(journal, now=NOW, limit=2)] == [first['id']]


def test_prepare_with_a_busy_roster_preserves_the_unclaimed_item(bridge):
    wake_source, host, tools, journal = bridge
    first = enqueue(journal)
    selected = wake_source(host, True)
    with closing(sqlite3.connect(tools.db_path)) as roster_writer:
        roster_writer.execute('BEGIN IMMEDIATE')
        assert selected['prepare'](host) is None
        assert queue.stats(journal, NOW)['processing'] == 0
        roster_writer.rollback()
    assert json.loads(selected['prepare'](host)['prompt'])['items'][0]['id'] == first['id']


def test_queue_tools_refuse_other_owner_and_stale_leases(bridge):
    wake_source, host, tools, journal = bridge
    item = enqueue(journal)
    assert wake_source(host, True)['prepare'](host)
    error, result = call(tools, 'invest_queue_claimed')
    assert not error and result['state'] == 'known'
    row, = result['items']
    assert row['id'] == item['id'] and row['refs'] == [{'source': PRIVATE_REF}]
    lease = row['lease']
    assert lease['owner'] == f'{host.actor}:1'
    check = dict(conclusion='no_material_change', checked=['host-local acknowledgement'])

    with host.office:
        other_actor = 'second-investor'
        host.office.execute('INSERT INTO office_v2_roster VALUES(?,?,?,?,?,0,0)',
                            (other_actor, tools.epoch, paper.INVEST_ROLE, tools.generation, tools.incarnation))
    tools.actor = other_actor
    assert call(tools, 'invest_queue_claimed')[1]['items'] == []
    assert call(tools, 'invest_queue_renew', item_id=row['id'], lease=lease)[1]['reason'] == 'lease_lost'
    assert call(tools, 'invest_queue_done', item_id=row['id'], lease=lease, check=check)[1]['reason'] == 'lease_lost'

    tools.actor = host.actor
    stale = dict(lease, epoch=lease['epoch'] + 1)
    assert call(tools, 'invest_queue_done', item_id=row['id'], lease=stale, check=check)[1]['reason'] == 'lease_lost'
    assert call(tools, 'invest_queue_renew', item_id=row['id'], lease=lease)[1]['state'] == 'renewed'
    assert call(tools, 'invest_queue_done', item_id=row['id'], lease=lease, check=check)[1]['state'] == 'completed'
    assert call(tools, 'invest_queue_claimed')[1]['items'] == []


def test_claimed_tool_keeps_review_refs_and_version_frozen_on_new_alert(bridge):
    wake_source, host, tools, journal = bridge
    item = enqueue(journal)
    assert wake_source(host, True)['prepare'](host)
    merged = queue.enqueue(journal, source_key='local:second', kind='trader_sell', priority=1,
                           tier='full_reassessment', network='bsc', mint=MINT, refs=['new alert'], now=NOW)
    assert merged['id'] == item['id'] and merged['version'] == 2

    row, = call(tools, 'invest_queue_claimed')[1]['items']
    assert row['kind'] == 'held_review' and row['version'] == 1 and row['tier'] == 'health_check'
    assert row['refs'] == [dict(source=PRIVATE_REF)]
    result = call(tools, 'invest_queue_done', item_id=row['id'], lease=row['lease'],
                  check=dict(conclusion='no_material_change', checked=['ledger review']))[1]
    assert result['state'] == 'pending' and result['result']['superseded'] is True


def test_oversized_ref_keeps_every_lease_and_reports_truncation(bridge):
    wake_source, host, tools, journal = bridge
    large = queue.enqueue(journal, source_key='local:large', kind='held_review', priority=0, tier='health_check',
                          network='bsc', mint=MINT, refs=['small ref', 'x' * (2 * paper.MAX_OUTPUT)], now=NOW)
    small = enqueue(journal, source='local:small', mint=ANOTHER_MINT)
    assert wake_source(host, True)['prepare'](host)

    error, reply = call(tools, 'invest_queue_claimed')
    assert not error and [row['id'] for row in reply['items']] == [large['id'], small['id']]
    large_item, small_item = reply['items']
    assert large_item['refs'] == ['small ref'] and large_item['refs_truncated'] is True
    assert small_item['refs'] == [dict(source=PRIVATE_REF)] and not small_item.get('refs_truncated', False)
    assert all(row['lease']['token'] for row in reply['items'])


def test_queue_tool_refuses_same_incarnation_from_stale_generation(bridge):
    wake_source, host, tools, journal = bridge
    enqueue(journal)
    assert wake_source(host, True)['prepare'](host)
    with host.office:
        host.office.execute('UPDATE office_v2_roster SET generation=2 WHERE actor_id=?', (host.actor,))
    error, reply = call(tools, 'invest_queue_claimed')
    assert error and reply['reason'] == 'invest_role_required'


def test_candidate_dedupe_is_actor_coin_day_and_daily_cap_is_atomic(bridge, tmp_path):
    _, host, tools, journal = bridge

    def add(mint, pool=POOL):
        return call(tools, 'invest_candidate_add', network='bsc', mint=mint, pool=pool, why=PRIVATE_REF)

    error, first = add(MINT)
    assert not error and first['state'] == 'queued'
    error, second = add('0x' + MINT[2:].upper(), '0x' + 'ff' * 20)
    assert not error and second['state'] == 'duplicate' and second['id'] == first['id']
    error, refused = add(ANOTHER_MINT)
    assert error and refused['reason'] == 'invest_candidates_cap'
    entries = journal.execute('SELECT kind,priority,tier,network,mint,refs,version FROM invest_queue').fetchall()
    kind, priority, tier, network, mint, refs, version = entries[0]
    assert len(entries) == 1 and (kind, priority, tier, network, mint, version) == (
        'self_candidate', 3, 'full_reassessment', 'bsc', MINT, 1,
    )
    assert json.loads(refs) == [dict(pool=POOL, why=PRIVATE_REF)]

    other_actor = 'second-investor'
    with host.office:
        host.office.execute('INSERT INTO office_v2_roster VALUES(?,?,?,?,?,0,0)',
                            (other_actor, tools.epoch, paper.INVEST_ROLE, tools.generation, tools.incarnation))
    tools.actor = other_actor
    error, third = add(MINT)
    assert not error and third['state'] == 'queued' and third['id'] == first['id']
    assert journal.execute('SELECT version FROM invest_queue').fetchone() == (2,)

    tools.actor = host.actor
    tomorrow = NOW + 86400
    tools.clock = lambda: tomorrow
    write_json(tmp_path / 'clock.json', dict(offset_s=0., at=tomorrow))
    assert add(ANOTHER_MINT)[1]['state'] == 'queued'


def test_concurrent_candidate_add_cannot_use_one_remaining_slot_twice(bridge):
    _, _, tools, journal = bridge
    barrier = Barrier(2, timeout=5)

    def add(mint):
        barrier.wait()
        return call(tools, 'invest_candidate_add', network='bsc', mint=mint, pool=POOL, why='Compare tokenomics')

    with ThreadPoolExecutor(max_workers=2) as workers:
        replies = list(workers.map(add, (MINT, ANOTHER_MINT)))
    assert sorted((error, reply.get('reason')) for error, reply in replies) == [
        (False, None), (True, 'invest_candidates_cap'),
    ]
    assert journal.execute('SELECT count(*) FROM invest_queue_sources').fetchone() == (1,)


@pytest.mark.parametrize('network,mint,pool', [
    ('not-a-dex-chain', MINT, POOL), ('bsc', 'bad mint', POOL), ('bsc', MINT, None),
    ('bsc', MINT, 'So11111111111111111111111111111111111111112'), ('solana', MINT, POOL),
])
def test_candidate_refuses_inexact_chain_mint_or_pool(bridge, network, mint, pool):
    _, _, tools, journal = bridge
    error, reply = call(tools, 'invest_candidate_add', network=network, mint=mint, pool=pool, why='Evidence to examine')
    assert error and reply['reason'] == 'candidate_invalid'
    assert queue.stats(journal, NOW)['pending'] == 0
