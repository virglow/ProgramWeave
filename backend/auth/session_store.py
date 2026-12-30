"""登录态、会话归属和限流使用独立 Redis 键，不保存原始 Cookie。"""
import hashlib
import json
import secrets
import time
from dataclasses import asdict

from auth.models import AuthenticatedUser
from core.ticket_profile import BETA, V010


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class SessionStore:
    def __init__(self, redis, *, idle=1800, lifetime=28800, clock=time.time, beta=False, profile=None):
        if (beta and profile is not None) or profile not in (None, BETA, V010):
            raise ValueError("invalid session profile")
        self.profile = BETA if beta else profile
        self.prefix = self.profile.prefix if self.profile else "pw:"
        # Keep the frozen Beta counter layout. Formal counters are generation-specific.
        self.login_prefix = (self.prefix if self.profile == V010 else "pw:") + "login:"
        if not 0 < idle <= lifetime:
            raise ValueError("登录超时配置无效")
        self.redis, self.clock = redis, clock
        self.idle, self.lifetime = idle, lifetime

    def auth_key(self, token):
        return self.prefix + "auth:" + digest(token)

    async def allow_attempt(self, username, peer):
        # 在密码校验前原子计数，避免并发请求同时越过阈值。
        count = await self.redis.eval("""
            local n = redis.call('INCR', KEYS[1])
            if n == 1 then redis.call('EXPIRE', KEYS[1], 60) end
            local m = redis.call('INCR', KEYS[2])
            if m == 1 then redis.call('EXPIRE', KEYS[2], 60) end
            return {n,m}
        """, 2, self.login_prefix + "user:" + digest(username), self.login_prefix + "peer:" + digest(peer))
        return count[0] <= 5 and count[1] <= 60

    async def create(self, uid, nickname, username, previous=None):
        token = secrets.token_urlsafe(32)
        user = AuthenticatedUser(uid, nickname, secrets.token_hex(16),
                                 int(self.clock()) + self.lifetime, secrets.token_urlsafe(32))
        async with self.redis.pipeline(transaction=True) as pipe:
            if previous:
                pipe.delete(self.auth_key(previous))
            pipe.delete(self.login_prefix + "user:" + digest(username))
            pipe.setex(self.auth_key(token), self.idle, json.dumps(asdict(user)))
            await pipe.execute()
        return user, token

    async def peek(self, token):
        """Validation during a turn must not renew the login."""
        raw = await self.redis.get(self.auth_key(token))
        if raw:
            user = AuthenticatedUser(**json.loads(raw))
            if user.expires_at > self.clock():
                return user

    async def resolve(self, token):
        key = self.auth_key(token)
        raw = await self.redis.get(key)
        if not raw:
            return None
        user = AuthenticatedUser(**json.loads(raw))
        remaining = user.expires_at - int(self.clock())
        # EXPIRE 不会重新创建刚被退出或过期删除的登录态。
        if remaining <= 0 or not await self.redis.expire(key, min(remaining, self.idle)):
            return None
        return user

    async def revoke(self, token):
        await self.redis.delete(self.auth_key(token))

    async def register_conversation(self, user, conv_id):
        key = self.prefix + "conv:" + digest(conv_id)
        remaining = user.expires_at - int(self.clock())
        if remaining > 0:
            await self.redis.set(key, user.session_id, ex=min(86400, remaining), nx=True)
        return await self.owns(user, conv_id)

    async def owns(self, user, conv_id):
        return await self.redis.get(self.prefix + "conv:" + digest(conv_id)) == user.session_id
