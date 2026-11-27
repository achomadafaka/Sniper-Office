import sqlite3

import pytest

from sniper_office.desk import cluster_funders as C, cluster_shadow as S, cluster_watch as CW, rugcheck as RC


WALLET = RC.b58(bytes([1]) * 32)
FUNDER = RC.b58(bytes([2]) * 32)
OTHER = RC.b58(bytes([3]) * 32)


def signature(name, slot, err=None):
    return dict(signature=name, slot=slot, err=err)


def transfer(source, destination, program=RC.SYSTEM_PROGRAM):
    return dict(programId=program, parsed=dict(type='transfer', info=dict(
        source=source, destination=destination, lamports=10)))


def transaction(name, slot, instructions, *, before=0, after=10):
    return dict(slot=slot, meta=dict(err=None, preBalances=[before], postBalances=[after], innerInstructions=[]),
                transaction=dict(signatures=[name], message=dict(accountKeys=[dict(pubkey=WALLET)],
                                                                 instructions=instructions)))


class RPC:
    def __init__(self, pages=(), txs=()):
        self.pages, self.txs = iter(pages), iter(txs)
        self.calls = []

    def rpc(self, method, params):
        self.calls.append((method, params))
        return next(self.pages if method == 'getSignaturesForAddress' else self.txs), None


def test_shadow_applies_scanner_top_funder_limit_and_stops_early(tmp_path, monkeypatch):
    wallets = {RC.b58(bytes([i]) * 32): 25 for i in range(5, 9)}

    def funded(net, wallet, **kwargs):
        return dict(status='resolved', funder=wallet, cache_hit=True)

    monkeypatch.setattr(C, 'trace', funded)
    opts = dict(rpc=lambda *args: None, cache_path=tmp_path / 'shadow.db', max_pages=4, max_transactions=2,
                deadline_s=20, known=frozenset())
    equal = S.assess(wallets, **opts)
    assert equal['state'] == 'pass' and equal['cache_hits'] == equal['traced'] == 4 and equal['lookups'] == 0
    wallets[next(iter(wallets))] = 26
    beyond = S.assess(wallets, **opts)
    assert beyond['state'] == 'kill' and beyond['reason'] == 'cluster_top_funder_high' and beyond['traced'] == 1


def test_finalized_positive_proof_is_cached_with_provenance(tmp_path):
    cache = tmp_path / 'shadow.db'
    tx = transaction('beginning', 11, [transfer(FUNDER, WALLET)])
    rpc = RPC([[signature('beginning', 11)]], [tx])
    first = C.trace(rpc, WALLET, cache_path=cache, clock=lambda: 123.)
    assert (first['status'], first['funder'], first['signature'], first['slot'], first['read_at']) == (
        'resolved', FUNDER, 'beginning', 11, 123.)
    assert first['rpc_calls'] == 2 and first['cache_hit'] is False
    assert all(params[1]['commitment'] == 'finalized' for _, params in rpc.calls)
    assert C.trace(RPC(), WALLET, cache_path=cache) == dict(first, rpc_calls=0, cache_hit=True)


@pytest.mark.parametrize('ambiguity', ['opaque', 'inner_unknown', 'wrong_keys', 'already_funded', 'unexplained_balance'])
def test_ambiguous_credit_is_never_cached(tmp_path, ambiguity):
    cache = tmp_path / 'shadow.db'
    tx = transaction('beginning', 11, [transfer(FUNDER, WALLET)])
    if ambiguity == 'opaque':
        tx['transaction']['message']['instructions'].append(dict(programId=OTHER, accounts=[WALLET]))
    elif ambiguity == 'inner_unknown':
        tx['meta']['innerInstructions'] = None
    elif ambiguity == 'wrong_keys':
        tx['transaction']['message']['accountKeys'] = [dict(pubkey=OTHER)]
    elif ambiguity == 'already_funded':
        tx['meta']['preBalances'] = [2]
    else:
        tx['meta']['postBalances'] = [15]
    result = C.trace(RPC([[signature('beginning', 11)]], [tx]), WALLET, cache_path=cache)
    assert result['status'] == 'unresolved' and not cache.exists()


def test_shadow_caps_lookups_before_the_wire_boundary(tmp_path):
    rpc = RPC([[signature('start', 11)]], [])
    result = S.assess({WALLET: 10, FUNDER: 10, OTHER: 10}, rpc=rpc.rpc,
                      cache_path=tmp_path / 'shadow.db', max_pages=4, max_transactions=2,
                      deadline_s=20, max_lookups=1, known=frozenset())
    assert result['lookups'] == len(rpc.calls) == 1
    assert result['errors']['cluster_rpc_budget'] >= 1 and result['state'] == 'unknown'


def test_rpc_receipt_separates_wire_calls_from_transport_cache(tmp_path, monkeypatch):
    class FakeChain:
        def __init__(self, *args):
            self.calls = 0

        def _paced_call(self, method, params, deadline, dials, **kwargs):
            self.calls += 1
            if self.calls == 1:
                dials.append(1)
            return {}, self.calls == 2, 100

    monkeypatch.setattr(CW, 'PublicChain', FakeChain)
    stats = {}
    rpc = CW.public_reader(tmp_path / 'book.db', budget=2, stats=stats)
    assert [rpc('getTransaction', [WALLET]) for _ in range(3)] == [({}, None), ({}, None), (None, 'cluster_rpc_budget')]
    assert stats == dict(wire_calls=1, rpc_cache_hits=1)


def test_unknown_first_transaction_stops_without_trying_later_credit(tmp_path):
    cache = tmp_path / 'shadow.db'
    unparsed = transaction('earliest', 11, [dict(programId=OTHER, data='opaque')], before=2, after=2)
    credit = transaction('later', 12, [transfer(FUNDER, WALLET)])
    rpc = RPC([[signature('later', 12), signature('earliest', 11)]], [unparsed, credit])
    result = C.trace(rpc, WALLET, cache_path=cache)
    assert result['status'] == 'unresolved' and result['funder'] is None and result['rpc_calls'] == 2
    retry = RPC([[signature('later', 12)]], [credit])
    assert C.trace(retry, WALLET, cache_path=cache)['status'] == 'resolved'
    with sqlite3.connect(cache) as db:
        assert db.execute('SELECT count(*) FROM resolved_funders_v2').fetchone() == (1,)


def test_only_proven_failed_or_no_effect_history_can_be_skipped(tmp_path):
    cache = tmp_path / 'shadow.db'
    zero = transaction('no-effect', 12, [transfer(FUNDER, OTHER)], before=0, after=0)
    credit = transaction('credit', 13, [transfer(FUNDER, WALLET)])
    signatures = [signature('credit', 13), signature('no-effect', 12), signature('failed', 11, {'err': 'failed'})]
    rpc = RPC([signatures], [zero, credit])
    result = C.trace(rpc, WALLET, cache_path=cache)
    assert result['status'] == 'resolved' and result['signature'] == 'credit' and result['rpc_calls'] == 3
    assert [p[0] for m, p in rpc.calls if m == 'getTransaction'] == ['no-effect', 'credit']


def test_full_unterminated_history_ends_at_four_pages(tmp_path):
    pages = [[signature(f'{page}-{i}', 5000 - page * 1000 - i) for i in range(1000)] for page in range(4)]
    rpc = RPC(pages)
    result = C.trace(rpc, WALLET, cache_path=tmp_path / 'shadow.db')
    assert (result['status'], result['reason'], result['rpc_calls']) == ('unresolved', 'depth_cap', 4)
    assert [params[1].get('before') for _, params in rpc.calls] == [None, '0-999', '1-999', '2-999']


def test_first_reader_handles_a_cache_file_created_before_its_table(tmp_path):
    cache = tmp_path / 'shadow.db'
    cache.touch()
    tx = transaction('beginning', 11, [transfer(FUNDER, WALLET)])
    result = C.trace(RPC([[signature('beginning', 11)]], [tx]), WALLET, cache_path=cache)
    assert result['status'] == 'resolved' and result['rpc_calls'] == 2


def test_a_trace_never_reads_a_third_transaction_even_when_first_two_have_no_effect(tmp_path):
    rows = [signature('later', 13), signature('second', 12), signature('first', 11)]
    first = transaction('first', 11, [transfer(FUNDER, OTHER)], before=0, after=0)
    second = transaction('second', 12, [transfer(FUNDER, OTHER)], before=0, after=0)
    rpc = RPC([rows], [first, second])
    result = C.trace(rpc, WALLET, cache_path=tmp_path / 'shadow.db')
    assert (result['status'], result['reason'], result['rpc_calls']) == ('unresolved', 'transaction_cap', 3)
