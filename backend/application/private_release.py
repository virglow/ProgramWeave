"""Private dependencies come only from this execution's validated 2.3 tools."""
import asyncio
from datetime import datetime
from time import monotonic

from application.private_receipt import Stop, encode
import json
from core.private_context import read_purpose, view_for
from tooling.ticket.private import Context, PrivateTools
from tooling.ticket.private.contracts import Reference, Disclosure
from tooling.ticket.private.policy import FIELDS


def reference(r):
    return dict(ref=r.ref, fields=sorted(r.fields), version=r.version, purpose=r.purpose)


class ReadUnavailable(Stop):
    """A completed read failure, distinct from cancellation or a lost lease."""
    def __init__(self):
        super().__init__(503, "verification_unavailable")


class Reads:
    def __init__(self, beta, number, request, deadline, *, snapshot=None):
        self.role_deadline = None
        self.timed_out = False
        self.check_conditions = False
        self.snapshot = snapshot
        self.beta, self.number, self.request = beta, number, request
        self.loop = asyncio.get_running_loop()
        self.deadline = deadline
        self.parts, self.refs, self.required = [], [], []
        self._public_lines = ()
        self._sources = ()
        self._issued = []
        self._issued_refs = ()
        self._business_version = None
        self._fact_source = None
        self._retry_page = None
        self._policy = None
        self.truncated = False
        self.clarify = False
        self.list_scope = None
        self.closed = False
        self._active = set()
        self.verified_source = None

    async def close(self):
        self.closed, self.number, self.snapshot = True, None, None
        outstanding = tuple(self._active)
        for turn in outstanding:
            turn.close()
        for turn in outstanding:
            await asyncio.to_thread(turn.drain)
        self.discard_facts()

    def discard_facts(self):
        """Abort an unpublishable group, including every previously issued row."""
        self._policy = None
        self.truncated = self.clarify = False
        self.parts.clear()
        self.refs.clear()
        self.required.clear()
        self._public_lines = ()
        self._sources = ()
        self._issued.clear()
        self._issued_refs = ()

    def _live(self):
        # Runs on a tool worker. The event loop must remain free for async auth.
        pending = asyncio.run_coroutine_threadsafe(self.beta.live(), self.loop)
        try:
            return pending.result(timeout=min(3, max(0, self.deadline-monotonic())))
        finally:
            pending.cancel()

    def remaining(self):
        return (self.role_deadline or self.deadline) - monotonic()

    def _start(self, goal, **kwargs):
        if self.closed:
            raise Stop()
        left = self.deadline - monotonic()
        if left <= 0:
            raise Stop(503, "verification_timeout")
        if goal != "replay" and self.beta.routing and self.beta.routing.billing_enabled:
            if self.role_deadline is None:
                self.role_deadline = min(self.deadline, monotonic() + 15)
            left = self.remaining()
            if left <= 0:
                self.timed_out = True
                raise ReadUnavailable()
        tools = PrivateTools(self.beta.source, self._live, enabled=True, turn_timeout=left)
        turn = tools.start(Context(self.beta.identity, self.request, goal, **kwargs))
        self._active.add(turn)
        return turn

    async def _call(self, turn, fn, *args):
        try:
            result = await asyncio.to_thread(fn, *args)
            if result.status in ("UNAVAILABLE", "TIMEOUT"):
                self.timed_out = result.status == "TIMEOUT"
                raise ReadUnavailable()
            if result.status == "CANCELLED":
                raise Stop(503, "verification_unavailable")
            return result
        except asyncio.CancelledError:
            turn.close()
            await asyncio.to_thread(turn.drain)
            raise
        finally:
            await self.beta.observe("tool:"+turn.events()[-1].capability if turn.events() else "tool:closed")

    async def restore_selection(self, target):
        self._retry_page = await self.beta.store.retry_page(self.snapshot, target)
        return self._retry_page is not None

    def selection_page(self):
        return self._retry_page or self.snapshot.state.page

    async def target(self, *, position=None, resume=False):
        """Verify only the object. No business field or role view is issued."""
        selected = None
        if resume:
            selected = self._paused_reference("target", ())
        elif position is not None:
            page = self.selection_page()
            if not page or not 0 <= self.beta.clock() - page.shown < 300:
                return "EXPIRED"
            selected = await self.beta.store.selected_reference(
                self.snapshot, position, self.beta.identity, page=page)
        turn = self._start("target", number=self.number, selected=selected,
                           purposes=frozenset({"target"}))
        try:
            found = await self._call(turn, turn.locate)
            if found.status != "OK":
                return found.status
            if position is not None and not 0 <= self.beta.clock() - page.shown < 300:
                return "EXPIRED"
            ref = turn.verified_target(found.handle)
            if ref is None:
                raise ReadUnavailable()
            if self.refs or not found.business_version:
                raise Stop()
            self._business_version = found.business_version
            self._issued_refs = (ref,)
            self.refs.append(ref)
            self.required.append(ref)
            return "OK"
        finally:
            turn.close()
            self._active.discard(turn)

    def _paused_reference(self, purpose, fields):
        slot = self.snapshot.state.effective(self.beta.clock()).paused
        if not slot or not slot.ref or not slot.version or not slot.origin or self.number:
            raise Stop()
        return Reference(self.beta.identity, slot.ref, slot.version, frozenset(fields), purpose)

    async def recheck_pause(self, purpose):
        """A rotating snapshot alone cannot prove a revocation."""
        target = purpose == "target"
        fields = () if target else FIELDS[purpose][1]
        refs = (self._paused_reference(purpose, fields),)
        turn = self._start("replay")
        try:
            scope = Disclosure("target" if target else "answer", refs)
            result = await self._call(turn, turn.can_view, refs, scope)
            if result.status == "DENIED":
                return "DENIED"
            raise ReadUnavailable()
        finally:
            turn.close()
            self._active.discard(turn)

    def plan_details(self, questions):
        questions = tuple(map(read_purpose, questions))
        if "remaining" in questions or "tickets" in questions:
            yield from (p for p in questions if p not in {"remaining", "tickets", "scope"})
            if "tickets" in questions:
                yield "scope"
            if "remaining" in questions or self.check_conditions:
                yield "tickets"
            if "tickets" in questions and self.check_conditions:
                yield "payment"
                yield "issuance"
        else:
            yield from questions
        if (self.beta.routing and self.beta.routing.billing_enabled
                and "refund" in questions and "settlement" not in questions
                and any(row.get("purpose") == "refund" and row.get("state") == "CREDITED"
                        for row in self.parts)):
            yield "settlement"

    async def detail(self, goal, purpose, *, position=None, bound=False, same_order=False, resume=False):
        selected = None
        number = self.number
        if resume:
            if not self.snapshot.state.effective(self.beta.clock()).paused:
                return "EXPIRED"
            selected = self._paused_reference(purpose, FIELDS[purpose][1])
        if same_order:
            first = self._issued_refs[0]
            selected = Reference(self.beta.identity, first.ref, first.version,
                                 frozenset(FIELDS[purpose][1]), purpose)
            number = None
        if bound:
            state = self.snapshot.state
            if (not state.bound_origin or not state.bound_version or not state.bound
                    or self.number is not None or position is not None):
                raise Stop()
            selected = Reference(self.beta.identity, state.bound, state.bound_version,
                                 frozenset(FIELDS[purpose][1]), purpose)
        if position is not None:
            if self.closed or self.number is not None or not self.snapshot:
                raise Stop()
            page = self.selection_page()
            if not page or not 0 <= self.beta.clock() - page.shown < 300:
                return "EXPIRED"
            selected = await self.beta.store.selected_reference(
                self.snapshot, position, self.beta.identity, page=page)
        turn = self._start(goal, number=number, selected=selected, purposes=frozenset({purpose}))
        try:
            found = await self._call(turn, turn.locate)
            if found.status != "OK":
                return found.status
            if position is not None and not 0 <= self.beta.clock() - page.shown < 300:
                return "EXPIRED"
            if resume and not self.snapshot.state.effective(self.beta.clock()).paused:
                return "EXPIRED"
            access = turn.for_role("billing", goal, purpose)
            try:
                source = self.beta.source()
            except OSError:
                raise ReadUnavailable() from None
            result = await self._call(turn, access.read_owned, found.handle, purpose)
            billing = self.beta.routing and self.beta.routing.billing_enabled
            if billing and self.remaining() <= 0:
                raise ReadUnavailable()
            if result.status == "OK" or billing and result.status == "PARTIAL":
                if self._business_version is not None and (
                        self._business_version != result.business_version or self._fact_source is not source):
                    if billing:
                        return "CONFLICT"
                    raise ReadUnavailable()
                if billing and any(
                        datetime.fromisoformat(proof.updated_at).timestamp() > self.beta.clock()
                        or row.get("credited_at") and row["credited_at"] > proof.updated_at
                        for proof, row in zip(result.evidence, result.data, strict=True)):
                    return "MISSING"
                self._fact_source = source
                self._business_version = result.business_version
                # Multiple validated refund rows still require disambiguation
                # when none has usable facts. Keep only their typed projections.
                multiple = (goal == "refund_status" and purpose in {"refund", "settlement", "application"}
                            and len(result.data) > 1)
                if billing and not multiple and not any(v is not None for row in result.data for v in row.values()):
                    return "MISSING"
                rows = [view_for("billing", goal=goal, purpose=purpose,
                                 facts={k: v for k, v in row.items() if v is not None})
                        for row in result.data]
                dependencies = turn.disclosure("answer").refs
                if len(dependencies) != 1 or dependencies[0].purpose != purpose:
                    raise Stop()
                self.required.append(dependencies[0])
                self._issued_refs += dependencies
                self.refs.extend(dependencies)
                self.parts.extend(rows)
                self._issued.extend(encode(row) for row in rows)
            return result.status
        finally:
            turn.close()
            self._active.discard(turn)

    async def order_policy(self, policy):
        if (self.closed or len(self._issued_refs) != 1 or len(self._issued) != 1
                or self._issued_refs[0].purpose != "scope"):
            raise Stop()
        from application.private_order_policy import OrderPolicy
        fields = view_for("policy", facts=json.loads(self._issued[0]))
        lookup = policy if policy is not None else OrderPolicy(None, None)
        self._policy = await lookup.lookup(fields, at=self.beta.clock())

    async def billing_policy(self, *, evaluation_mode, refund_scope):
        if self.closed or not self.policy:
            return None
        scopes = [json.loads(r) for r in self._issued if json.loads(r).get("purpose") == "scope"]
        if len(scopes) != 1:
            raise Stop()
        fields = view_for("policy", facts=scopes[0])
        self._policy = await self.policy.lookup(fields, at=self.beta.clock(), evaluation_mode=evaluation_mode,
                                                refund_scope=refund_scope)
        return self._policy

    async def public_policy(self, policy, program, city):
        if self.closed or self._issued_refs or self._issued:
            raise Stop()
        from application.private_order_policy import OrderPolicy
        lookup = policy if policy is not None else OrderPolicy(None, None)
        self._policy = await lookup.public_lookup(program, city, at=self.beta.clock())
        return bool(self._policy["citations"])

    async def listing(self, filters):
        turn = self._start("order_query", purposes=frozenset({"order"}))
        try:
            result = await self._call(turn, turn.list_owned, filters)
            if result.status == "OK":
                dependencies = turn.disclosure("list").refs
                count = len(result.refs)
                if (not count or count != len(result.data) or dependencies[:count] != result.refs
                        or any(row['position'] != i for i, row in enumerate(result.data, 1))
                        or len(dependencies) != count + int(result.truncated)
                        or result.truncated and (count != 5 or dependencies[-1].purpose != "truncation")):
                    raise Stop()
                self.required.extend(result.refs)
                if result.truncated:
                    self.required.append(dependencies[-1])
                self._issued_refs += dependencies
                self.refs.extend(dependencies)
                self.parts.extend(dict(row) for row in result.data)
                self._issued.extend(encode(dict(row)) for row in result.data)
                self.truncated = result.truncated
                self.clarify = result.clarify
                self.list_scope = encode(filters)
            return result.status
        finally:
            turn.close()
            self._active.discard(turn)

    async def public_lookup(self, programs, venue):
        from application.private_public import lookup
        try:
            result = await asyncio.wait_for(asyncio.to_thread(lookup, programs, venue),
                                            timeout=min(3, self.deadline - monotonic()))
        except TimeoutError:
            return None
        if not result:
            return None
        self._public_lines = tuple(result["lines"])
        self._sources = result["sources"]
        return result["kind"]

    def present_sessions(self, draft, programs, ids, *, now, position=None):
        """Only the verified catalog projection may supply public labels."""
        from core.ticket_candidates import present

        if self.closed or self._public_lines:
            raise Stop()
        listing = present(draft, programs, "session", ids, now=now)
        if position is None:
            self._public_lines = listing.lines
        else:
            label = listing.lines[0].split(". ", 1)[1]
            self._public_lines = (f"第{position}场 {label}",)
        return listing.state.candidates

    def verified_state(self, decision):
        """Issue binding metadata here, never from free-form runner output."""
        new = decision.state
        old = self.snapshot.state
        unavailable = (decision.kind == "unverified" and decision.status == "partial"
                       and any(reason == "billing_unavailable" for _, reason in decision.reasons))
        transient = decision.kind == "timeout" or unavailable
        if (decision.kind == "private_limit" or transient and (old.paused or decision.status == "partial")
                or (decision.switch and decision.kind == "unverified")):
            # A failed role does not issue a replacement task. Retain the original slot
            # and its deadline, including when only the public half succeeded.
            retained = old.effective(self.beta.clock(), invalidated=True) if decision.switch else old
            if new.public_page:
                retained = retained.model_copy(update={"public_page": new.public_page})
            return retained
        if not new.bound:
            return new.model_copy(update={"bound_version": None, "bound_origin": None})
        details = [r for r in self._issued_refs if r.purpose not in ("list", "truncation")]
        if not details:
            if (not decision.switch and decision.kind in {"clarify", "ambiguous", "sessions", "public_policy",
                                                         "venue", "catalog", "public_unknown", "ask", "guidance"}
                    and old.bound_origin and old.bound_version
                    and new == old.model_copy(update=dict(public_page=new.public_page, protected=True))):
                return new
            raise Stop()
        first = details[0]
        if (decision.kind not in {"answer", "mixed", "target"}
                or any(r.identity != self.beta.identity or r.ref != new.bound
                       or r.version != first.version for r in details)):
            raise Stop()
        if decision.status == "failed":
            # A verified target still needing clarification or verification
            # cannot advance the conversation when the independent task failed.
            statuses = set(dict(decision.goals).values())
            if ("failed" in statuses and "completed" not in statuses
                    and (decision.kind == "answer" and statuses & {"clarify", "unverified"}
                         or decision.kind == "target" and "clarify" in statuses)):
                return old
            raise Stop()
        same = (new.bound, first.version) == (old.bound, old.bound_version)
        origin = old.bound_origin if same and not decision.switch else self.request
        return new.model_copy(update=dict(bound_version=first.version, bound_origin=origin))

    def projection(self, kind):
        if bool(self._public_lines) != (kind in {"sessions", "venue", "catalog"}):
            raise Stop()
        private = kind in {"answer", "list", "mixed", "handoff"}
        target = kind == "target"
        if (target != any(r.purpose == "target" for r in self.refs)
                or target and (len(self.refs) != 1 or not self._business_version)
                or self.required != self.refs or self._issued_refs != tuple(self.refs)
                or (private or target) != bool(self.refs) or private != bool(self.parts)):
            raise Stop()
        listed = any(r.purpose == "list" for r in self.refs)
        if (self._issued != [encode(row) for row in self.parts]
                or listed and kind == "answer"
                or kind == "list" and (not listed or len(self.parts)>5
                                       or any(r.purpose not in ("list", "truncation") for r in self.refs))
                or self.truncated != any(r.purpose == "truncation" for r in self.refs)):
            raise Stop()
        rows = [json.loads(row) for row in self._issued]
        if kind == "handoff":
            rows = [view_for("escalation", facts={"verified": row["state"]})
                    if "state" in row else {"gap": "verification"} for row in rows]
        # Role routing attributes are not part of the end-user reply.
        rows = [{k:v for k,v in row.items() if k not in {"goal", "purpose"}} for row in rows]
        if self._policy is not None:
            rows = []
        return dict(rows=rows, policy=self._policy, target_business=self._business_version if target else None,
                    public_lines=self._public_lines, public_sources=self._sources,
                    clarify=self.clarify, refs=[reference(r) for r in self.refs],
                    required=[reference(r) for r in self.required], truncated=self.truncated)

    async def verify_release(self, receipt):
        await self.beta._authenticated()
        if receipt["refs"] != receipt["required"]:
            raise Stop()
        if receipt["kind"] not in {"answer", "list", "mixed", "handoff", "target"}:
            if receipt["refs"] or receipt["rows"]:
                raise Stop()
            return
        refs = tuple(Reference(self.beta.identity, row["ref"], row["version"],
                               frozenset(row["fields"]),row["purpose"]) for row in receipt["refs"])
        scope = Disclosure(receipt["kind"], refs)
        current = self.beta.source()
        turn = self._start("replay")
        try:
            result = await self._call(turn, turn.can_view, refs, scope)
            if result.status != "ALLOWED":
                raise Stop(409, "answer_unavailable")
            if current is not self.beta.source():
                raise Stop(503, "verification_unavailable")
            self.verified_source = current
        finally:
            turn.close()
            self._active.discard(turn)
