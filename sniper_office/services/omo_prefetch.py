"""Bounded host-local evidence cache and one worker lane per provider."""
from collections import OrderedDict
from concurrent.futures import Future, wait
import logging
from threading import Condition, Event, Lock, Thread
import time

from ..desk import chains as CH

LOG = logging.getLogger(__name__)
FRESH_S = dict(dex=45, sheet=45, fomo=60, tape=60, web=120, research=60, shortlist=240)
WAIT_S = 12
MAX_PENDING = 64
MAX_CACHE = 256


def identity(chain, mint, pool=None):
    def canonical(address):
        if address is None:
            return None
        if move := CH.MOVE_TYPE.fullmatch(address):
            return f'0x{int(move[1], 16):x}{move[2]}'
        return address.lower() if address[:2].lower() == '0x' else address

    return chain, canonical(mint), canonical(pool)


class EvidencePrefetch:
    def __init__(self, clock):
        self.clock = clock
        self.closed = Event()
        self.cv = Condition()
        self.lanes = {}
        self.cache_lock = Lock()
        self.cache = OrderedDict()

    def put(self, source, key, value, at):
        with self.cache_lock:
            ident = source, key
            if (old := self.cache.get(ident)) is None or old[0] <= at:
                self.cache[ident] = at, value
                self.cache.move_to_end(ident)
                if len(self.cache) > MAX_CACHE:
                    self.cache.popitem(last=False)

    def get(self, source, key):
        with self.cache_lock:
            hit = self.cache.get((source, key))
        if hit is not None and 0 <= (age := self.clock() - hit[0]) < FRESH_S[source]:
            return hit[1], round(age, 1)
        return None, None

    def submit(self, source, key, read, *, required=False, deadline=None):
        with self.cv:
            if self.closed.is_set():
                return None
            if source not in self.lanes:
                self.lanes[source] = {}, None
                Thread(target=self._run, args=(source,), name=f'omo-evidence-{source}', daemon=True).start()
            queue, active = self.lanes[source]
            if active is not None and active[0] == key:
                return active[1]
            if key in queue:
                priority, queued_read, job, expires = queue[key]
                queue[key] = ((True, read, job, deadline or float('inf')) if required and not priority
                              else (priority, queued_read, job, max(expires, deadline or float('inf'))))
                return job
            if len(queue) >= MAX_PENDING:
                optional = next((ident for ident, row in queue.items() if not row[0]), None)
                if not required or optional is None:
                    return None
                queue.pop(optional)[2].cancel()
            job = Future()
            queue[key] = required, read, job, deadline or float('inf')
            self.cv.notify_all()
            return job

    def busy(self, source):
        with self.cv:
            queue, active = self.lanes.get(source, ({}, None))
            return bool(active or queue)

    def has_required(self, source):
        with self.cv:
            queue, active = self.lanes.get(source, ({}, None))
            return bool(active and active[2] or any(job[0] for job in queue.values()))

    def _run(self, source):
        with self.cv:
            queue = self.lanes[source][0]
        while True:
            with self.cv:
                self.cv.wait_for(lambda: queue or self.closed.is_set())
                if self.closed.is_set():
                    return
                key = max(queue, key=lambda ident: queue[ident][0])
                required, read, job, expires = queue.pop(key)
                self.lanes[source] = queue, (key, job, required)
            result = None
            if time.monotonic() <= expires:
                try:
                    result = read()
                except Exception as exc:
                    LOG.warning('omo_evidence_read_failed provider=%s error=%s', source, type(exc).__name__)
            with self.cv:
                self.lanes[source] = queue, None
                job.set_result(result)

    @staticmethod
    def finish(jobs, deadline):
        done, _ = wait([job for job in jobs if job is not None], timeout=max(0, deadline - time.monotonic()))
        return [job.result() if job in done and not job.cancelled() else None for job in jobs]

    def stop(self):
        with self.cv:
            self.closed.set()
            for queue, _ in self.lanes.values():
                for _, _, job, _ in queue.values():
                    job.cancel()
                queue.clear()
            self.cv.notify_all()
