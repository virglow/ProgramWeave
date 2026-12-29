"""单事件循环内的有界 LRU、单调 TTL 和同键请求合并。"""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic


@dataclass
class _Flight:
    task: asyncio.Task
    waiters: int = 0


class QueryCache:
    def __init__(self, capacity, ttl, clock=monotonic):
        self.capacity, self.ttl, self.clock = capacity, ttl, clock
        self.entries = OrderedDict()
        self.pending = {}

    def get(self, key):
        entry = self.entries.pop(key, None)
        if entry and entry[0] > self.clock():
            self.entries[key] = entry
            return entry[1]
        return None

    def put(self, key, value):
        if self.ttl <= 0 or self.capacity <= 0:
            return
        self.entries[key] = self.clock() + self.ttl, value
        self.entries.move_to_end(key)
        if len(self.entries) > self.capacity:
            self.entries.popitem(last=False)

    async def run(self, key, work):
        if self.ttl <= 0 or self.capacity <= 0:
            return await work(), "disabled"
        cached = self.get(key)
        if cached is not None:
            return cached, "hit"
        flight = self.pending.get(key)
        shared = flight is not None
        if not shared:
            flight = self.pending[key] = _Flight(asyncio.create_task(work()))
        flight.waiters += 1
        try:
            return await asyncio.shield(flight.task), "shared" if shared else "miss"
        finally:
            flight.waiters -= 1
            if not flight.waiters:
                self.pending.pop(key)
                if not flight.task.done():
                    flight.task.cancel()
                elif not flight.task.cancelled():
                    flight.task.exception()
