"""Local ticket runtime shared by the network and offline evaluation adapters."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import re
import time

from application.private_release import Reads
from application.handoff_channels import recheck
from core.intent_schema import TicketIntent
from core.ticket_profile import V010, ticket_profile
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
                 channels=tuple, billing=True, profile="beta", public_client=None,
                 public_skills=None, public_audit=None, weather=None):
        self.profile = ticket_profile(profile)
        self.keys = Keys(self.profile.key_id, {self.profile.key_id: key})
        self.clock, self.observe = clock, observe
        self.snapshot = snapshot
        self.gate = asyncio.Lock()
        self.enabled = True
        self.timeout = 50
        programs = ProgramService(ProgramRepository(snapshot.catalog))
        self.flow = CandidateFlow(programs, policy=OrderPolicy(programs, retriever), travel=walking)
        if self.profile == V010:
            from application.public_questions import PublicQuestions
            from application.weather import Weather
            self.flow.weather = weather or Weather()
            self.flow.public_queries = PublicQuestions(programs, public_client, public_skills, public_audit)
        agents = [Escalation(), LocalRole("program"), LocalRole("policy"), SafeGeneral()]
        if billing:
            agents.append(Billing())
        self.options = dict(clock=clock, profile=self.profile, version=self.profile.version,
                            routing=PrivateRouter(*agents), mixed=self.flow,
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
        if self.profile == V010:
            beta.turn_deadline = deadline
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
        if self.runtime.profile == V010:
            payload["targets"] = targets(receipt, payload["goal_status"])
            if {"human_handoff", "complaint"} & payload["goal_status"].keys():
                payload["escalated"] = False
            if receipt.get("handoff_trigger"):
                from application.handoff_template import render
                payload.update(escalated=False, handoff=render(receipt))
            options = [row["option"] for row in receipt.get("target_order", ()) if "option" in row]
            if options:
                payload["comparison"] = options
                attach_evidence(options, payload["citations"], self.result.citations)
        token = self.beta.store.view(snap.head, self.beta.version, self.beta.mode)
        current = receipt.get("transport_view") == token
        now = self.beta.clock()
        state = snap.state.effective(now)
        if receipt["kind"] == "list":
            current = current and state.page is not None and state.page.origin == receipt["id"]
            if current:
                fields = {"program","city","position","session_time","ordered_at","tail"}
                payload["candidates"] = [{k:v for k,v in row.items() if k in fields}
                                         for row in receipt["rows"]]
                payload["truncated"] = receipt["truncated"]
        payload["historical"] = not current
        if self.runtime.profile == V010:
            payload["presentation"] = presentation(payload, receipt, state, now)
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


def presentation(payload, receipt, state, now):
    """Separate already released passages without returning the underlying receipt."""
    from application.compare_turn import amount
    body = payload["response"]
    sides = []
    passages = [line for line in receipt.get("sections", ())
                if line and line.startswith(("方案一 · ", "方案二 · "))]
    options = payload.get("comparison", ())
    if len(passages) == len(options) and all(line in body for line in passages):
        for line, option in zip(passages, options):
            item = {"text": line.split(" · ", 1)[1]}
            if "total_fen" in option:
                item["subtotal"] = amount(option["total_fen"])
            if "budget_fen" in option:
                item["budget"] = amount(option["budget_fen"])
            sides.append(item)
            body = body.replace(line, "", 1)
    display = dict(sides=sides)
    if not payload["historical"] and state.paused and not state.locating and not state.conflict:
        display["resume_seconds"] = int(state.paused.since + 900 - now)
    if receipt["kind"] == "list" and receipt.get("scope"):
        from application.private_turn import _order_lines
        listing = _order_lines(receipt)
        from datetime import datetime
        from ticketing.private.owned import LOCAL
        at = datetime.fromtimestamp(receipt["at"], LOCAL)
        header = f"查询时点 {at:%Y-%m-%d %H:%M:%S}"
        rows = listing.splitlines()[1:-1]
        if "candidates" in payload:
            until = state.page.shown + 300
            if state.locating:
                until = min(until, state.paused.since + 900)
            display["select_seconds"] = int(until - now)
            # The card renders each visible row and the truncation notice separately.
            rows = rows[len(payload["candidates"]) + int(payload["truncated"]):]
        body = body.replace(listing, "\n".join([header, *rows]), 1)
    return dict(display, body=body.strip())


GOALS = {item.value for item in TicketIntent} | {
    "travel", "weather", "refund_execution", "purchase_execution", "unsupported_write",
    "inventory", "recommendation", "seat_selection"}
STATES = {"completed", "clarify", "restricted", "unverified", "failed", "unknown", "pending"}


def attach_evidence(options, citations, references):
    """Keep a program-wide rule distinct from the station being evaluated."""
    from knowledge import load_corpus
    for side in options:
        for i in side["citations"]:
            ref = references[i - 1]
            original = load_corpus().by_id[ref.chunk_id]
            if (i != ref.index or original.policy_type != "entry"
                    or original.program_id not in (None, side["program_id"])
                    or original.station_id not in (None, side["station_id"])
                    or original.applicable_session_ids and side["session_id"] not in original.applicable_session_ids):
                raise Stop(503, "verification_unavailable")
            citations[i - 1].update(applies_to=side["station_id"], scope_level=original.scope_level,
                                    effective_from=original.effective_from.isoformat(),
                                    effective_to=original.effective_to.isoformat())


def targets(receipt, goals):
    """Project only public labels and status. No private entities or routing trace."""
    rows = receipt.get("target_order")
    if rows is None:
        rows = [dict(goal=k, occurrences=[i]) for i, k in enumerate(goals, 1)]
    ordered = (row for row in rows if row["goal"] in goals)
    return [dict(id=f"g{i}", primary=i == 1, goal=row["goal"], status=goals[row["goal"]],
                 label=row.get("label", ""), occurrences=row["occurrences"],
                 citations=row.get("citations", []))
            for i, row in enumerate(ordered, 1)]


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
    if not text or re.search(r"(?:paid_fen|credited_fen|order_ref|Traceback|(?:Bearer|password|pw_(?:beta|v010)_session)[ =:]|[0-9]{11,})", text):
        raise Stop(503, "turn_unavailable")
    return dict(conv_id=result.conv_id, request_id=result.request_id, response=text,
                status=result.status, retryable=result.retryable, goal_status=goals,
                error_code="turn_unavailable" if result.status=="failed" else None,
                citations=citations)
