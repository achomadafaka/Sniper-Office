import base64
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import struct

import pytest

from sniper_office.desk import feed as F, j7, launchpad_curve as C, onchain


CAPTURES = json.loads((Path(__file__).parent / 'fixtures' / 'launchpad_curves.json').read_bytes())


def _curve(venue):
    f = CAPTURES[venue]
    return C.decode_curve(f['mint'], f['pool'], f['account'], f['slot'], 100., config_account=f.get('config'))


def _edit_account(account, offset, value):
    raw = bytearray(base64.b64decode(account['data'][0]))
    if isinstance(value, int):
        value = struct.pack('<Q', value)
    raw[offset:offset + len(value)] = value
    return dict(account, data=[base64.b64encode(raw).decode(), 'base64'])


@pytest.mark.parametrize(('venue', 'offset', 'value'), [
    ('launchlab', 17, b'\x03'),
    ('launchlab', 18, b'\x13'),
    ('launchlab', 19, b'\x08'),
    ('launchlab', 21, 732_499_999_999_999),  # supply below sell target
    ('launchlab', 29, 60_793_084_452_211),   # sell target below sold amount
    ('launchlab', 37, 60_793_084_452_212),   # virtual base equals sold amount
    ('launchlab', 45, 0),
    ('launchlab', 69, 12_657_575_936),       # quote target below real quote
    ('launchlab', 205, bytes(32)),
    ('launchlab', 237, bytes(32)),
    ('pumpfun', 48, b'\x02'),
    ('pumpfun', 83, bytes([1]) * 32),
    ('pumpfun', 24, 445_920_245_263_347),    # real base equals virtual base
    ('pumpfun', 32, 72_187_799_521),        # real quote equals virtual quote
])
def test_invalid_account_field_cannot_decode_into_a_curve(venue, offset, value):
    f = CAPTURES[venue]
    account = _edit_account(f['account'], offset, value)
    assert C.decode_curve(f['mint'], f['pool'], account, f['slot'], 100.) is None


@pytest.mark.parametrize('venue', CAPTURES)
def test_live_curve_is_bound_to_its_exact_address_and_program(venue):
    f = CAPTURES[venue]
    curve = _curve(venue)
    assert C.curve_addresses(f['mint'])[venue] == f['pool']
    assert curve and curve.venue == venue and curve.pool == f['pool']
    assert (curve.slot, curve.fetched_at, curve.quote_mint) == (f['slot'], 100., onchain.WSOL)
    assert not C.decode_curve(f['mint'], onchain.WSOL, f['account'], f['slot'], 100.)
    assert not C.decode_curve(f['mint'], f['pool'], dict(f['account'], owner=onchain.WSOL), f['slot'], 100.)


def test_rice_launchlab_trade_reconstructs_exact_filled_size():
    c = _curve('launchlab')
    fixture = CAPTURES['launchlab']
    event = base64.b64decode(fixture['trade']['event_b64'])
    assert onchain.b58(event[8:40]) == c.pool
    total, v_base, v_quote, base_before, quote_before, _, _, gross, filled, *fees = struct.unpack_from('<13Q', event, 40)
    assert (total, v_base, v_quote) == (c.sell_target, c.virtual_base, c.virtual_quote)
    before = replace(c, real_base=base_before, real_quote=quote_before, slot=fixture['trade']['slot'])
    assert C.is_launchlab_constant_product(fixture['config'])
    assert before.spot_quote == pytest.approx(0.0000009551407234231014)
    assert before.progress == pytest.approx(quote_before / before.quote_target)
    assert C.buy_base(before, gross, sum(fees)) == filled


def test_pump_trade_reconstructs_exact_filled_size_and_distinguishes_quote_depth():
    c = _curve('pumpfun')
    trade = CAPTURES['pumpfun']['trade']
    raw = base64.b64decode(trade['event_b64'])
    assert onchain.b58(raw[8:40]) == c.mint
    amount, filled, is_buy = struct.unpack_from('<QQB', raw, 40)
    _, v_quote, v_base, real_quote, real_base = struct.unpack_from('<5Q', raw, 89)
    assert is_buy == 1
    before = replace(c, virtual_base=v_base + filled, virtual_quote=v_quote - amount,
                     real_base=real_base + filled, real_quote=real_quote - amount, slot=trade['slot'])
    assert before.spot_quote == pytest.approx(0.00000017393849743695543)
    assert before.quote_liquidity == pytest.approx((real_quote - amount) / 1e9)
    assert before.progress is None
    assert C.buy_base(before, amount, 0) == filled


@pytest.mark.parametrize('venue,offset,completed', [('launchlab', 17, 2), ('pumpfun', 48, 1)])
def test_completed_curve_has_no_active_price_or_size_quote(venue, offset, completed):
    f = CAPTURES[venue]
    data = bytearray(base64.b64decode(f['account']['data'][0]))
    data[offset] = completed
    c = C.decode_curve(f['mint'], f['pool'], dict(f['account'], data=[base64.b64encode(data).decode(), 'base64']), f['slot'], 100.)
    assert c.complete and c.spot_quote is None
    assert c.migrated is (True if venue == 'launchlab' else None)
    assert C.buy_base(c, 1_000_000, 0) is None
    assert C.sell_quote(c, 1_000_000) is None


def test_quotes_fail_closed_when_real_reserves_or_quote_target_are_exhausted():
    launchlab = _curve('launchlab')
    pump = _curve('pumpfun')
    assert C.buy_base(launchlab, launchlab.quote_target - launchlab.real_quote + 1, 0) is None
    assert C.buy_base(replace(pump, real_base=10), 100_000_000, 0) is None
    assert C.sell_quote(replace(pump, real_quote=1), 1_000_000) is None
    assert C.sell_quote(pump, 1_000_000_000) == 161_884


def test_reads_only_the_pinned_curve_and_binds_its_config_at_or_after_the_curve_slot():
    f = CAPTURES['launchlab']
    calls = []

    def rpc(method, params):
        calls.append((method, params))
        if params[0] == [f['pool']]:
            return {'context': {'slot': f['slot']}, 'value': [f['account']]}, None
        return {'context': {'slot': f['config_slot']}, 'value': [f['config']]}, None

    curve, reason = C.read_curve(rpc, f['mint'], pool=f['pool'], clock=lambda: 100.)
    assert reason is None and curve.spot_quote is not None
    assert calls == [
        ('getMultipleAccounts', [[f['pool']], {'encoding': 'base64', 'commitment': 'confirmed'}]),
        ('getMultipleAccounts', [[curve.config], {'encoding': 'base64', 'commitment': 'confirmed', 'minContextSlot': f['slot']}]),
    ]


def test_unavailable_provider_and_unrelated_pinned_pool_do_not_become_market_data():
    f = CAPTURES['pumpfun']
    calls = []

    def unavailable(m, p):
        calls.append(m)
        return None, 'quota_suspected'

    assert C.read_curve(unavailable, f['mint'], pool=onchain.WSOL) == (None, 'curve_pool_mismatch')
    assert calls == []
    assert C.read_curve(unavailable, f['mint'], pool=f['pool']) == (None, 'quota_suspected')
    assert calls == ['getMultipleAccounts']


class MarketRPC:
    """Recorded reserve accounts with controlled mint and transaction replies."""

    now = 1_000.
    legacy_token = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
    instructions = {
        'launchlab': (
            ('afaf6d1f0d989bed', 6, 5, 7),
            ('faea0d7bd59c13ec', 9, 4, 10),
            ('9527de9bd37c981a', 9, 4, 10),
        ),
        'pumpfun': (
            ('181ec828051c0777', 0, 2, None),
            ('66063d1201daebea', 2, 3, None),
            ('33e685a4017f83ad', 2, 3, None),
        ),
    }

    def __init__(self, venue='pumpfun', *, real_quote_atoms=None):
        self.f = CAPTURES[venue]
        self.program = self.f['account']['owner']
        self.mint, self.pool, self.slot = (self.f[k] for k in ('mint', 'pool', 'slot'))
        self.account = self.f['account']
        if real_quote_atoms is not None:
            data = bytearray(base64.b64decode(self.account['data'][0]))
            struct.pack_into('<Q', data, 61 if venue == 'launchlab' else 32, real_quote_atoms)
            self.account = dict(self.account, data=[base64.b64encode(data).decode(), 'base64'])
        mint_raw = bytearray(82)
        struct.pack_into('<QBB', mint_raw, 36, 990_000_000_000_000, 6, 1)
        self.mint_account = dict(owner=self.legacy_token,
                                 data=[base64.b64encode(mint_raw).decode(), 'base64'])
        self.history, self.txs, self.methods = [], {}, []
        for i, (at, spec) in enumerate(zip((600, 970, 980), self.instructions[venue]), 1):
            sig = onchain.b58(bytes([i]) * 64)
            row = dict(signature=sig, slot=self.slot - 4 + i, blockTime=at, err=None)
            ix = self.instruction(spec)
            self.history.insert(0, row)
            self.txs[sig] = dict(slot=row['slot'], blockTime=at,
                                 meta=dict(err=None, innerInstructions=[dict(index=0, instructions=[ix])] if i == 3 else []),
                                 transaction=dict(signatures=[sig], message=dict(instructions=[
                                     dict(programId=C.SYSTEM_PROGRAM) if i == 3 else ix])))

    def instruction(self, spec):
        disc, mint, pool, quote = spec
        addresses = [C.SYSTEM_PROGRAM] * (max(mint, pool, quote or 0) + 1)
        addresses[mint], addresses[pool] = self.mint, self.pool
        if quote is not None:
            addresses[quote] = C.WSOL
        return dict(programId=self.program, accounts=addresses, data=onchain.b58(bytes.fromhex(disc) + bytes(16)))

    def __call__(self, method, params):
        self.methods.append(method)
        if method == 'getMultipleAccounts':
            if self.f.get('config') and params[0] == [_curve('launchlab').config]:
                return dict(context=dict(slot=self.f['config_slot']), value=[self.f['config']]), None
            accounts = {self.mint: self.mint_account, self.pool: self.account}
            return dict(context=dict(slot=self.slot), value=[accounts.get(k) for k in params[0]]), None
        if method == 'getSignaturesForAddress' and params[0] == self.pool:
            return self.history, None
        if method == 'getTransaction':
            return self.txs.get(params[0]), None
        raise AssertionError(method)


@pytest.mark.parametrize(('venue', 'depth', 'market_cap'), [
    ('launchlab', 12.657575937, 21758.922997511523),
    ('pumpfun', 42.187799521, 16026.61513688075),
])
def test_market_pair_uses_verified_creation_swaps_real_depth_and_mint_supply(venue, depth, market_cap):
    rpc = MarketRPC(venue)
    pair, why = C.read_market_pair(rpc, rpc.mint, sol_usd=100., clock=lambda: rpc.now)
    assert why is None
    assert pair['pairAddress'] == rpc.pool
    assert pair['pairCreatedAt'] == 600_000
    assert pair['txns'] == {'m5': {'buys': 1, 'sells': 1}}
    assert pair['liquidity']['quote'] == pytest.approx(depth)
    assert pair['liquidity']['usd'] == pytest.approx(200 * depth)
    assert pair['marketCap'] == pytest.approx(market_cap)


@pytest.mark.parametrize('broken', [
    'mint_owner', 'mint_supply', 'curve_owner', 'complete', 'creation', 'missing_recent', 'unknown_side', 'newer_slot',
])
def test_missing_or_unbound_market_evidence_cannot_supply_a_pair(broken):
    rpc = MarketRPC()
    recent, oldest = rpc.history[0]['signature'], rpc.history[-1]['signature']
    if broken == 'mint_owner':
        rpc.mint_account['owner'] = rpc.program
    elif broken == 'mint_supply':
        rpc.mint_account = None
    elif broken == 'curve_owner':
        rpc.account = dict(rpc.account, owner=rpc.legacy_token)
    elif broken == 'complete':
        raw = bytearray(base64.b64decode(rpc.account['data'][0]))
        raw[48] = 1
        rpc.account = dict(rpc.account, data=[base64.b64encode(raw).decode(), 'base64'])
    elif broken == 'creation':
        rpc.txs[oldest]['transaction']['message']['instructions'][0]['accounts'][2] = C.WSOL
    elif broken == 'missing_recent':
        del rpc.txs[recent]
    elif broken == 'unknown_side':
        rpc.txs[recent]['meta']['innerInstructions'][0]['instructions'][0]['data'] = '11111111'
    elif broken == 'newer_slot':
        rpc.history[0]['slot'] = rpc.slot + 1
        rpc.txs[recent]['slot'] = rpc.slot + 1
    pair, why = C.read_market_pair(rpc, rpc.mint, sol_usd=100., clock=lambda: rpc.now)
    assert pair is None and why


def test_newer_slot_in_same_second_does_not_enter_the_snapshot_activity():
    rpc = MarketRPC()
    rpc.now = 1000.7
    rpc.history.insert(0, dict(signature=onchain.b58(bytes([4]) * 64), slot=rpc.slot + 1,
                               blockTime=1000, err=None))
    pair, reason = C.read_market_pair(rpc, rpc.mint, sol_usd=100., clock=lambda: rpc.now)
    assert reason is None
    assert pair['txns']['m5'] == {'buys': 1, 'sells': 1}


@pytest.mark.parametrize(('offset', 'value'), [(44, b'\x07'), (45, b'\0'), (36, 1_000_000_000_000_001)])
def test_market_requires_the_exact_initialized_mint_and_bounded_supply(offset, value):
    rpc = MarketRPC()
    rpc.mint_account = _edit_account(rpc.mint_account, offset, value)
    assert C.read_curve(rpc, rpc.mint, verify_mint=True) == (None, 'curve_mint_unverified')


def test_market_rejects_a_token_2022_account_disguised_as_a_mint():
    rpc = MarketRPC()
    rpc.mint_account['owner'] = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
    rpc.mint_account = _edit_account(rpc.mint_account, 82, bytes(83) + b'\x02')
    assert C.read_curve(rpc, rpc.mint, verify_mint=True) == (None, 'curve_mint_unverified')


def test_launchlab_market_requires_verified_constant_product_config():
    rpc = MarketRPC('launchlab')
    rpc.f = dict(rpc.f, config=_edit_account(rpc.f['config'], 16, b'\x01'))
    curve, reason = C.read_curve(rpc, rpc.mint, verify_mint=True)
    assert reason == 'curve_type_unsupported' and curve.spot_quote is None


def test_discovery_never_chooses_between_two_active_curves():
    f = CAPTURES['pumpfun']
    launchlab = CAPTURES['launchlab']
    addresses = C.curve_addresses(f['mint'])
    accounts = {
        addresses['launchlab']: _edit_account(launchlab['account'], 205, C._decode(f['mint'])),
        addresses['pumpfun']: f['account'],
        _curve('launchlab').config: launchlab['config'],
    }

    def rpc(_method, params):
        return dict(context=dict(slot=f['slot']), value=[accounts[key] for key in params[0]]), None

    assert C.read_curve(rpc, f['mint']) == (None, 'curve_ambiguous')


@pytest.mark.parametrize('field', ['slot', 'blockTime', 'signature', 'meta_error', 'mint', 'pool', 'quote'])
def test_market_refuses_a_transaction_that_does_not_match_its_history_and_pool(field):
    rpc = MarketRPC('launchlab')
    newest = rpc.history[0]
    tx = rpc.txs[newest['signature']]
    accounts = tx['meta']['innerInstructions'][0]['instructions'][0]['accounts']
    if field in ('slot', 'blockTime'):
        tx[field] -= 1
    elif field == 'signature':
        tx['transaction']['signatures'] = [rpc.history[-1]['signature'], newest['signature']]
    elif field == 'meta_error':
        tx['meta']['err'] = {'InstructionError': [0, 'Custom']}
    elif field == 'mint':
        accounts[9] = C.SYSTEM_PROGRAM
    elif field == 'pool':
        accounts[4], accounts[8] = accounts[8], accounts[4]
    else:
        accounts[10] = C.SYSTEM_PROGRAM
    assert C.read_market_pair(rpc, rpc.mint, sol_usd=100., clock=lambda: rpc.now) == (None, 'curve_activity_unknown')


@pytest.mark.parametrize(('case', 'reason'), [
    ('order', 'curve_history_unknown'),
    ('duplicate', 'curve_history_unknown'),
    ('tx_limit', 'curve_history_limit'),
])
def test_market_rejects_inconsistent_or_over_budget_history_before_looking_up_transactions(case, reason):
    rpc = MarketRPC()
    if case == 'order':
        rpc.history[:2] = rpc.history[1::-1]
    elif case == 'duplicate':
        rpc.history.insert(1, dict(rpc.history[0]))
    else:
        rpc.history[:0] = [dict(rpc.history[0], signature=onchain.b58(bytes([i]) * 64)) for i in range(4, 12)]
    assert C.read_market_pair(rpc, rpc.mint, sol_usd=100., clock=lambda: rpc.now) == (None, reason)
    assert 'getTransaction' not in rpc.methods


def test_market_stops_scheduling_rpc_when_the_deadline_is_reached():
    rpc = MarketRPC()

    def slow_rpc(method, params):
        reply = rpc(method, params)
        rpc.now += C.READ_MAX_S
        return reply

    assert C.read_market_pair(slow_rpc, rpc.mint, sol_usd=100., clock=lambda: rpc.now) == (None, 'curve_deadline')
    assert rpc.methods == ['getMultipleAccounts']


class DiscoveryWire:
    rpc_url = 'https://rpc.example.test'
    stable = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
    other_pool = onchain.b58(bytes([9]) * 32)

    def __init__(self, rpc):
        self.rpc = rpc
        self.dex_depth, self.quota_stop = None, False
        self.on_curve_read = lambda: None
        self.sol_ref_fields = {}

    def __call__(self, url, body=None):
        if url == self.rpc_url:
            method, params = body['method'], body['params']
            if method == 'getAccountInfo':
                data = dict(parsed=dict(info=dict(supply='990000000000000', decimals=6)))
                return 200, dict(result=dict(value=dict(owner=self.rpc.legacy_token, data=data))), None
            if method == 'getTokenLargestAccounts':
                return 200, dict(result=dict(value=[dict(address=self.other_pool, amount='1000000')])), None
            if method == 'getMultipleAccounts' and params[1]['encoding'] == 'jsonParsed':
                return 200, dict(result=dict(value=[dict(data=dict(parsed=dict(info=dict(owner=self.rpc.pool))))])), None
            if self.quota_stop:
                self.rpc.methods.append(method)
                return 429, None, 60.
            result, reason = self.rpc(method, params)
            if method == 'getTransaction':
                self.on_curve_read()
            assert reason is None
            return 200, dict(result=result), None
        if url.endswith('/' + C.WSOL):
            pair = dict(chainId='solana', baseToken=dict(address=C.WSOL), quoteToken=dict(address=self.stable),
                        pairAddress=self.other_pool, priceUsd='100', liquidity=dict(usd=100_000.))
            pair.update(self.sol_ref_fields)
            return 200, dict(pairs=[pair]), None
        if url.endswith('/' + self.rpc.mint):
            return 200, dict(pairs=[] if self.dex_depth is None else [self.dex_pair()]), None
        if 'outputMint=' + self.rpc.mint in url:
            return 200, dict(outAmount='5000'), None
        if 'inputMint=' + self.rpc.mint in url:
            return 200, dict(outAmount='99000000'), None
        return 404, None, None

    def dex_pair(self):
        return dict(chainId='solana', baseToken=dict(address=self.rpc.mint), quoteToken=dict(address=C.WSOL),
                    pairAddress=self.other_pool, dexId='raydium', priceUsd='0.00001', marketCap=10_000.,
                    liquidity=dict(quote=self.dex_depth, usd=100 * self.dex_depth),
                    txns=dict(m5=dict(buys=2, sells=1)), pairCreatedAt=900_000)


def _feed(tmp_path, rpc, *, signal='fresh'):
    wire = DiscoveryWire(rpc)
    cfg = dict(desk_db=str(tmp_path / 'desk.db'), min_interval_s=dict(rpc=0., dexscreener=0., jupiter=0.))
    collector = F.Feed(cfg, fetch=wire, clock=lambda: rpc.now, sleep=lambda _: None)
    collector.net = F.Net(wire, collector.clock, lambda _: None, cfg['min_interval_s'], wire.rpc_url)
    if signal != 'missing':
        path = tmp_path / 'j7.db'
        with sqlite3.connect(path) as db:
            db.executescript(j7.SCHEMA)
            tier = 'unlisted' if signal == 'unfollowed' else 'armed'
            mint = wire.other_pool if signal == 'other_mint' else rpc.mint
            now = rpc.now
            signal_ticket = dict(evidence=dict(trader=dict(tier=tier)))
            db.execute("""INSERT INTO desk_tickets(ticket_id,network_id,mint,stage,verdict,reason,ts,inputs_json)
                        VALUES('ticket','solana',?,'hard_filter','PASS','j7_signal','now',?)""",
                       (mint, json.dumps(signal_ticket)))
            db.execute("""INSERT INTO j7_signals(signal_id,kind,trader_id,chain,token,side,recv_at,ticket_id,watch_until)
                        VALUES('signal','trade','trader','solana',?,?,?,'ticket',?)""",
                       (mint, 'sell' if signal == 'sell' else 'buy', now + 1 if signal == 'future' else now - 5,
                        now if signal == 'expired' else now + 5))
    return collector, wire


@pytest.mark.parametrize('dex_depth', [None, 2.])
def test_discovery_uses_verified_curve_after_a_missing_or_tiny_dex_pair(tmp_path, dex_depth):
    rpc = MarketRPC()
    collector, wire = _feed(tmp_path, rpc)
    wire.dex_depth = dex_depth
    row = collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now)
    assert (row['pool'], row['verdict']) == (rpc.pool, 'PASS')
    evidence = json.loads(row['inputs_json'])['evidence']
    assert evidence['market']['source'] == 'onchain:curve'
    assert evidence['market']['curve_proof']['slot'] == rpc.slot
    assert evidence['checks']['market_data']['source'] == 'onchain:curve'
    assert evidence['checks']['sell_probe']['source'] == 'jupiter:quote'


def test_virtual_reserves_cannot_clear_the_existing_liquidity_floor(tmp_path):
    rpc = MarketRPC(real_quote_atoms=2_000_000_000)
    collector, _ = _feed(tmp_path, rpc)
    row = collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now)
    assert (row['pool'], row['verdict'], row['reason']) == (rpc.pool, 'SKIP', 'kill:liquidity:liq_min')
    check = json.loads(row['inputs_json'])['evidence']['checks']['liquidity']
    assert check['quote_sol'] == 2.


@pytest.mark.parametrize('signal', ['missing', 'unfollowed', 'other_mint', 'sell', 'future', 'expired'])
def test_discovery_without_a_fresh_followed_exact_mint_buy_never_calls_curve_rpc(tmp_path, signal):
    rpc = MarketRPC()
    collector, _ = _feed(tmp_path, rpc, signal=signal)
    assert collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now) is None
    assert rpc.methods == []


def test_discovery_drops_curve_when_j7_watch_expires_during_the_read(tmp_path):
    rpc = MarketRPC()
    collector, wire = _feed(tmp_path, rpc)
    wire.on_curve_read = lambda: setattr(rpc, 'now', 1005.)
    assert collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now) is None
    assert 'getTransaction' in rpc.methods


@pytest.mark.parametrize('field', ['baseToken', 'liquidity'])
def test_discovery_rejects_a_malformed_sol_usd_reference(tmp_path, field):
    rpc = MarketRPC()
    collector, wire = _feed(tmp_path, rpc)
    wire.sol_ref_fields = {field: 'malformed'}
    assert collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now) is None
    assert rpc.methods == []


def test_discovery_rpc_429_honors_backoff_and_keeps_the_original_tiny_pair(tmp_path):
    rpc = MarketRPC()
    collector, wire = _feed(tmp_path, rpc)
    wire.dex_depth, wire.quota_stop = 2., True
    for _ in range(2):
        row = collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now)
        assert (row['pool'], row['verdict'], row['reason']) == (wire.other_pool, 'SKIP', 'kill:liquidity:liq_min')
    assert rpc.methods == ['getMultipleAccounts']


@pytest.mark.parametrize('supplied', [False, True])
def test_discovery_leaves_a_healthy_dex_pair_or_a_supplied_exact_pair_alone(tmp_path, supplied):
    rpc = MarketRPC()
    collector, wire = _feed(tmp_path, rpc)
    wire.dex_depth = 2. if supplied else 40.
    row = collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now,
                             pair=wire.dex_pair() if supplied else None)
    assert row['pool'] == wire.other_pool
    assert rpc.methods == []


def test_generic_filler_defers_when_only_an_unpinned_pair_is_priced(tmp_path):
    from test_filler import Rig

    rpc = MarketRPC()
    collector, wire = _feed(tmp_path, rpc)
    ticket = collector.evaluate(rpc.mint, 'geckoterminal:new_pools', dict(fetched_at=rpc.now), rpc.now)
    assert (ticket['verdict'], ticket['pool']) == ('PASS', rpc.pool)
    filler_dir = tmp_path / 'filler'
    filler_dir.mkdir()
    rig = Rig(filler_dir)
    rig.request()
    with sqlite3.connect(rig.cfg['office_db']) as db:
        db.execute('UPDATE desk_paper_requests SET ticket_id=?, mint=?, pool=?',
                   (ticket['ticket_id'], ticket['mint'], ticket['pool']))
    rig.market.mint, rig.market.pool = rpc.mint, wire.other_pool
    assert rig.tick()['results'] == ['deferred:no_matching_pair']
    assert rig.q('SELECT order_id FROM orders') == []
