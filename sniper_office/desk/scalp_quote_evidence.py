"""Read-only Scalp research evidence from a captured Solana account batch.

The order engine does not consume these receipts. A reserve bound excludes
fees, execution and landing, and cannot stand in for an exact-size quote.
"""

from dataclasses import asdict, dataclass
from math import isfinite

from . import onchain


PUMPSWAP = 'pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA'
TOKEN = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
TOKEN_2022 = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
MAX_ATOMS = (1 << 64) - 1
VIRTUAL_QUOTE_OFFSET = 245  # PumpSwap Pool's appended signed i128
VIRTUAL_QUOTE_END = VIRTUAL_QUOTE_OFFSET + 16


@dataclass(frozen=True)
class ReserveSample:
    pool: str
    base_mint: str
    quote_mint: str
    slot: int
    seen_at: float
    base_atoms: int
    quote_vault_atoms: int
    effective_quote_atoms: int


def _positive_finite(value):
    try:
        return type(value) in (int, float) and value > 0 and isfinite(value)
    except OverflowError:
        return False


def _positive_u64(value):
    return type(value) is int and 0 < value <= MAX_ATOMS


def _raw_account(account, owners):
    if isinstance(account, (tuple, list)) and len(account) == 2:
        owner, raw = account
        if owner in owners and isinstance(raw, bytes):
            return raw
    return None


def _vault_atoms(account, mint, pool):
    raw = _raw_account(account, (TOKEN, TOKEN_2022))
    if raw is None or len(raw) < 165 or raw[108] != 1:
        return None
    if onchain.b58(raw[:32]) != mint or onchain.b58(raw[32:64]) != pool:
        return None
    return onchain.token_amount(raw)


def pumpswap_sample(pool, requested_keys, values, *, slot, seen_at):
    """Decode pool plus both vaults from one getMultipleAccounts result.

    Pass the batch itself, never a cache of independent account notices.
    Even matching slots in that cache do not prove one coherent snapshot.
    """
    if not _positive_u64(slot) or not _positive_finite(seen_at) or len(requested_keys) != len(values):
        return None
    accounts = dict(zip(requested_keys, values))
    if len(accounts) != len(requested_keys):
        return None
    raw = _raw_account(accounts.get(pool), (PUMPSWAP,))
    decoded = onchain.decode_pool('pumpswap', raw) if raw is not None else None
    if decoded is None or VIRTUAL_QUOTE_OFFSET < len(raw) < VIRTUAL_QUOTE_END:
        return None
    base_mint, quote_mint = decoded['base'], decoded['quote']
    base_vault, quote_vault = (accounts.get(key) for key in decoded['vaults'])
    if not base_vault or not quote_vault or base_mint == quote_mint:
        return None
    base = _vault_atoms(base_vault, base_mint, pool)
    quote = _vault_atoms(quote_vault, quote_mint, pool)
    if not base or not quote:
        return None
    # PumpSwap's older layouts read absent trailing fields as zero.
    adjustment = int.from_bytes(raw[VIRTUAL_QUOTE_OFFSET:VIRTUAL_QUOTE_END], 'little', signed=True)
    effective_quote = quote + adjustment
    if not 0 < effective_quote <= MAX_ATOMS:
        return None
    return ReserveSample(pool, base_mint, quote_mint, slot, seen_at, base, quote, effective_quote)


def reserve_receipt(sample, *, network, pool, mint, quote_mint, phase, amount_in_atoms, fetched_at,
                    max_age_s, source_slot=None):
    """Bind an exact-input, pre-fee bound to the pinned pool and decision fetch."""
    in_mint, out_mint = (quote_mint, mint) if phase == 'entry' else (mint, quote_mint)
    receipt = dict(state='unavailable', exact_size_quote_status='unavailable', network=network, pool=pool,
                   phase=phase, in_mint=in_mint, out_mint=out_mint,
                   amount_in_atoms=amount_in_atoms, fetched_at=fetched_at, source_slot=source_slot)
    if network != 'solana' or phase not in ('entry', 'stop'):
        reason = 'unsupported_network' if network != 'solana' else 'unsupported_phase'
    elif not _positive_u64(amount_in_atoms):
        reason = 'invalid_atomic_amount'
    elif not _positive_finite(fetched_at) or not _positive_finite(max_age_s) or (
            source_slot is not None and not _positive_u64(source_slot)):
        reason = 'invalid_as_of'
    elif sample is None:
        reason = 'coherent_reserve_sample_missing'
    elif not (isinstance(sample, ReserveSample) and _positive_finite(sample.seen_at) and all(
            _positive_u64(value) for value in (sample.slot, sample.base_atoms,
                                               sample.quote_vault_atoms, sample.effective_quote_atoms))):
        reason = 'invalid_reserve_sample'
    elif (sample.pool, sample.base_mint, sample.quote_mint) != (pool, mint, quote_mint):
        reason = 'pool_or_mint_mismatch'
    elif sample.seen_at > fetched_at:
        reason = 'reserve_sample_from_future'
    elif fetched_at - sample.seen_at > max_age_s:
        reason = 'reserve_sample_stale'
    elif source_slot is not None and sample.slot != source_slot:
        reason = 'source_slot_mismatch'
    else:
        if phase == 'entry':
            reserve_in, reserve_out, vault_out = sample.effective_quote_atoms, sample.base_atoms, sample.base_atoms
        else:
            reserve_in, reserve_out, vault_out = sample.base_atoms, sample.effective_quote_atoms, sample.quote_vault_atoms
        ceiling = min(vault_out, amount_in_atoms * reserve_out // (reserve_in + amount_in_atoms))
        receipt.update(state='reserve_bound', reserve_sample=asdict(sample),
                       slot_binding='evaluator_slot_match' if source_slot is not None else 'nearby_sample_only',
                       pre_fee_output_ceiling_atoms=ceiling, source='pumpswap:getMultipleAccounts')
        reason = 'fee_and_execution_unverified'
    return dict(receipt, exact_size_quote_reason=reason)
