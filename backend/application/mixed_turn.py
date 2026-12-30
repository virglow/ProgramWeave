"""Read independent public facts without exposing a private cursor or session."""
import asyncio
import re
from collections import Counter
from dataclasses import dataclass, replace
from time import monotonic

from application.handoff_turn import coordinate
from core.intent_schema import TicketIntent as I
from core.private_context import view_for
from core.ticket_candidates import present, select_candidate
from core.ticket_state import CandidateSet, Filters, TicketConversationState, TurnDraft
from ticketing.models import Status
from tooling.ticket.contracts import SessionRow


@dataclass(frozen=True)
class Section:
    status: str
    line: str
    sources: tuple = ()
    destination: str = ""
    route: str = ""
    citations: tuple = ()
    page: CandidateSet | None = None
    recognition: dict | None = None
    option: dict | None = None


def sessions(programs, fields, at):
    if not fields.get("program_name"):
        return Section("clarify", "请补充演出项目以便查询场次。")
    filters = Filters(**fields)
    result = programs.resolve_program_context(name=filters.program_name, city=filters.city or "")
    if result.status == Status.NOT_FOUND:
        return Section("unverified", "没有查到匹配场次。")
    if result.status not in (Status.SUCCESS, Status.AMBIGUOUS):
        raise ValueError
    ids = tuple(row["session_id"] for row in result.data)
    state = TicketConversationState(active_intent="session_query", filters=filters)
    listing = present(TurnDraft(state, "session_query", "public"), programs, "session", ids, now=at)
    line = "\n".join(("演出场次", *listing.lines, "请说明要查看第几场演出。"))
    return Section("completed", line, tuple(i + ":v1" for i in ids), page=listing.state.candidates)


def venue(programs, fields):
    city, name, venue_name = (fields.get(k) for k in ("city", "program_name", "venue_name"))
    ask = Section("clarify", "请补充演出项目或场馆名称。")
    if venue_name:
        result = programs.venue_sessions(venue_name=venue_name)
    elif name:
        result = programs.resolve_program_context(name=name, city=city or "")
    elif city:
        result, count = programs.city_venues(city=city)
        if count != len(result.data):
            raise ValueError
    else:
        return ask
    if result.status == Status.NOT_FOUND and not result.data:
        return Section("unverified", "没有查到匹配的公开场馆。")
    if result.status not in (Status.SUCCESS, Status.AMBIGUOUS) or not result.data:
        raise ValueError
    rows = [SessionRow.model_validate(row) for row in result.data]
    if any(city and r.city != city or name and r.name != name or venue_name and r.venue_name != venue_name
           for r in rows) or len({r.session_id for r in rows}) != len(rows):
        raise ValueError
    places = {(r.venue_name, r.venue_address) for r in rows}
    if len(places) != 1:
        return ask
    place, address = places.pop()
    return Section("completed", f"{place}，{address}。", tuple(r.session_id + ":v1" for r in rows), place)


def select_session(programs, page, position, at):
    state = TicketConversationState(active_intent="session_query", filters=page.filters,
                                    resolved=page.scope, candidates=page)
    draft = TurnDraft(state, "session_query", "public")
    chosen = select_candidate(draft, programs, {"reference_type": ["session"],
                                               "candidate_index": [position]}, at)
    if chosen.clarification:
        return Section("clarify", "请重新查询场次后选择。")
    target = chosen.state.resolved.session_id
    shown = present(draft, programs, "session", (target,), now=at)
    return Section("completed", f"第{position}场 " + shown.lines[0].partition(". ")[2], (target + ":v1",))


async def public(router, programs, travel, policy, question, deadline, at, page=None):
    try:
        return await lookup(router, programs, travel, policy, question, deadline, at, page)
    except (ValueError, TypeError, KeyError, OSError, AttributeError, RuntimeError):
        topic = {I.REFUND_RULE: "退票规则", I.SESSION_QUERY: "演出场次"}.get(question.goal, "场馆信息")
        return Section("failed", topic + "暂时无法核验。")


async def lookup(router, programs, travel, policy, question, deadline, at, page=None):
    if not question.fields:
        return Section("clarify", "请补充可核对的演出项目、站点或场馆名称。")
    item, = router.plan((question.goal,))
    facts = dict(question.fields)
    position = facts.get("position")
    if position is not None:
        if not page or page.kind != "session" or not 1 <= position <= len(page.ordered_ids):
            return Section("clarify", "请重新查询场次后选择。")
        facts = {"session_id": page.ordered_ids[position - 1]}
    fields = view_for(item.role, goal=question.goal, facts=facts)
    limit = min(deadline, monotonic() + 15)
    if await router.dispatch(item, (fields,), remaining=limit - monotonic()):
        if question.goal == I.SESSION_QUERY:
            async with asyncio.timeout(min(3, limit - monotonic())):
                if position is not None:
                    return await asyncio.to_thread(select_session, programs, page, position, at)
                return await asyncio.to_thread(sessions, programs, fields, at)
        if question.goal == I.REFUND_RULE:
            if not policy:
                raise ValueError
            if fields.keys() != {"city", "program_name"}:
                return Section("clarify", "请补充退票规则对应的项目和站点。")
            async with asyncio.timeout(min(3, limit - monotonic())) as timer:
                answer = await policy.public_lookup(**fields, at=at)
            if timer.expired():
                raise TimeoutError
            if not answer["citations"]:
                return Section("unverified", "本站退票规则暂时无法核验。")
            return Section("completed", answer["response"], citations=tuple(answer["citations"]))
        async with asyncio.timeout(min(3, limit - monotonic())):
            section = await asyncio.to_thread(venue, programs, fields)
        if not question.travel or not section.destination:
            return section
        if travel:
            try:
                async with asyncio.timeout(min(3, limit - monotonic())) as timer:
                    route = await travel(destination=section.destination)
                if not timer.expired() and route == "walk":
                    return replace(section, route="clarify", sources=(*section.sources, "walk:v1"),
                                   line=section.line + "模拟步行指引：到达场馆后按入口标识步行。请补充出发点以便核对路线。")
            except (OSError, ValueError, TypeError, RuntimeError):
                pass
        return replace(section, route="failed", line=section.line + "路线暂时无法核验。")
    raise ValueError


async def execute(flow, plan, router, facts, request, run):
    async def private():
        if not plan.private:
            from application.private_turn import Outcome
            return Outcome("guidance", state=request.state.model_copy(update={"protected": True}))
        branch = replace(request, mixed_branch=True)
        return await coordinate(router, facts, branch, run, plan.private, blocked=plan.blocked, mixed=True)

    deadline = request.reads.deadline
    at = request.reads.beta.clock()
    page = request.state.effective(at).public_page
    if page and (not request.admitted or request.admitted[1] != page.source_request_id):
        page = None
    tasks = [asyncio.create_task(private())]
    for q in plan.public:
        if q.goal == "weather":
            branch = flow.weather.lookup(flow.programs, dict(q.fields), at, deadline)
        elif q.goal == I.PROGRAM_COMPARE:
            from application.compare_turn import compare_side
            branch = compare_side(router, flow.programs, flow.policy, q.choice, deadline, at)
        elif q.text or q.goal == I.SERVICE_GUIDE:
            branch = flow.public_queries.answer(q, deadline, request.reads.request)
        else:
            source = page if "position" in dict(q.fields) else None
            branch = public(router, flow.programs, flow.travel, flow.policy, q, deadline, at, source)
        tasks.append(asyncio.create_task(branch))
    try:
        base, *sections = await asyncio.gather(*tasks, return_exceptions=True)
        if isinstance(base, BaseException):
            raise base
        for i, section in enumerate(sections):
            if isinstance(section, asyncio.CancelledError):
                choice = plan.public[i].choice
                option = dict(name=choice.program, city=choice.city) if choice else None
                sections[i] = Section("failed", "该项查询中断，暂时无法核验。", option=option)
            elif isinstance(section, BaseException):
                raise section
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return base, sections


def combine(plan, base, sections, request_id, *, private_goals=(), offset=0):
    """Assemble a delivery from completed branches without repeating either read."""
    goals = dict(base.goals)
    if base.kind in {"target", "locate", "relocate", "resume_conflict"} and not goals and not private_goals:
        goals["order_query"] = "clarify"
    for goal in private_goals:
        goals.setdefault(goal.value, "clarify")
    parts = [(plan.position, None)] if plan.private else []
    metadata = []
    for goal in dict.fromkeys(name for name, _ in plan.positions):
        indices = [i for name, i in plan.positions if name == goal]
        metadata.append(dict(goal=goal, index=indices[0], occurrences=[i + 1 for i in indices]))
    sources = []
    citations = []
    seen = Counter()
    alternatives = []
    for q, section in zip(plan.public, sections, strict=True):
        if section.page:
            page = section.page.model_copy(update={"source_request_id": request_id})
            base = replace(base, state=base.state.model_copy(update={"public_page": page}))
        seen[q.code] += 1
        suffix = f"_{seen[q.code]}" if seen[q.code] > 1 else ""
        goals[q.code + suffix] = section.status
        if section.route:
            goals['travel' + suffix] = section.route
        line = section.line
        if section.citations:
            line = re.sub(r"\[(\d+)\]", lambda m: f"[{int(m[1])+offset}]", line)
            citations.extend(dict(row, index=row["index"]+offset) for row in section.citations)
            offset += len(section.citations)
        heading = "公开信息"
        if q.choice:
            from application.compare_turn import summary
            heading = "方案二" if alternatives else "方案一"
            if alternatives and (note := summary(alternatives[0], section)):
                line += "\n" + note
            alternatives.append(section)
        parts.append((q.index, heading + " · " + line))
        fields = dict(q.fields)
        label = "".join(fields.get(k, "") for k in ("program_name", "city", "venue_name", "tier", "technical"))
        if "position" in fields:
            label = f"第{fields['position']}场"
        occurrences = [i + 1 for i in q.occurrences]
        metadata.append(dict(goal=q.code + suffix, label=label, index=q.index, occurrences=occurrences,
                             citations=list(range(offset - len(section.citations) + 1, offset + 1))))
        if section.recognition:
            metadata[-1]["recognition"] = section.recognition
        if section.option is not None:
            row = metadata[-1]
            row.update(label=section.option.get("name", "") + section.option.get("city", ""),
                       option=dict(section.option, sources=list(section.sources), status=section.status,
                                   citations=row["citations"]))
            if "entry_status" in section.option:
                goals["entry_rule" + suffix] = section.option["entry_status"]
                metadata.append(dict(goal="entry_rule" + suffix, label=row["label"], index=q.index,
                                     occurrences=occurrences, citations=row["citations"]))
        if section.route:
            metadata.append(dict(goal="travel" + suffix, label=label, index=q.index,
                                 occurrences=occurrences, citations=[]))
        sources.extend(section.sources)
    status = base.status
    if "completed" in goals.values() and set(goals.values()) != {"completed"}:
        status = "partial"
    elif "failed" in goals.values() and not base.ticket_confirmation:
        status = "failed"
    elif not plan.private and "completed" not in goals.values():
        status = "partial"
    if goals.get("refund_status") == "failed":
        base = replace(base, guide="退款进度未知。" + base.guide)
    return base.combined(status, goals=tuple(goals.items()),
                         target_order=tuple(dict(row, private_index=plan.position) for row in metadata),
                         sections=tuple(line for _, line in sorted(parts)), sources=tuple(sources),
                         citations=tuple(citations))
