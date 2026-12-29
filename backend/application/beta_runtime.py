"""Local ticket runtime shared by the network and offline evaluation adapters."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import re
import time

from application.private_release import Reads
from application.handoff_channels import recheck
from core.intent_schema import TicketIntent
from agents.ticket.billing import Billing
from agents.ticket.escalation import Escalation, SafeGeneral
from agents.ticket.private_router import PrivateRouter
from application.private_candidate_turn import CandidateFlow
from application.private_order_policy import OrderPolicy
from application.private_receipt import Keys, Stop
from application.turn_service import TurnService, TurnInput
from ticketing.program_service import ProgramService
from ticketing.repository import ProgramRepository


async def quiet(event):
    pass


@dataclass(frozen=True)
class LocalRole:
    """Acknowledge the checked goal. The catalog/policy adapters own the evidence."""
    role: str

    async def receive(self, goal, views):
        return goal


async def walking(*, destination):
    return "walk" if destination else None


class BetaRuntime:
    def __init__(self, snapshot, key, *, clock=time.time, observe=quiet, retriever=None,
                 channels=tuple, billing=True):
        self.keys = Keys("beta", {"beta": key})
        self.clock, self.observe = clock, observe
        self.snapshot = snapshot
        self.gate = asyncio.Lock()
        self.enabled = True
        self.timeout = 50
        programs = ProgramService(ProgramRepository(snapshot.catalog))
        self.flow = CandidateFlow(programs, policy=OrderPolicy(programs, retriever), travel=walking)
        agents = [Escalation(), LocalRole("program"), LocalRole("policy"), SafeGeneral()]
        if billing:
            agents.append(Billing())
        self.options = dict(clock=clock, routing=PrivateRouter(*agents), mixed=self.flow,
                            observe=observe, channels=channels, transport=True)

    async def activate(self, snapshot):
        if snapshot.catalog_digest != self.snapshot.catalog_digest:
            raise ValueError("catalog mismatch")
        async with self.gate:
            self.snapshot = snapshot

    def source(self):
        if not self.enabled:
            raise Stop(503, "turn_unavailable")
        return self.snapshot

    async def execute(self, beta, client, message):
        self.source()
        who = beta.identity
        budget = min(50, self.timeout)
        deadline = time.monotonic() + budget
        async with asyncio.timeout(budget):
            result = await TurnService(None, None, private=beta).execute(
                TurnInput(who.user, who.conversation, client, message))
        return Delivery(self, beta, client, result, deadline)


@dataclass(repr=False)
class Delivery:
    runtime: BetaRuntime
    beta: object
    client: str
    result: object
    deadline: float

    async def check(self, snap, lease):
        beta = self.beta
        store = beta.store
        self.runtime.source()
        if not snap.receipt or snap.raw != beta.delivery_head:
            raise Stop(409, "retry_context_changed")
        if beta._result(snap.receipt) != self.result:
            raise Stop()
        reads = Reads(beta, None, self.result.request_id, self.deadline)
        try:
            await reads.verify_release(snap.receipt)
        finally:
            await reads.close()
        until = await store.recheck_receipt(snap.raw, self.client, snap.receipt)
        if "channel" in snap.receipt:
            recheck(snap.receipt, beta.channels, beta.clock())
        await beta._authenticated()
        await store.records.verify(store.prefix, lease, store.scope, snap.raw)
        if beta.clock() >= until:
            raise Stop()
        self.runtime.source()

    def current_list(self, snap):
        page = snap.state.effective(self.beta.clock()).page
        return page is not None and page.origin == snap.receipt["id"]

    def public(self, snap):
        payload = project(self.result)
        receipt = snap.receipt
        token = self.beta.store.view(snap.head, self.beta.version, self.beta.mode)
        current = receipt.get("transport_view") == token
        if receipt["kind"] == "list":
            current = current and self.current_list(snap)
            if current:
                fields = {"program","city","position","session_time","ordered_at","tail"}
                payload["candidates"] = [{k:v for k,v in row.items() if k in fields}
                                         for row in receipt["rows"]]
                payload["truncated"] = receipt["truncated"]
        payload["historical"] = not current
        return payload, token if current else None

    @asynccontextmanager
    async def guarded(self):
        store = self.beta.store
        async with asyncio.timeout(self.deadline - time.monotonic()):
            async with store.locked() as lease:
                snap = await store.load(self.client)
                await self.runtime.observe("before_start")
                async with self.runtime.gate:
                    await self.check(snap, lease)
                    yield snap, lease


GOALS = {item.value for item in TicketIntent} | {
    "travel", "refund_execution", "purchase_execution", "unsupported_write",
    "inventory", "recommendation", "seat_selection"}
STATES = {"completed", "clarify", "restricted", "unverified", "failed", "unknown", "pending"}


def project(result):
    """Explicit client shape. Never serialize the internal TurnResult."""
    goals = {k:v for k,v in result.goal_status.items()
             if re.sub(r"_\d+$", "", k) in GOALS and v in STATES}
    citations = []
    text = result.response
    if result.citations:
        from knowledge import load_corpus
        corpus = load_corpus()
        for row in result.citations:
            original = corpus.by_id.get(row.chunk_id)
            fields = ("document_id", "title", "source", "version", "simulated")
            if not original or any(getattr(original,k) != getattr(row,k) for k in fields):
                raise Stop(503, "verification_unavailable")
            citations.append(row.model_dump(include={"index","title","source","version","simulated"}))
            line = f"[{row.index}] {row.title}（{row.source}，版本 {row.version}）"
            text = text.replace("\n" + line, "")
        text = text.replace("\n政策依据（模拟政策）", "")
    if not text or re.search(r"(?:paid_fen|credited_fen|order_ref|Traceback|(?:Bearer|password|pw_beta_session)[ =:]|[0-9]{11,})", text):
        raise Stop(503, "turn_unavailable")
    return dict(conv_id=result.conv_id, request_id=result.request_id, response=text,
                status=result.status, retryable=result.retryable, goal_status=goals,
                error_code="turn_unavailable" if result.status=="failed" else None,
                citations=citations)
