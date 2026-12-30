"""Verify a single alternative from public catalog rows, never from another answer."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from time import monotonic

from application.mixed_turn import Section
from application.private_order_policy import _current_evidence
from core.policy_conditions import PolicyConditions
from core.intent_schema import TicketIntent as I
from core.private_context import view_for
from knowledge.answer import CitationList, PolicyAnswerBuilder
from knowledge.query import KnowledgeScope, build_query
from ticketing.models import Status
from tooling.ticket.contracts import SessionRow, TierRow


def _rows(result, model):
    if result.status == Status.NOT_FOUND and not result.data:
        return []
    if result.status not in (Status.SUCCESS, Status.AMBIGUOUS) or not result.data:
        raise ValueError("unavailable catalog")
    return [model.model_validate(r) for r in result.data]


def amount(fen):
    return f"{fen // 100}.{fen % 100:02} 元"


def catalog(programs, choice):
    if not choice.program and not choice.session_id:
        return Section("clarify", choice.city + "，请指定演出项目或场次编号。", option=dict(city=choice.city))
    result = (programs.get_session(choice.session_id) if choice.session_id
              else programs.resolve_program_context(name=choice.program, city=choice.city))
    rows = _rows(result, SessionRow)
    matches = [row for row in rows if (not choice.program or row.name == choice.program)
               and (not choice.session_id or row.session_id == choice.session_id)
               and (not choice.city or row.city == choice.city)
               and (not choice.day or row.start_at[:10].endswith(choice.day))]
    if len(matches) != 1:
        label = choice.program + choice.city + (choice.day or choice.session_id)
        requested = dict(name=choice.program, city=choice.city, requested_day=choice.day)
        if not matches:
            return Section("unverified", label + "，目录未找到匹配场次。", option=requested)
        return Section("clarify", label + "有多个场次，请确认日期或场次。", option=requested)
    session, = matches
    option = session.model_dump(include={"name", "program_id", "station_id", "city", "session_id", "start_at"})
    line = f"{session.name} {session.city}站 {session.start_at[:16].replace('T', ' ')}"
    sources = (session.session_id + ":v1",)
    if not choice.price_requested:
        return Section("completed", line + "。", sources, option=option)
    try:
        tiers = _rows(programs.list_ticket_tiers(session.session_id), TierRow)
        if (any(t.session_id != session.session_id for t in tiers)
                or len({t.tier_id for t in tiers}) != len(tiers)):
            raise ValueError("inconsistent tier list")
    except (ValueError, TypeError, OSError, RuntimeError, KeyError):
        return Section("failed", line + "，票档信息暂时无法核验。", sources, option=option)
    selected = [t for t in tiers if t.session_id == session.session_id
                and (choice.tier_id or choice.price_fen is not None)
                and (not choice.tier_id or t.tier_id == choice.tier_id)
                and (choice.price_fen is None or t.price_fen == choice.price_fen)]
    if not selected and (choice.tier_id or choice.price_fen is not None):
        requested = choice.tier_id or amount(choice.price_fen) + "档"
        return Section("unverified", line + "，目录无匹配的 " + requested + "。", sources, option=option)
    if len(selected) != 1:
        return Section("clarify", line + "，请确认票档。", sources, option=option)
    tier, = selected
    option.update(tier_id=tier.tier_id, price_fen=tier.price_fen)
    sources += (tier.tier_id + ":v1",)
    line += "，票面单价 " + amount(tier.price_fen)
    if choice.invalid_budget:
        return Section("clarify", line + "。请明确两种方案共用的预算，单位为元，最多两位小数。", sources, option=option)
    if choice.needs_quantity or (choice.budget_fen is not None and not choice.quantity):
        return Section("clarify", line + "。请分别说明票数，张数须为正整数。", sources, option=option)
    if choice.quantity:
        total = choice.quantity * tier.price_fen
        option.update(quantity=choice.quantity, total_fen=total)
        line += f"，{choice.quantity} 张票面合计 {amount(total)}（未计折扣和其他费用）"
        if choice.budget_fen is not None:
            balance = choice.budget_fen - total
            option.update(budget_fen=choice.budget_fen, balance_fen=balance, within_budget=balance >= 0)
            if balance < 0:
                line += "，超出预算 " + amount(-balance)
            elif balance > 0:
                line += "，预算结余 " + amount(balance)
            else:
                line += "，刚好符合预算"
    return Section("completed", line + "。", sources, option=option)


async def entry_rule(router, retriever, side, at, deadline):
    data = side.option
    if not retriever or retriever.mode != "active" or "session_id" not in data:
        return None
    scope = KnowledgeScope(scope_level="station", program_id=data["program_id"],
                           station_id=data["station_id"], session_id=data["session_id"],
                           session_start_at=datetime.fromisoformat(data["start_at"]),
                           as_of=datetime.fromtimestamp(at, timezone.utc))
    if retriever.corpus.session_parents.get(scope.session_id) != (scope.station_id, scope.session_start_at):
        return None
    item, = router.plan((I.ENTRY_RULE,))
    fields = view_for(item.role, goal=item.goal, facts=data)
    if not await router.dispatch(item, (fields,), remaining=deadline - monotonic()):
        return None
    query = build_query(I.ENTRY_RULE, PolicyConditions(), scope,
                        program_name=data["name"], station_name=data["city"] + "站")
    found = await retriever.retrieve(query)
    decision = retriever.evaluator.evaluate(query, found)
    if not _current_evidence(retriever, found, decision):
        return None
    answer = PolicyAnswerBuilder.build(query, decision)
    if answer.status != "completed" or not answer.citations:
        return None
    entries = CitationList()
    text = "".join(entries.render(answer))
    return replace(side, line=side.line + text, option=dict(data, entry_status="completed"),
                   citations=tuple(ref.model_dump(mode="json") for ref in entries.entries.values()))


async def compare_side(router, programs, policy, choice, deadline, at):
    if choice is None:
        return Section("clarify", "请指定两个方案，并分别提供演出项目、站点、场次和所需票档。")
    item, = router.plan((I.PROGRAM_COMPARE,))
    fields = view_for(item.role, goal=item.goal, facts=dict(city=choice.city, date=choice.day))
    try:
        if await router.dispatch(item, (fields,), remaining=deadline - monotonic()):
            async with asyncio.timeout(min(3, deadline - monotonic())):
                side = await asyncio.to_thread(catalog, programs, choice)
            if not choice.entry:
                return side
            try:
                async with asyncio.timeout(min(15, deadline - monotonic())):
                    verified = await entry_rule(router, policy.retriever, side, at, deadline)
                if verified:
                    return verified
            except (ValueError, TypeError, OSError, RuntimeError, KeyError):
                pass
            return replace(side, line=side.line + "该场入场条件暂时无法核验。",
                           option=dict(side.option, entry_status="unverified"))
    except (ValueError, TypeError, OSError, RuntimeError, KeyError):
        pass
    return Section("failed", choice.program + choice.city + "，目录信息暂时无法核验。",
                   option=dict(name=choice.program, city=choice.city))


def remember(state, plan, rows, request_id, at):
    """Only an unambiguous, same-program pair supplies a selectable public page."""
    from core.compare_input import Comparison
    from core.ticket_state import CandidateSet, Filters, Resolved

    choices = [q.choice for q in plan.public if q.choice]
    sides = [row["option"] for row in rows if "option" in row]
    if len(choices) != 2 or len(sides) != 2:
        return state
    for i, side in enumerate(sides):
        if "session_id" in side:
            choices[i] = choices[i].model_copy(update=dict(
                program=side["name"], city=side["city"], day=side["start_at"][:10]))
    comparison = Comparison(choices=tuple(choices), shown_at=at)
    ids = tuple(s["session_id"] for s in sides if "session_id" in s)
    page = None
    if len(set(ids)) == 2 and sides[0]["program_id"] == sides[1]["program_id"]:
        page = CandidateSet(kind="session", ordered_ids=ids, source_request_id=request_id,
                            shown_at=at, expires_at=at + 600, filters=Filters(program_name=sides[0]["name"]),
                            scope=Resolved(program_id=sides[0]["program_id"]))
    return state.model_copy(update=dict(public_page=page, comparison=comparison))


def summary(left, right):
    """Compare like quantities only, using each completed side's own facts."""
    if any(side.status != "completed" or not side.option for side in (left, right)):
        return ""
    a, b = left.option, right.option
    lines = []
    for key, topic in (("total_fen", "票面合计"), ("price_fen", "票面单价")):
        if key in a and key in b:
            delta = b[key] - a[key]
            if delta:
                direction = "多" if delta > 0 else "少"
                lines.append(f"按{topic}计算，方案二比方案一{direction} {amount(abs(delta))}。")
            else:
                lines.append("两个方案的" + topic + "相同。")
            break
    if a.get("entry_status") == b.get("entry_status") == "completed" and left.citations == right.citations:
        lines.append("两场已核验的入场要求相同。")
    return "".join(lines)
