"""Bounded, opt-in search jobs for a single API process; retain citation IDs only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import BoundedSemaphore, Event, Lock
from time import monotonic
from uuid import uuid4

MAX_JOBS = 32
TTL = 600
BUDGET = 30


@dataclass
class Job:
    owner: bytes
    source_id: str | None
    deadline: float
    stopped: Event = field(default_factory=Event)
    state: str = 'queued'
    ids: tuple = ()
    truncated: bool = False


class DeepSearch:
    def __init__(self):
        self.lock = Lock()
        self.jobs = {}
        self.slots = BoundedSemaphore(MAX_JOBS)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='catalog-search')

    def start(self, owner, source_id, search):
        with self.lock:
            now = monotonic()
            self.jobs = {key: job for key, job in self.jobs.items() if job.deadline + TTL > now}
            if len(self.jobs) >= MAX_JOBS or any(j.owner == owner and j.state in ('queued', 'running')
                                                  for j in self.jobs.values()):
                return None
            if not self.slots.acquire(blocking=False):
                return None
            key = uuid4().hex
            job = self.jobs[key] = Job(owner, source_id, now + BUDGET)
            try:
                future = self.pool.submit(self.run, job, search)
            except RuntimeError:
                del self.jobs[key]
                self.slots.release()
                return None
            # Cancelled queued jobs still occupy a slot until consumed by the executor.
            future.add_done_callback(lambda _: self.slots.release())
            return key

    def run(self, job, search):
        with self.lock:
            if job.stopped.is_set():
                return
            job.state = 'running'
        try:
            ids, truncated = search(job)
            state = 'timed_out' if monotonic() >= job.deadline else 'complete'
        except Exception:
            ids, truncated, state = (), False, 'failed'
        with self.lock:
            if not job.stopped.is_set():
                job.state, job.ids, job.truncated = state, tuple(ids), truncated

    def close(self):
        with self.lock:
            for job in self.jobs.values():
                job.stopped.set()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def access(self, key, owner, cancel=False):
        with self.lock:
            job = self.jobs.get(key)
            if job is None or job.owner != owner or job.deadline + TTL <= monotonic():
                return None
            if cancel and job.state in ('queued', 'running'):
                job.stopped.set()
                job.state = 'cancelled'
            state = job.state
            if state in ('queued', 'running') and monotonic() >= job.deadline:
                state = 'timed_out'
            return state, job.source_id, job.ids, job.truncated
