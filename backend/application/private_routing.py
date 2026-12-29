"""Opt-in role dispatch inside the authorized ticket turn, never an HTTP entry point."""
from dataclasses import replace
from time import monotonic

from application.private_turn import Outcome
from core.private_context import GOAL_BY_PURPOSE, view_for
from core.intent_schema import TicketIntent as I
from core.private_intents import restricted_fields


def align_intent(prediction, facts):
    """Keep model diagnostics separate from the locally supported questions."""
    primary = facts.goals[0] if facts.goals else I.OTHER
    return replace(prediction, intent=primary, secondary_intents=list(facts.goals[1:]),
                   intent_group=prediction.intent_group if prediction.intent == primary else "local",
                   restrictions=list(facts.restrictions), dialogue_acts=list(facts.acts))


async def route_turn(router, facts, request, run):
    intent = request.intent
    goals = (intent.intent, *intent.secondary_intents) if intent.intent != I.OTHER else ()
    if request.pause.action in {"stash", "browse", "venue"}:
        if request.pause.browse:
            goals = (I.PROGRAM_SEARCH,)
        elif request.pause.venue:
            goals = (I.VENUE_INFO,)
            facts = replace(facts, public={"venue_name": request.pause.venue})
    elif request.pause.action == "replace_conflict":
        # A decision about which task to keep is still outstanding.
        return await run(request)
    assignments = router.plan(goals, facts.purposes, intent.restrictions)
    reads = request.reads
    public_failed = False
    for item in assignments:
        if item.role == "escalation" and router.escalation_enabled:
            continue
        if item.role in {"general", "program", "policy", "escalation"}:
            fields = facts.technical if item.role == "general" else facts.public
            if item.role == "escalation":
                fields = {"reported": "not_received", "gap": "issuance"} if facts.reported else {}
            view = view_for(item.role, goal=item.goal, facts=fields)
            if not await router.dispatch(item, (view,), remaining=reads.deadline - monotonic()):
                public_failed = True
    billing = ()
    followup = None

    def authorize(purposes, *, session=False):
        # CandidateFlow calls this after resolving the admitted display,
        # retry or slot and before the first read. Selection itself is gated.
        nonlocal billing, followup
        if session:
            followup, = router.plan((I.SESSION_QUERY,))
            return followup.status == "ready"
        if facts.purposes and not set(purposes) <= set(facts.purposes):
            return False
        goals = tuple(I(GOAL_BY_PURPOSE[p]) for p in purposes) or (I.ORDER_QUERY,)
        billing = router.plan(goals, purposes)
        return all(item.role == "billing" and item.status == "ready" for item in billing)

    request = replace(request, authorize=authorize)
    retained = request.state.model_copy(update={"protected": True})
    # A separate venue question is not a malformed pause command. Keep
    # its city out of the order selector and retain the independent query.
    venue_pair = (request.pause.action == "ask" and I.VENUE_INFO in goals
                  and (facts.purposes or request.order.switch) and "resume" not in facts.acts)
    if venue_pair:
        request = replace(request, pause=replace(request.pause, action="ordinary"))
    if request.pause.action != "ordinary":
        if request.pause.action in {"stash", "venue", "browse"} and public_failed:
            return Outcome("unverified", status="failed")
        if request.pause.action not in {"resume", "resolve", "aftercare"}:
            return await run(request)
    elif (reads.number and not facts.goals and not facts.restrictions and not request.order.switch
          and not (request.state.page or request.state.needs_target)):
        return Outcome("clarify", state=retained)
    if (request.pause.action == "ordinary" and not facts.purposes
            and (assignments or facts.restrictions or facts.requested)):
        # Leaving an order can invalidate the reference, but never requests
        # the default details of a replacement for a different goal.
        if request.order.switch:
            cleared = retained.effective(reads.beta.clock(), invalidated=True)
            return Outcome("pending", state=cleared, switch=True,
                           status="partial" if public_failed else "success")
        if facts.requested:
            return Outcome("clarify", state=retained)
        if public_failed:
            return Outcome("unverified", status="failed")
        if goals == (I.REFUND_RULE,) and not facts.restrictions:
            if request.order.public_policy and not request.selection.blocked:
                return await run(request)
            if facts.needs_policy_scope:
                return Outcome("guidance", state=retained, status="partial",
                               goals=(("refund_rule", "clarify"),),
                               guide="请明确要查询的演出项目和一个站点。")
        if request.selection.sessions and not request.selection.blocked and not reads.number:
            return await run(request)
        return Outcome("guidance", state=retained)
    result = await run(request)
    if followup is not None and result.kind == "sessions":
        if not await router.dispatch(followup, ({},), remaining=reads.deadline - monotonic()):
            reads.discard_facts()
            return Outcome("unverified", status="failed")
    if router.billing_enabled and result.kind in {"unknown", "unverified", "list"} and billing:
        status = "clarify" if result.kind == "list" else "unverified"
        return replace(result, goals=tuple((item.goal.value, status) for item in billing))
    if result.kind != "answer":
        return replace(result, status="partial") if public_failed and result.status == "success" else result
    # Check the original issued rows and current visibility before sharing even
    # the minimal view. The release/commit checks still run independently.
    async def deliver(item, views):
        projection = reads.projection(result.kind)
        await reads.verify_release(dict(kind=result.kind, **projection))
        return await router.dispatch(item, views, remaining=reads.deadline - monotonic())

    allowed = {(item.goal, p) for item in billing for p in router.read_purposes(item)}
    if any((row.get("goal"), row.get("purpose")) not in allowed for row in reads.parts):
        reads.discard_facts()
        return Outcome("unverified", status="failed", switch=result.switch)
    if router.billing_enabled:
        from application.billing_turn import compose
        return await compose(request, router, result, billing, public_failed)
    for item in billing:
        views = tuple(row for row in reads.parts if row.get("goal") == item.goal)
        if views and not await deliver(item, views):
            reads.discard_facts()
            return Outcome("unverified", status="failed", switch=result.switch)
    # Only an independent server-side finding for a fact just verified here.
    # The reporter is never given a lookup capability or the original number.
    finding = reads.beta.review_finding
    if not router.escalation_enabled and finding is not None and not any(item.role == "escalation" for item in assignments):
        evidence = finding(reads.request)
        for ref in reads.refs:
            if evidence == (reads.request, ref.ref, ref.purpose):
                handoff, = router.plan((I.HUMAN_HANDOFF,))
                gap = {"gap": ref.purpose, "reason_code": "manual_review"}
                if not await deliver(handoff, (gap,)):
                    public_failed = True
                break
    if public_failed:
        result = replace(result, status="partial")
    scope = next((row for row in reads.parts if row.get("purpose") == "scope"), None)
    if scope is not None:
        # The first lookup establishes the object only. A question about the
        # station of the existing binding may use its newly verified scope.
        if (request.state.bound and not result.switch and not facts.requested
                and request.state.bound == result.state.bound and len(reads.parts) == 1):
            policy, = router.plan((I.REFUND_RULE,))
            anonymous = view_for("policy", facts=scope)
            if await deliver(policy, (anonymous,)):
                await reads.order_policy(getattr(run, "policy", None))
                return result
        return replace(result, status="partial")
    return result
