from threading import Event
import time
from types import SimpleNamespace

import pytest

from sniper_office.desk import market, watch
from sniper_office.services import omo_runtime


def address(n):
    return f'0x{n:040x}'


def test_exact_snapshot_batches_at_30_and_rejects_wrong_base_token():
    keys = [('base', address(n), address(n + 100)) for n in range(1, 32)]
    rows = {pool: dict(chainId=chain, pairAddress=pool, baseToken=dict(address=mint))
            for chain, mint, pool in keys}
    rows[keys[0][2]]['baseToken']['address'] = address(1000)
    calls = []

    def get(url):
        pools = url.rsplit('/', 1)[1].split(',')
        calls.append(pools)
        return {'pairs': [rows[pool] for pool in pools]}, None

    snapshots = getattr(market, 'read_pairs', lambda *a, **k: {})(keys, get=get, clock=lambda: 42)

    assert [len(batch) for batch in calls] == [30, 1]
    assert keys[0] not in snapshots
    assert snapshots[keys[-1]][0]['pair'] == keys[-1][2]
    assert snapshots[keys[-1]][1] == 42


def test_required_provider_work_runs_concurrently_with_one_deadline():
    runner = getattr(omo_runtime, 'EvidencePrefetch', None)
    assert runner is not None
    worker = runner(time.time)
    started = {source: Event() for source in ('dex', 'fomo', 'tape', 'web')}
    release = Event()

    def read(source):
        started[source].set()
        release.wait(2)
        return source

    try:
        jobs = [worker.submit(source, 'fixture', lambda s=source: read(s), required=True)
                for source in started]
        assert all(event.wait(0.5) for event in started.values())
        deadline = time.monotonic() + 0.05
        assert worker.finish(jobs, deadline) == [None] * 4
        assert time.monotonic() - deadline < 0.2
    finally:
        release.set()
        worker.stop()


def test_new_trigger_overtakes_background_work_in_same_lane():
    runner = getattr(omo_runtime, 'EvidencePrefetch', None)
    assert runner is not None
    worker = runner(time.time)
    running, release = Event(), Event()
    reads = []

    def active_read():
        running.set()
        release.wait(2)

    try:
        worker.submit('fomo', 'active', active_read)
        assert running.wait(1)
        optional = worker.submit('fomo', 'old', lambda: reads.append('old'))
        required = worker.submit('fomo', 'new', lambda: reads.append('new'), required=True)
        release.set()
        worker.finish([optional, required], time.monotonic() + 1)
        assert reads == ['new', 'old']
    finally:
        release.set()
        worker.stop()


@pytest.mark.parametrize('problem', ['chain', 'mint', 'pool', 'stale'])
def test_watch_sheet_rejects_unbound_or_stale_observation(tmp_path, monkeypatch, problem):
    mint, pool, now = address(1), address(2), 1100
    chain = 'base' if problem == 'chain' else 'solana'
    snap = {'pair': address(3) if problem == 'pool' else pool,
            'reserves': {'base_token': address(3) if problem == 'mint' else mint}}
    snapshot_at = now - 46 if problem == 'stale' else now - 1
    seat = SimpleNamespace(cfg={'office_db': str(tmp_path / 'office.db')})

    def unexpected(*args, **kwargs):
        pytest.fail('invalid evidence must be refused before a provider call')

    monkeypatch.setattr(watch.CW, 'j7_order_evidence', unexpected)
    monkeypatch.setattr(watch, '_solana_watch_checks', unexpected)
    assert watch.sheet(seat, 'solana', mint, now, pool=pool, fomo=None,
                       observation=(chain, snap, snapshot_at)) == {
                           'state': 'unknown', 'reason': 'watch_snapshot_unbound_or_stale'}
