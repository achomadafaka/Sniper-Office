"""Read-only Solana launchpad curve observations for the paper desk."""

import base64
from dataclasses import dataclass, replace
import hashlib
import math
import struct
import time

from .onchain import B58, CURVE_DISC, WSOL, b58
from .rugcheck import SYSTEM_PROGRAM, TOKEN_PROGRAMS, _decode, on_curve

LAUNCHLAB = 'LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj'
PUMPFUN = '6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P'
POOL_DISC = bytes.fromhex('f7ede3f5d7c3de46')
CONFIG_DISC = bytes.fromhex('95089ccaa0fcb0d9')
SOURCE = 'onchain:curve'
HISTORY_LIMIT = 40
TRANSACTION_LIMIT = 8
READ_MAX_S = 12.

# Instruction discriminators and account positions from the programs' public IDLs.
# Each entry binds the side, base mint, curve account and, where present, quote mint.
INSTRUCTIONS = {
    LAUNCHLAB: {
        'afaf6d1f0d989bed': ('create', 6, 5, 7),
        '4399af27da102620': ('create', 6, 5, 7),
        '25be7ede2c9aab11': ('create', 6, 5, 7),
        'faea0d7bd59c13ec': ('buys', 9, 4, 10),
        '18d3742869039938': ('buys', 9, 4, 10),
        '9527de9bd37c981a': ('sells', 9, 4, 10),
        '5fc8472208090ba6': ('sells', 9, 4, 10),
    },
    PUMPFUN: {
        '181ec828051c0777': ('create', 0, 2, None),
        'd6904cec5f8b31b4': ('create', 0, 2, None),
        '66063d1201daebea': ('buys', 2, 3, None),
        '38fc74089edfcd5f': ('buys', 2, 3, None),
        '33e685a4017f83ad': ('sells', 2, 3, None),
        'c2ab1c46684d5b2f': ('buys', 1, 10, 2),
        'b817ee6167c5d33d': ('buys', 1, 10, 2),
        '5df6823ce7e940b2': ('sells', 1, 10, 2),
        'e1f7501ed5b38488': ('buys', 1, 5, 2),
        '07051dc4f5176550': ('buys', 1, 5, 2),
        '1c92de7726c469d5': ('sells', 1, 5, 2),
    },
}


def _pda(program, seeds):
    owner = _decode(program)
    for bump in range(255, -1, -1):
        key = b58(hashlib.sha256(seeds + bytes([bump]) + owner + b'ProgramDerivedAddress').digest())
        if on_curve(key) is False:
            return key
    return None


def curve_addresses(mint):
    """Only the SOL-quoted curves. An account's owner alone cannot bind it to a mint."""
    key = _decode(mint)
    if key is None or mint in (WSOL, SYSTEM_PROGRAM):
        return {}
    return {
        'launchlab': _pda(LAUNCHLAB, b'pool' + key + _decode(WSOL)),
        'pumpfun': _pda(PUMPFUN, b'bonding-curve' + key),
    }


@dataclass(frozen=True)
class Curve:
    venue: str
    mint: str
    pool: str
    slot: int
    fetched_at: float
    quote_mint: str
    base_decimals: int
    quote_decimals: int
    virtual_base: int
    virtual_quote: int
    real_base: int
    real_quote: int
    supply: int
    status: int
    sell_target: int | None = None
    quote_target: int | None = None
    config: str | None = None
    constant_product: bool = True

    @property
    def complete(self):
        return self.status != 0

    @property
    def migrated(self):
        return self.status == 2 if self.venue == 'launchlab' else None if self.complete else False

    @property
    def progress(self):
        return self.real_quote / self.quote_target if self.quote_target else None

    @property
    def quote_liquidity(self):
        return self.real_quote / 10 ** self.quote_decimals

    def _pricing_reserves(self):
        if self.complete or not self.constant_product:
            return None
        base, quote = self.virtual_base, self.virtual_quote
        if self.venue == 'launchlab':
            base -= self.real_base
            quote += self.real_quote
        return (base, quote) if base > 0 and quote > 0 else None

    @property
    def spot_quote(self):
        reserves = self._pricing_reserves()
        if reserves is None:
            return None
        base, quote = reserves
        return quote / base * 10. ** (self.base_decimals - self.quote_decimals)


def _account_bytes(account, owner, discriminator, min_size):
    if not isinstance(account, dict) or account.get('owner') != owner:
        return None
    data = account.get('data')
    if not isinstance(data, list) or len(data) != 2 or data[1] != 'base64' or not isinstance(data[0], str) or len(data[0]) > 2048:
        return None
    try:
        raw = base64.b64decode(data[0], validate=True)
    except ValueError:
        return None
    return raw if len(raw) >= min_size and raw.startswith(discriminator) else None


# https://github.com/raydium-io/raydium-idl/blob/master/raydium_launchpad/raydium_launchpad.json
# GlobalConfig is discriminator, epoch, then curve_type. The SPL quote mint follows the fee fields.
def is_launchlab_constant_product(account):
    raw = _account_bytes(account, LAUNCHLAB, CONFIG_DISC, 115)
    return raw is not None and raw[16] == 0 and b58(raw[83:115]) == WSOL


def decode_curve(mint, pool, account, slot, fetched_at, *, config_account=None):
    if type(slot) is not int or slot < 1 or type(fetched_at) not in (int, float) or not math.isfinite(fetched_at) or fetched_at < 0:
        return None
    addresses = curve_addresses(mint)
    if pool and pool == addresses.get('launchlab'):
        raw = _account_bytes(account, LAUNCHLAB, POOL_DISC, 269)
        if raw is None or b58(raw[205:237]) != mint or b58(raw[237:269]) != WSOL:
            return None
        status, base_dec, quote_dec = raw[17:20]
        supply, sell_target, v_base, v_quote, real_base, real_quote, quote_target = struct.unpack_from('<7Q', raw, 21)
        if (status > 2 or base_dec > 18 or quote_dec != 9 or not 0 < sell_target <= supply or real_base > sell_target
                or not v_base > real_base or not v_quote or not quote_target or real_quote > quote_target):
            return None
        return Curve('launchlab', mint, pool, slot, fetched_at, WSOL, base_dec, quote_dec, v_base, v_quote,
                     real_base, real_quote, supply, status, sell_target, quote_target, b58(raw[141:173]),
                     is_launchlab_constant_product(config_account))
    if pool and pool == addresses.get('pumpfun'):
        # https://github.com/pump-fun/pump-public-docs/blob/main/idl/pump.json
        # Older accounts omit quote_mint. An explicit zero mint also denotes SOL.
        raw = _account_bytes(account, PUMPFUN, CURVE_DISC, 49)
        if raw is None or (len(raw) >= 115 and b58(raw[83:115]) not in (SYSTEM_PROGRAM, WSOL)):
            return None
        v_base, v_quote, real_base, real_quote, supply = struct.unpack_from('<5Q', raw, 8)
        status = raw[48]
        if status > 1 or not (0 <= real_base < v_base and 0 <= real_quote < v_quote and 0 < real_base <= supply or status == 1 and supply > 0):
            return None
        return Curve('pumpfun', mint, pool, slot, fetched_at, WSOL, 6, 9, v_base, v_quote, real_base, real_quote, supply, status)
    return None


def _read_accounts(rpc, addresses, *, min_slot=None):
    options = {'encoding': 'base64', 'commitment': 'confirmed'}
    if min_slot is not None:
        options['minContextSlot'] = min_slot
    result, reason = rpc('getMultipleAccounts', [addresses, options])
    if reason:
        return None, None, reason
    context = result.get('context') if isinstance(result, dict) else None
    slot = context.get('slot') if isinstance(context, dict) else None
    values = result.get('value') if isinstance(result, dict) else None
    if type(slot) is not int or slot < (min_slot or 1) or not isinstance(values, list) or len(values) != len(addresses):
        return None, None, 'curve_rpc_malformed'
    return slot, values, None


def _mint_supply(account, curve):
    owner = account.get('owner') if isinstance(account, dict) else None
    raw = _account_bytes(account, owner, b'', 82) if isinstance(owner, str) and owner in TOKEN_PROGRAMS else None
    if raw is None or raw[44] != curve.base_decimals or raw[45] != 1:
        return None
    # The base SPL Mint is 82 bytes. A Token-2022 mint with extensions also has
    # an account type byte (Mint = 1) after padding to the token-account size.
    if len(raw) != 82 and (not owner.startswith('Tokenz') or len(raw) < 166 or raw[165] != 1):
        return None
    supply = struct.unpack_from('<Q', raw, 36)[0]
    return supply if 0 < supply <= curve.supply else None


def read_curve(rpc, mint, *, pool=None, verify_mint=False, clock=time.time):
    """At most two reads on a caller-supplied, paced Solana RPC lane."""
    addresses = [address for address in curve_addresses(mint).values() if address]
    if not addresses:
        return None, 'curve_mint_invalid'
    if pool is not None:
        if pool not in addresses:
            return None, 'curve_pool_mismatch'
        addresses = [pool]
    fetched_at = clock()
    slot, accounts, reason = _read_accounts(rpc, addresses + [mint] if verify_mint else addresses)
    if reason:
        return None, reason
    curves = [curve for address, account in zip(addresses, accounts)
              if (curve := decode_curve(mint, address, account, slot, fetched_at)) is not None]
    candidates = [curve for curve in curves if not curve.complete] or curves
    if len(candidates) != 1:
        return None, 'curve_ambiguous' if candidates else 'curve_not_found'
    curve = candidates[0]
    if verify_mint:
        supply = _mint_supply(accounts[-1], curve)
        if supply is None:
            return None, 'curve_mint_unverified'
        curve = replace(curve, supply=supply)
    if curve.venue == 'launchlab' and not curve.complete:
        _, configs, reason = _read_accounts(rpc, [curve.config], min_slot=slot)
        if reason or not is_launchlab_constant_product(configs[0]):
            return curve, reason or 'curve_type_unsupported'
        curve = replace(curve, constant_product=True)
    return curve, None


def _base58_bytes(data, max_chars):
    if not isinstance(data, str) or not 0 < len(data) <= max_chars or any(c not in B58 for c in data):
        return b''
    n = 0
    for char in data:
        n = n * 58 + B58.index(char)
    return bytes(len(data) - len(data.lstrip('1'))) + n.to_bytes((n.bit_length() + 7) // 8, 'big')


def _tx_instructions(tx, row):
    if not isinstance(tx, dict) or (tx.get('slot'), tx.get('blockTime')) != (row['slot'], row['blockTime']):
        return None
    meta, body = tx.get('meta'), tx.get('transaction')
    if not isinstance(meta, dict) or meta.get('err', False) is not None or not isinstance(body, dict):
        return None
    signatures, message = body.get('signatures'), body.get('message')
    if not isinstance(signatures, list) or not signatures or signatures[0] != row['signature'] or not isinstance(message, dict):
        return None
    top, inner = message.get('instructions'), meta.get('innerInstructions')
    if not isinstance(top, list) or not isinstance(inner, list):
        return None
    merged = list(top)
    for entry in inner:
        children = entry.get('instructions') if isinstance(entry, dict) else None
        if not isinstance(children, list):
            return None
        merged.extend(children)
    return merged


def _curve_events(tx, row, curve):
    instructions = _tx_instructions(tx, row)
    if instructions is None:
        return None
    program = LAUNCHLAB if curve.venue == 'launchlab' else PUMPFUN
    events = []
    for ix in instructions:
        if not isinstance(ix, dict) or not isinstance(ix.get('programId'), str):
            return None
        if ix['programId'] != program:
            continue
        accounts = ix.get('accounts')
        if not isinstance(accounts, list):
            return None
        if curve.pool not in accounts:
            continue
        spec = INSTRUCTIONS[program].get(_base58_bytes(ix.get('data'), 1800)[:8].hex())
        if spec is None:
            return None
        side, mint, pool, quote = spec
        if (len(accounts) <= max(mint, pool, quote or 0) or accounts[mint] != curve.mint
                or accounts[pool] != curve.pool or (quote is not None and accounts[quote] != WSOL)):
            return None
        events.append(side)
    return events


def _market_history(rpc, curve):
    options = dict(commitment='confirmed', limit=HISTORY_LIMIT, minContextSlot=curve.slot)
    rows, reason = rpc('getSignaturesForAddress', [curve.pool, options])
    if reason:
        return None, reason
    if not isinstance(rows, list) or not 0 < len(rows) <= HISTORY_LIMIT:
        return None, 'curve_history_unknown'
    seen, successful, previous_slot = set(), [], None
    for row in rows:
        if not isinstance(row, dict):
            return None, 'curve_history_unknown'
        sig, slot, at = row.get('signature'), row.get('slot'), row.get('blockTime')
        if (len(_base58_bytes(sig, 88)) != 64 or sig in seen or type(slot) is not int or slot <= 0
                or (previous_slot is not None and slot > previous_slot)
                or type(at) is not int or at <= 0 or 'err' not in row):
            return None, 'curve_history_unknown'
        seen.add(sig)
        previous_slot = slot
        if row['err'] is None:
            # Block times have whole-second precision. Within the snapshot's
            # second, the slot decides whether a transaction was still ahead.
            if slot > curve.slot and at >= int(curve.fetched_at):
                continue
            if slot > curve.slot or at > curve.fetched_at:
                return None, 'curve_history_unknown'
            successful.append(row)
    if not successful:
        return None, 'curve_creation_unknown'
    oldest = successful[-1]
    recent = [row for row in successful if row['blockTime'] >= curve.fetched_at - 300.]
    relevant = recent if oldest in recent else [*recent, oldest]
    if len(relevant) > TRANSACTION_LIMIT:
        return None, 'curve_history_limit'
    activity = dict(buys=0, sells=0)
    options = dict(commitment='confirmed', encoding='jsonParsed', maxSupportedTransactionVersion=1)
    for row in relevant:
        tx, reason = rpc('getTransaction', [row['signature'], options])
        if reason:
            return None, reason
        events = _curve_events(tx, row, curve)
        if events is None:
            return None, 'curve_activity_unknown'
        if events.count('create') != int(row is oldest):
            return None, 'curve_creation_unknown'
        if row in recent:
            for side in activity:
                activity[side] += events.count(side)
    return (oldest, activity), None


def read_market_pair(rpc, mint, *, sol_usd, clock=time.time):
    """One pair for the scanner, with bounded on-chain evidence for every gate input."""
    if type(sol_usd) not in (int, float) or not math.isfinite(sol_usd) or sol_usd <= 0:
        return None, 'curve_sol_usd_unknown'
    started = clock()

    def bounded_rpc(method, params):
        if not 0 <= clock() - started < READ_MAX_S:
            return None, 'curve_deadline'
        return rpc(method, params)

    curve, reason = read_curve(bounded_rpc, mint, verify_mint=True, clock=clock)
    if reason:
        return None, reason
    native = curve.spot_quote
    base_atoms = curve.real_base if curve.sell_target is None else curve.sell_target - curve.real_base
    if native is None or not curve.real_quote or not base_atoms:
        return None, 'curve_reserves_unknown'
    history, reason = _market_history(bounded_rpc, curve)
    if reason:
        return None, reason
    if not 0 <= clock() - started < READ_MAX_S:
        return None, 'curve_deadline'
    creation, activity = history
    depth = curve.quote_liquidity
    price = native * sol_usd
    market_cap = price * curve.supply / 10 ** curve.base_decimals
    liquidity = 2 * depth * sol_usd
    if not all(math.isfinite(v) and v > 0 for v in (price, market_cap, liquidity)):
        return None, 'curve_market_unknown'
    return dict(chainId='solana', pairAddress=curve.pool, dexId=curve.venue, baseToken=dict(address=mint),
                quoteToken=dict(address=WSOL, symbol='SOL'), priceNative=native, priceUsd=price,
                marketCap=market_cap, pairCreatedAt=creation['blockTime'] * 1000, txns=dict(m5=activity),
                liquidity=dict(base=base_atoms / 10 ** curve.base_decimals, quote=depth, usd=liquidity),
                curve_proof=dict(slot=curve.slot, fetched_at=curve.fetched_at, supply_atomic=curve.supply,
                                 real_quote_lamports=curve.real_quote, creation_signature=creation['signature'])), None


def buy_base(curve, quote_atoms, fee_atoms):
    """Base atoms out for known gross quote input and verified quote-side fees."""
    reserves = curve._pricing_reserves()
    if reserves is None or not 0 <= fee_atoms < quote_atoms:
        return None
    base, quote = reserves
    net = quote_atoms - fee_atoms
    if curve.quote_target is not None and curve.real_quote + net > curve.quote_target:
        return None
    available = curve.real_base if curve.sell_target is None else curve.sell_target - curve.real_base
    out = base * net // (quote + net)
    return out if 0 < out <= available else None


def sell_quote(curve, base_atoms):
    """Gross quote atoms out, before fee deductions. Never spends virtual liquidity."""
    reserves = curve._pricing_reserves()
    if reserves is None or base_atoms <= 0 or (curve.sell_target is not None and base_atoms > curve.real_base):
        return None
    base, quote = reserves
    out = quote * base_atoms // (base + base_atoms)
    return out if 0 < out <= curve.real_quote else None
