"""Scalp reserve receipts use one captured account batch and preserve missing quote evidence."""

import base64
from dataclasses import replace
import json
from pathlib import Path

import pytest

from sniper_office.desk import onchain, scalp_quote_evidence as evidence, ticks


@pytest.fixture
def pool_batch():
    pools = json.loads((Path(__file__).parent / 'fixtures' / 'onchain_sol.json').read_text())
    pool = next(row for row in pools.values() if row['kind'] == 'pumpswap')
    accounts = {key: base64.b64decode(raw) for key, raw in pool['accts'].items()}
    accounts = {
        key: (evidence.PUMPSWAP if key == pool['pk'] else
              evidence.TOKEN_2022 if len(raw) > 165 else evidence.TOKEN, raw)
        for key, raw in accounts.items()
    }
    return pool, accounts


def sample(pool_batch, *, slot=100, seen_at=20):
    pool, accounts = pool_batch
    return evidence.pumpswap_sample(pool['pk'], list(accounts), list(accounts.values()), slot=slot, seen_at=seen_at)


def receipt(pool_fixture, observed, phase='stop', **changes):
    request = dict(network='solana', pool=pool_fixture['pk'], mint=pool_fixture['base'],
                   quote_mint=pool_fixture['quote'], phase=phase,
                   amount_in_atoms=500_000_000, fetched_at=21, max_age_s=2, source_slot=100)
    return evidence.reserve_receipt(observed, **(request | changes))


@pytest.mark.parametrize('phase', ['entry', 'stop'])
def test_real_pool_batch_produces_only_a_pre_fee_size_bound(pool_batch, phase):
    pool, _ = pool_batch
    observed = sample(pool_batch)
    result = receipt(pool, observed, phase)
    expected_mints = [pool['base'], pool['quote']]
    if phase == 'entry':
        expected_mints.reverse()
    assert [result['in_mint'], result['out_mint']] == expected_mints
    assert result['amount_in_atoms'] == 500_000_000
    assert result['reserve_sample']['slot'] == 100
    assert result['reserve_sample']['seen_at'] == 20
    assert result['state'] == 'reserve_bound'
    assert result['slot_binding'] == 'evaluator_slot_match'
    assert result['exact_size_quote_status'] == 'unavailable'
    assert result['exact_size_quote_reason'] == 'fee_and_execution_unverified'
    assert 0 < result['pre_fee_output_ceiling_atoms'] < (
        observed.base_atoms if phase == 'entry' else observed.quote_vault_atoms)


@pytest.mark.parametrize('adjustment', [-300_000_000, 300_000_000])
def test_signed_virtual_reserve_changes_the_bound(pool_batch, adjustment):
    pool, accounts = pool_batch
    owner, body = accounts[pool['pk']]
    accounts[pool['pk']] = owner, body[:245] + adjustment.to_bytes(16, 'little', signed=True) + body[261:]
    observed = sample(pool_batch)
    result = receipt(pool, observed)
    assert observed.effective_quote_atoms == observed.quote_vault_atoms + adjustment
    assert result['pre_fee_output_ceiling_atoms'] == min(
        observed.quote_vault_atoms, 500_000_000 * observed.effective_quote_atoms // (observed.base_atoms + 500_000_000))


def test_same_rpc_slot_alone_does_not_supply_missing_reserves(pool_batch):
    pool, accounts = pool_batch
    accounts.pop(pool['pk'])
    assert sample(pool_batch) is None
    assert receipt(pool, None)['exact_size_quote_reason'] == 'coherent_reserve_sample_missing'


def test_an_unanchored_fetch_is_only_a_nearby_sample(pool_batch):
    pool, _ = pool_batch
    result = receipt(pool, sample(pool_batch), 'entry', source_slot=None)
    assert result['state'] == 'reserve_bound'
    assert result['slot_binding'] == 'nearby_sample_only'
    assert result['exact_size_quote_status'] == 'unavailable'


def test_missing_or_malformed_accounts_fail_closed(pool_batch):
    pool, accounts = pool_batch
    keys, values = list(accounts), list(accounts.values())
    assert evidence.pumpswap_sample(pool['pk'], keys, values[:-1], slot=100, seen_at=20) is None
    accounts[pool['pk']] = evidence.PUMPSWAP, None
    assert sample(pool_batch) is None


@pytest.mark.parametrize('invalid', [dict(seen_at=float('nan')), dict(base_atoms=-1), dict(quote_vault_atoms=0)])
def test_invalid_normalized_samples_are_unavailable(pool_batch, invalid):
    pool, _ = pool_batch
    result = receipt(pool, replace(sample(pool_batch), **invalid))
    assert result['state'] == 'unavailable'
    assert result['exact_size_quote_reason'] == 'invalid_reserve_sample'


def test_vault_mint_and_authority_are_checked(pool_batch):
    pool, accounts = pool_batch
    base_vault, quote_vault = pool['vaults']
    owner, body = accounts[base_vault]
    accounts[base_vault] = owner, accounts[quote_vault][1][:32] + body[32:]
    assert sample(pool_batch) is None
    accounts[base_vault] = owner, body[:32] + b'\0' * 32 + body[64:]
    assert sample(pool_batch) is None


def test_truncated_virtual_reserves_fail_closed(pool_batch):
    pool, accounts = pool_batch
    owner, body = accounts[pool['pk']]
    accounts[pool['pk']] = owner, body[:250]
    assert sample(pool_batch) is None


@pytest.mark.parametrize(('changes', 'reason'), [
    ({'network': 'base'}, 'unsupported_network'),
    ({'pool': 'another_pool'}, 'pool_or_mint_mismatch'),
    ({'mint': 'another_mint'}, 'pool_or_mint_mismatch'),
    ({'quote_mint': 'another_quote'}, 'pool_or_mint_mismatch'),
    ({'source_slot': 99}, 'source_slot_mismatch'),
    ({'source_slot': True}, 'invalid_as_of'),
    ({'fetched_at': 19.9}, 'reserve_sample_from_future'),
    ({'fetched_at': 22.1}, 'reserve_sample_stale'),
    ({'max_age_s': float('inf')}, 'invalid_as_of'),
    ({'amount_in_atoms': None}, 'invalid_atomic_amount'),
    ({'amount_in_atoms': 10.5}, 'invalid_atomic_amount'),
    ({'amount_in_atoms': True}, 'invalid_atomic_amount'),
    ({'amount_in_atoms': 1 << 64}, 'invalid_atomic_amount'),
])
def test_unusable_inputs_cannot_return_a_number(pool_batch, changes, reason):
    pool, _ = pool_batch
    result = receipt(pool, sample(pool_batch), **changes)
    assert result['state'] == 'unavailable'
    assert result['exact_size_quote_reason'] == reason
    assert 'pre_fee_output_ceiling_atoms' not in result


def resolve_pool(pool_batch, sampler, *, extra_pool_missing=False):
    pool, accounts = pool_batch
    requested = []

    def rpc(_url, body):
        keys = body['params'][0]
        requested.append(keys)
        values = []
        for key in keys:
            if key == pool['pk'] and len(keys) > 1 and extra_pool_missing:
                values.append(None)
            else:
                owner, raw = accounts[key]
                values.append(dict(owner=owner, data=[base64.b64encode(raw).decode(), 'base64']))
        return dict(result=dict(context=dict(slot=100 + len(requested)), value=values))

    watcher = onchain.OnChain(dict(sol_rpc_url='https://rpc.invalid/'), rpc=rpc, clock=lambda: 20,
                              start=False, pumpswap_sample=sampler)
    pair = dict(pairAddress=pool['pk'], quoteToken={'address': pool['quote']},
                priceNative=pool['expect_ratio'], priceUsd=pool['expect_ratio'], liquidity={'usd': 20_000})
    assert watcher.resolve('solana', pool['base'], pair)
    assert requested == [[pool['pk']], [*pool['vaults'], pool['base'], pool['quote'], pool['pk']]]
    watcher.ws_ok = True
    assert watcher.read('solana', pool['base'])['price_usd'] == pytest.approx(pool['expect_ratio'], rel=.03)
    return watcher


def test_sampler_failure_does_not_block_pool_resolution(pool_batch, caplog):
    def sampler(*args, **kwargs):
        raise RuntimeError('synthetic sampler failure')

    pool, _ = pool_batch
    watcher = resolve_pool(pool_batch, sampler)
    assert 'reserve_sample' not in watcher.read('solana', pool['base'])
    assert caplog.messages.count('pumpswap_reserve_sample_unavailable') == 1


def test_missing_extra_pool_account_still_resolves_the_price(pool_batch):
    pool, _ = pool_batch
    watcher = resolve_pool(pool_batch, evidence.pumpswap_sample, extra_pool_missing=True)
    assert 'reserve_sample' not in watcher.read('solana', pool['base'])


def test_recorder_persists_the_shadow_sample_once_with_its_own_slot(pool_batch, tmp_path):
    pool, _ = pool_batch
    watcher = resolve_pool(pool_batch, evidence.pumpswap_sample)
    recorder = ticks.Recorder(dict(j7_db=tmp_path / 'ticks.db'), onchain=watcher, clock=lambda: 21)
    try:
        recorder.watched = {('solana', pool['base']): (0, pool['pk'])}
        recorder.resolve('solana', pool['base'], pool['pk'], 21)
        assert recorder.flush() == 1
        watcher.entries[('solana', pool['base'])].slot = 105
        recorder.clock = lambda: 23
        assert recorder.flush() == 1
        [(address, slot, seen_at, proof)] = recorder.db.execute('SELECT * FROM scalp_pumpswap_samples')
        assert (address, slot, seen_at) == (pool['pk'], '102', 20)
        assert json.loads(proof)['base_mint'] == pool['base']
        assert recorder.db.execute('SELECT slot FROM ticks ORDER BY id').fetchall() == [(102,), (105,)]
    finally:
        recorder.db.close()
