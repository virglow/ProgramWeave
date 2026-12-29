"""Beta only. A reader follows one authenticated head and never scans old keys."""
from contextlib import asynccontextmanager
from time import time
from uuid import uuid4

from application.private_receipt import Stop
from core.concurrency import KeyedLocks, redis_lease

DAY = 86400


class MemoryRecords:
    name = "memory"

    def __init__(self, clock=time):
        self.clock = clock
        self._data = {}
        self._locks = KeyedLocks()

    async def get(self, key):
        value, deadline = self._data.get(key, (None, 0))
        if self.clock() < deadline:
            return value
        self._data.pop(key, None)

    async def create(self, prefix, owner, initial, seconds):
        if not await self.get(prefix+":owner") and not await self.get(prefix+":head"):
            self._data[prefix+":owner"] = owner, self.clock()+seconds
            self._data[prefix+":head"] = initial, self.clock()+DAY

    @asynccontextmanager
    async def lock(self, prefix):
        async with self._locks.hold(prefix):
            token = uuid4().hex
            self._data[prefix+":lock"] = token, self.clock()+120
            try:
                yield token
            finally:
                if await self.get(prefix+":lock") == token:
                    self._data.pop(prefix+":lock")

    async def publish(self, prefix, lease, owner, before, after, blobs, ttl):
        # No suspension between comparison and assignment.
        await self.verify(prefix, lease, owner, before)
        updates = {prefix+":"+key: (value, self.clock()+ttl) for key, value in blobs.items()}
        for key in updates:
            if await self.get(key) is not None:
                raise Stop()
        self._data.update(updates | {prefix+":head": (after, self.clock()+ttl)})

    async def verify(self, prefix, lease, owner, head):
        if (not lease or await self.get(prefix+":lock") != lease
                or await self.get(prefix+":owner") != owner or await self.get(prefix+":head") != head):
            raise Stop(503, "stale_turn")


_CREATE = """
if redis.call('exists',KEYS[1],KEYS[2]) == 0 then
    redis.call('set',KEYS[2],ARGV[2],'EX',86400)
    redis.call('set',KEYS[1],ARGV[1],'EX',ARGV[3])
end
return 1
"""

# All potentially failing comparisons precede publication. A failed stage can
# leave only unreachable, expiring blobs. SET of the head is the commit point.
_PUBLISH = """
for i=1,3 do
    if redis.call('get',KEYS[i]) ~= ARGV[i] then return 0 end
end
if ARGV[4] ~= '' then
    local raw = redis.call('get',KEYS[4])
    if not raw then return -1 end
    local login = cjson.decode(raw)
    if login.session_id ~= ARGV[4] or login.expires_at <= tonumber(redis.call('time')[1]) then return -1 end
end
if #ARGV == 4 then return 1 end
for i=5,#KEYS do
    if redis.call('exists',KEYS[i]) == 1 then return 0 end
end
for i=5,#KEYS do
    redis.call('set',KEYS[i],ARGV[i+2],'EX',ARGV[6])
end
redis.call('set',KEYS[3],ARGV[5],'EX',ARGV[6])
return 1
"""


class RedisRecords:
    name = "redis"

    def __init__(self, client, *, login_key=None, login=""):
        self.client, self.login_key, self.login = client, login_key, login

    async def get(self, key):
        return await self.client.get(key)

    async def create(self, prefix, owner, initial, seconds):
        await self.client.eval(_CREATE, 2, prefix+":owner", prefix+":head", owner, initial, seconds)

    def lock(self, prefix):
        return redis_lease(self.client, prefix+":lock", fenced=True)

    async def _compare(self, prefix, lease, owner, head, blobs, *changes):
        keys = [prefix+":"+k for k in ("lock","owner","head")]
        keys.append(self.login_key or keys[1])
        keys.extend(prefix+":"+k for k in blobs)
        result = lease and await self.client.eval(_PUBLISH, len(keys), *keys, lease, owner, head, self.login, *changes)
        if result == -1:
            raise Stop(401, "login_expired")
        if result != 1:
            raise Stop(503, "stale_turn")

    async def publish(self, prefix, lease, owner, before, after, blobs, ttl):
        await self._compare(prefix, lease, owner, before, blobs, after, ttl, *blobs.values())

    async def verify(self, prefix, lease, owner, head):
        await self._compare(prefix, lease, owner, head, {})
