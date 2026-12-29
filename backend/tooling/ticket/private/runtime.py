"""Deadlines include queue time. Only the caller can publish the worker's result."""
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from math import isfinite
from threading import Event, RLock

from .contracts import Result

_DEFAULT_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="private-read")


def budgets(*limits):
    if any(type(x) not in (int, float) or not isfinite(x) or x <= 0 for x in limits):
        raise ValueError("expected positive finite deadlines")
    return limits


@dataclass(eq=False)
class Call:
    runtime: object
    start: float
    deadline: float
    reads: list = field(default_factory=list)
    ready: Event = field(default_factory=Event)
    identity_checks: int = 0
    authorized: bool = False
    reused: bool = False
    publish: object = None
    dependencies: tuple = ()
    snapshot: object = None

    def guard(self):
        if self.runtime.closed or self.runtime.clock() >= self.deadline:
            raise TimeoutError

    def mark(self, stage):
        with self.runtime.lock:
            self.guard()
            self.reads.append(stage)


class Runtime:
    """One private dependency chain, independent of public work in the turn."""
    def __init__(self, tools, discard):
        self.clock = tools.clock
        self.pool = tools.pool or _DEFAULT_POOL
        self.limit, role, turn = tools.budgets
        self.deadline = self.clock() + min(role, turn)
        self.lock = RLock()
        self.pending = {}
        self.closed = False
        self.discard = discard

    def close(self):
        with self.lock:
            self.closed = True
            self.discard()
            for call, job in tuple(self.pending.items()):
                call.ready.set()
                job.cancel()

    def drain(self):
        with self.lock:
            jobs = tuple(self.pending.values())
        wait(jobs)

    def _finished(self, call):
        with self.lock:
            self.pending.pop(call, None)
            call.ready.set()

    def run(self, work, finish):
        start = self.clock()
        call = Call(self, start, min(self.deadline, start + self.limit))
        with self.lock:
            if self.closed:
                return finish(call, Result("CANCELLED"))
            if start >= call.deadline:
                self.close()
                return finish(call, Result("TIMEOUT"))
            try:
                job = self.pool.submit(work, call)
            except RuntimeError:
                return finish(call, Result("UNAVAILABLE"))
            self.pending[call] = job
            job.add_done_callback(lambda _: self._finished(call))
        ready = call.ready.wait(max(0, call.deadline - self.clock()))
        with self.lock:
            if self.closed or job.cancelled():
                return finish(call, Result("CANCELLED"))
            try:
                if not ready:
                    raise TimeoutError
                result = job.result()
            except TimeoutError:
                result = Result("TIMEOUT")
            except Exception:
                result = Result("UNAVAILABLE")
            if result.status == "TIMEOUT" or self.clock() >= call.deadline:
                self.close()
                result = Result("TIMEOUT")
            return finish(call, result)
