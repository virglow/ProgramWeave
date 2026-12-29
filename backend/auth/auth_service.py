import asyncio

from auth.session_store import SessionStore
from auth.user_repository import UserRepository


class TooManyAttempts(Exception):
    pass


class AuthService:
    def __init__(self, users: UserRepository, sessions: SessionStore):
        self.users, self.sessions = users, sessions
        self._slots = asyncio.Semaphore(2)

    async def login(self, username, password, peer, previous=None):
        if not await self.sessions.allow_attempt(username, peer):
            raise TooManyAttempts
        async with self._slots:
            account = await asyncio.to_thread(self.users.verify, username, password)
        if not account:
            return None
        return await self.sessions.create(*account, username, previous)

    async def recheck(self, token):
        user = await self.sessions.peek(token)
        if user and await asyncio.to_thread(self.users.active, user.user_id):
            return user

    async def authenticate(self, token):
        user = await self.sessions.resolve(token)
        if user and not await asyncio.to_thread(self.users.active, user.user_id):
            await self.sessions.revoke(token)
            return None
        return user
