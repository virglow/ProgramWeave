"""Offline adapter: receive a trusted driver turn, never the script or its answers."""
import uuid

from application.beta_runtime import BetaRuntime
from application.private_turn import PrivateTurns
from memory.private_store import MemoryRecords
from tooling.ticket.private import Identity


class OfflineEntry:
    def __init__(self, accounts, snapshot, key, **options):
        self.now = 0
        self.accounts = accounts
        self.runtime = BetaRuntime(snapshot, key, clock=lambda: self.now, **options)
        self.records = MemoryRecords(clock=lambda: self.now)
        self.login = self.identity = self.view = None

    async def live(self):
        if self.accounts.active(self.identity.user):
            return self.identity

    async def run(self, sample, snapshot):
        self.now = sample.at.timestamp()
        await self.runtime.activate(snapshot)
        login = (sample.subject, sample.login)
        fresh = login != self.login
        if fresh:
            self.login, self.view = login, None
            self.identity = Identity(sample.subject, uuid.uuid4().hex, uuid.uuid4().hex)
        runtime = self.runtime
        beta = PrivateTurns(self.identity, self.live, self.records, runtime.keys,
                            runtime.flow, runtime.source, **runtime.options)
        if fresh:
            await beta.enroll()
        beta.expected_view = self.view
        delivery = await runtime.execute(beta, sample.request, sample.message)
        async with delivery.guarded() as (snap, lease):
            await delivery.check(snap, lease)
            payload, view = delivery.public(snap)
            # A historical replay supersedes the displayed list, even without a token.
            self.view = view
            return payload, snap
