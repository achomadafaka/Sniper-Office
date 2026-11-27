from collections import Counter

import pytest

from sniper_office.desk import rugcheck as RC


OWNERS = {RC.b58(bytes([i]) * 32): 100 for i in range(1, 5)}
FIRST = [dict(signature='first', err=None)]
FULL = [dict(signature=f'signature-{i}', err=None) for i in range(1000)]


class TraceRPC:
    def __init__(self, pages, transaction=None, failed_method=None):
        self.pages = iter(pages)
        self.transaction = transaction
        self.failed_method = failed_method
        self.calls = Counter()

    def rpc(self, method, params):
        self.calls[method] += 1
        if method == self.failed_method:
            return None, 'rpc_error'
        if method == 'getSignaturesForAddress':
            return next(self.pages), None
        assert method == 'getTransaction' and params[0] == 'first'
        return self.transaction, None


@pytest.mark.parametrize(('pages', 'transaction', 'reason', 'calls'), [
    ([FULL, FULL] * 4, None, 'depth_cap', {'getSignaturesForAddress': 8}),
    ([[]] * 4, None, 'history_empty', {'getSignaturesForAddress': 4}),
    ([[dict(signature='first', err={'failed': True})]] * 4, None, 'first_tx_failed',
     {'getSignaturesForAddress': 4}),
    ([FIRST] * 4, None, 'first_tx_unproven', {'getSignaturesForAddress': 4, 'getTransaction': 4}),
    ([FIRST] * 4, dict(meta=dict(err=None), transaction=dict(message=dict(instructions=[]))),
     'first_tx_funding_unproven', {'getSignaturesForAddress': 4, 'getTransaction': 4}),
])
def test_cluster_reports_unresolved_reasons_without_extra_reads(pages, transaction, reason, calls):
    rpc = TraceRPC(pages, transaction)
    result = RC.cluster_check(rpc, lambda: 100, OWNERS, dict(cluster_workers=1, cluster_deadline_s=12))
    assert (result['status'], result['reason'], result['resolved']) == ('unknown', 'cluster_unknown_unresolved', 0)
    assert result['trace_unresolved_reasons'] == {reason: 4}
    assert rpc.calls == calls


@pytest.mark.parametrize(('method', 'pages', 'transaction', 'reason', 'calls'), [
    ('getSignaturesForAddress', [], None, 'history_rpc_unavailable', {'getSignaturesForAddress': 1}),
    ('getTransaction', [FIRST], None, 'first_tx_rpc_unavailable',
     {'getSignaturesForAddress': 1, 'getTransaction': 1}),
    (None, [FIRST], dict(meta=dict(err=None)), 'first_tx_unparseable',
     {'getSignaturesForAddress': 1, 'getTransaction': 1}),
])
def test_cluster_trace_error_keeps_distinct_reason(method, pages, transaction, reason, calls):
    rpc = TraceRPC(pages, transaction, failed_method=method)
    result = RC.cluster_check(rpc, lambda: 100, OWNERS, dict(cluster_workers=1, cluster_deadline_s=12))
    assert (result['status'], result['reason'], result['resolved']) == ('unknown', 'cluster_unknown_trace_error', 0)
    assert result['trace_unresolved_reasons'] == {reason: 1}
    assert rpc.calls == calls
