"""Coordinate an opt-in handoff independently of order access."""
from dataclasses import dataclass, replace
import re
from time import monotonic

from agents.ticket.escalation import summarize
from application.private_routing import route_turn
from core.private_intents import field_limit
from application.private_release import ReadUnavailable
from application.private_turn import Outcome
from core.intent_schema import TicketIntent as I
from core.ticket_profile import V010
from core.private_context import GOAL_BY_PURPOSE, read_purpose


CONTACTS = (I.HUMAN_HANDOFF, I.COMPLAINT)


STATES = {
    "issuance": {"ISSUED": "issued", "PROCESSING": "issuing", "FAILED": "issue_failed"},
    "payment": {"PAID": "paid", "UNPAID": "unpaid"},
    "refund": {"APPLIED": "applied", "PROCESSING": "refunding", "FAILED": "refund_failed",
               "CREDITED": "credited"},
}


def project(facts, message, verified, *, formal=False):
    rows = []
    purposes = set(map(read_purpose, facts.purposes))
    missing = purposes & STATES.keys()
    if "settlement" in purposes:
        missing.add("refund")
    if formal:
        message = re.sub(r"(扣款了?)(?:但|可是|却|但是)(?=(?:还)?(?:没|未)出票)", r"\1，", message)
    if formal and re.search(r"(?:^|[，,。])(?:我)?(?:还)?(?:没|未)出票(?:$|[，,。])", message):
        rows.append({"reported": "not_issued"})
        missing.add("issuance")
        if verified.get("issuance") == "issued":
            missing.add("issue_difference")
    elif facts.reported == "not_received" or re.search(r"(?:^|[，,。])(?:我)?(?:还)?(?:没|未)收到票(?:$|[，,。])", message):
        rows.append({"reported": "not_received"})
        missing.add("issuance")
        if verified.get("issuance") == "issued":
            missing.add("delivery")
    if re.search(r"(?:^|[，,。])(?:我)?(?:已(?:经)?)?扣款了?(?:$|[，,。])", message):
        rows.append({"reported": "charged"})
        missing.add("payment")
        if verified.get("payment") == "unpaid":
            missing.add("charge")
    if formal and (verified.get("payment"), verified.get("issuance")) in {
            ("paid", "issue_failed"), ("unpaid", "issued")}:
        missing.add("payment_issuance")
    rows.extend({"verified": v} for v in verified.values())
    rows.extend({"gap": k} for k in sorted(missing - verified.keys()))
    return tuple(rows) or ({},)


async def verified_states(router, reads, result, facts):
    if result.kind != "answer" or not router.billing_enabled:
        return {}, {}
    await reads.verify_release(dict(kind="answer", **reads.projection("answer")))
    statuses = dict(result.goals)
    verified, reviewable = {}, {}
    purposes = set(map(read_purpose, facts.purposes))
    for row in reads.parts:
        purpose = row["purpose"]
        key = "refund" if purpose == "settlement" else purpose
        if purpose not in purposes or key not in STATES:
            continue
        value = STATES[key].get(row.get("state"))
        # A sibling question may lack evidence. Only a completed goal can
        # trigger automatic review. Explicit contact can relay a proven field.
        if value and statuses.get(row["goal"]) == "completed":
            reviewable[key] = verified[key] = value
        elif value and purpose in result.completed_reads:
            verified[key] = value
    return verified, reviewable


@dataclass(frozen=True)
class Review:
    request: str
    ref: str
    purpose: str
    subject: str
    version: int
    expires: float


def needs_review(reads, verified, questions):
    if reads.beta.review_finding is None or not verified:
        return False
    try:
        evidence = reads.beta.review_finding(reads.request)
        requested = set(map(read_purpose, questions))
        for ref in reads.refs:
            # A credited refund can also read settlement as incidental proof.
            # Only an explicitly requested purpose may trigger its own finding.
            key = "refund" if ref.purpose == "settlement" else ref.purpose
            if ref.purpose not in requested or key not in verified or ref.identity != reads.beta.identity:
                continue
            expected = (reads.request, ref.ref, ref.purpose)
            # A legacy callback is scoped to this request and its sealed references.
            if type(evidence) is tuple and evidence == expected:
                return True
            if (type(evidence) is Review and (evidence.request, evidence.ref, evidence.purpose) == expected
                    and evidence.subject == ref.identity.user and evidence.version == ref.version
                    and reads.beta.clock() < evidence.expires):
                return True
    except Exception:
        return False
    return False


def with_field_refusal(result, facts):
    field_goal = "order_query_2" if I.ORDER_QUERY in facts.goals else "order_query"
    goals = (*result.goals, (field_goal, "restricted"))
    return replace(result, goals=goals, guide=result.guide + "请从官方订单页核对本人订单，不提供座位或购票人资料。",
                   status="partial" if result.status == "success" else result.status)


def expired_recovery(result, state, questions, facts, message):
    """Rebuild only independent, requested outcomes. Never reuse private text or station."""
    from agents.ticket.escalation import REASONS

    goals = dict.fromkeys((GOAL_BY_PURPOSE[q] for q in questions), "clarify") or {"order_query": "clarify"}
    delivered = dict(result.goals)
    reasons = {}
    for contact in CONTACTS:
        key = contact.value
        if contact in facts.goals and delivered.get(key) in {"completed", "failed"}:
            goals[key] = delivered[key]
            if goals[key] == "failed":
                reasons[key] = "handoff_unavailable"
    goals.update(dict.fromkeys(facts.restrictions, "restricted"))
    separate = facts.purposes and field_limit(message) == "separate"
    independent = separate or any(status != "clarify" for status in goals.values())
    fresh = Outcome("relocate", state=state, goals=tuple(goals.items()), restricted=bool(facts.restrictions),
                    status="partial" if independent else "success", reasons=tuple(reasons.items()),
                    guide=REASONS["handoff_unavailable"] if reasons else "")
    return with_field_refusal(fresh, facts) if separate else fresh


async def previous_summary(request, message):
    """A bare follow-up may reuse only approved pairs, never an old channel or answer."""
    reads = request.reads
    beta = reads.beta
    if (not request.state.handoff_source or reads.number or request.order.switch
            or not re.fullmatch(r"(?:请|再)?(?:帮我|给我|我要)?(?:转接?人工(?:客服)?|联系人工|投诉)[。！？!?]?", message)):
        return None
    old = await beta.store.handoff_receipt(reads.snapshot, beta.version, beta.mode)
    if not old:
        return None
    from application.handoff_template import render
    render(old)
    if old.get("handoff_trigger") not in {"timeout", "manual_review", "conflict"}:
        return None
    views = tuple({k: v} for k, v in old["summary"])
    verified = {v for k, v in old["summary"] if k == "verified"}
    purposes = {p for p, states in STATES.items() if verified.intersection(states.values())}
    refs = tuple(r for r in old["refs"] if r["purpose"] in purposes)
    if not purposes or {r["purpose"] for r in refs} != purposes:
        return None
    return old["handoff_trigger"], views, refs


async def coordinate(router, facts, request, run, message, *, blocked=False, mixed=False):
    contacts = tuple(g for g in facts.goals if g in CONTACTS)
    limit = field_limit(message)
    separate = limit == "separate" and facts.purposes
    if blocked:
        result = request.clarify_orders()
        if not contacts or (not router.escalation_enabled and request.reads.beta.version != V010.version):
            return result
        # Only the independent contact may run. No order is selected or verified.
        goals = tuple((g.value, "clarify") for g in facts.goals if g not in CONTACTS)
        result = replace(result, goals=goals)
    elif (limit and not separate) or re.search("密码|支付凭证|支付证明", message):
        goals = tuple((g.value, "restricted") for g in facts.goals if g not in CONTACTS)
        result = replace(request.private_limit(), goals=goals or (("order_query", "restricted"),))
    elif contacts and not facts.purposes:
        state = request.state.model_copy(update={"protected": True})
        if request.order.switch:
            state = state.effective(request.reads.beta.clock(), invalidated=True)
        result = Outcome("guidance", state=state, switch=request.order.switch)
    elif facts.purposes and not router.billing_enabled:
        missing = dict.fromkeys((GOAL_BY_PURPOSE[p] for p in facts.purposes), "billing_unavailable")
        result = Outcome("unverified", status="failed", switch=request.order.switch,
                         reasons=tuple(missing.items()))
    else:
        try:
            result = await route_turn(router, facts, request, run)
        except ReadUnavailable:
            if request.pause.action not in {"resume", "resolve"} or not (mixed or contacts or separate):
                raise
            request.reads.discard_facts()
            goals = dict.fromkeys(GOAL_BY_PURPOSE[p] for p in request.pause.questions) or ("order_query",)
            reason = "billing_timeout" if request.reads.timed_out else "billing_unavailable"
            result = replace(Outcome.unavailable_resume(request.state),
                             reasons=tuple((goal, reason) for goal in goals))
        if separate:
            result = with_field_refusal(result, facts)
    reasons = dict(result.reasons)
    if result.kind == "timeout" and not reasons:
        reason = "billing_timeout" if request.reads.timed_out else "billing_unavailable"
        reasons = {goal: reason for goal, status in result.goals if status == "failed"}
    if (not contacts and result.kind == "answer" and "issuance" in facts.purposes
            and re.search(r"(一直|持续|仍然)(没|未)出票", message)):
        result = replace(result, guide=result.guide + "请从购票平台官方订单页核对出票进度。")
    formal = request.reads.beta.version == V010.version
    explicit = bool(contacts)
    timed_out = formal and (request.reads.timed_out or "billing_timeout" in reasons.values())
    check_difference = formal and result.kind == "answer" and (
        re.search("扣款|收到票|未出票|没出票", message) or {"payment", "issuance"} <= set(facts.purposes))
    if not (contacts or reasons or request.reads.beta.review_finding or timed_out or check_difference):
        return result
    verified, reviewable = await verified_states(router, request.reads, result, facts)
    manual = needs_review(request.reads, reviewable, facts.purposes)
    views = project(facts, message, verified, formal=formal)
    conflict = formal and any(row.get("gap") in {
        "charge", "delivery", "issue_difference", "payment_issuance"} for row in views)
    declined = re.search(r"(?:不想|不用|无需|不要|不必|别|不)转人工", message)
    if (manual or conflict or timed_out) and not contacts and not declined:
        contacts = (I.HUMAN_HANDOFF,)
    if manual and not contacts:
        return replace(result, guide=result.guide + "本次记录需要人工核验，请从购票平台官方订单页核对。")
    if not contacts and not reasons:
        return result
    trigger = ("timeout" if timed_out else "conflict" if conflict else "manual_review" if manual
               else "complaint" if I.COMPLAINT in contacts else "requested")
    previous_refs = ()
    if formal and explicit and not mixed and result.kind == "guidance" and not facts.restrictions:
        previous = await previous_summary(request, message)
        if previous:
            trigger, views, previous_refs = previous
    if manual:
        views += ({"reason_code": "manual_review"},)
    statuses = dict(result.goals)
    for goal in reasons:
        statuses[goal] = "failed"
    delivered = False
    async def authorize_delivery():
        reads = request.reads
        if previous_refs:
            await reads.verify_release(dict(kind="handoff", refs=previous_refs, required=previous_refs))
        elif reads.refs:
            await reads.verify_release(dict(kind=result.kind, **reads.projection(result.kind)))
        else:
            await reads.beta._authenticated()

    for item in router.plan(contacts):
        await authorize_delivery()
        done = (router.escalation_enabled and
                await router.dispatch(item, views, remaining=request.reads.deadline - monotonic()))
        delivered |= done
        if explicit or not formal:
            statuses[item.goal.value] = "completed" if done else "failed"
        if not done:
            reasons[item.goal.value] = "handoff_unavailable"
    guide = result.guide
    status = result.status
    if reasons:
        await authorize_delivery()
        code = next(iter(reasons.values()))
        fallback = await router.safe_fallback(code, remaining=request.reads.deadline - monotonic())
        guide += fallback or "本次服务暂时不可用，请稍后重试。"
        # The ticket check has already delivered its next required step.
        # A failed independent handoff must not discard the selected order.
        status = "partial" if result.ticket_confirmation or "completed" in statuses.values() else "failed"
    elif any(s != "completed" for s in statuses.values()) or result.status == "failed":
        status = "partial"
    station = None
    if delivered and result.kind == "answer" and statuses.get("order_query") == "completed":
        stations = {row["station_id"] for row in request.reads.parts if row["purpose"] == "order"}
        if len(stations) == 1:
            station, = stations
    return result.combined(status, retry=result.kind == "guidance", goals=tuple(statuses.items()),
                           summary=summarize(views) if delivered else (), channel_station=station,
                           handoff_trigger=trigger if formal and delivered else None,
                           handoff_refs=previous_refs if delivered else (),
                           guide=guide, reasons=tuple(reasons.items()))
