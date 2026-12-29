"""执行前生成独立草稿，执行失败时丢弃，不修改上轮对象。"""
import re
import time
from dataclasses import replace
from decimal import Decimal

from core.intent_schema import TicketIntent as I, TicketIntentResult
from core.intent_rules import ambiguous_station_follow_up
from core.ticket_candidates import current_state, reject_selection, select_candidate
from core.policy_conditions import policy_conditions
from knowledge.contracts import POLICY_TYPES
from core.ticket_state import Filters, Resolved, Source, TicketConversationState, TurnDraft

_PROJECT = {"program_name", "artist", "program_type"}
_DATES = {"date", "month_day", "relative_date"}
_SESSION = _DATES | {"time_period", "venue_name", "price_fen"}
_NEEDS_PROGRAM = {I.SALE_TIME, I.TICKET_PRICE, I.STATION_QUERY, I.VENUE_INFO}


def _changes(previous, entities, message):
    # 模型补充的原文可能恰好是订单号或支付描述，不能作为公开业务条件持久化。
    private_ids = tuple(str(v).casefold() for v in entities.get("order_id", ()) if v)
    entities = dict(entities)
    for key in (*_PROJECT, "city", "venue_name", "time_period"):
        entities[key] = [v for v in entities.get(key, ()) if isinstance(v, str)
                         and not any(token in v.casefold() for token in private_ids)
                         and not re.search(r"订单|扣款|已支付|支付成功|手机号|身份证号|\d{7,}|[\r\n]", v)]
    conflicts = tuple(k for k in Filters.model_fields if len(entities.get(k, [])) > 1)
    supplied = {k: entities[k][0] for k in Filters.model_fields if entities.get(k) and k not in conflicts}
    cleared = set(entities.get("corrected_fields", [])) | set(conflicts)
    if "price_fen" in previous.awaiting_fields:
        amount = re.fullmatch(r"([0-9]{1,16}(?:\.[0-9]{1,2})?)\s*(?:元|块)?", message.strip())
        if amount:
            supplied["price_fen"] = int(Decimal(amount[1]) * 100)
    if re.fullmatch(r"(?:价格不限|不限价格|所有价位)[。！!？?]*", message.strip()):
        cleared.add("price_fen")
    # 无“档”的金额在 3.1 是通用金额，仅在明确修改已有票价时作为价格使用。
    if (previous.filters.price_fen is not None and "amount_fen" in cleared and "price_fen" not in supplied
            and not any(word in message for word in ("支付", "付款", "扣款", "订单", "退款"))):
        cleared.add("price_fen")
        if len(entities.get("amount_fen", [])) == 1:
            supplied["price_fen"] = entities["amount_fen"][0]
    return supplied, cleared, conflicts


def _merge(previous, goal, group, supplied, cleared, request_id, message, entities):
    fields = previous.filters.values_set()
    ids = previous.resolved.values_set()
    omitted_time = frozenset()
    changed = cleared | {k for k, v in supplied.items() if v != fields.get(k)}
    # 首次补齐缺失的项目时，应保留已明确的城市和价格。
    completing_name = (group == "policy" and "program_name" in previous.awaiting_fields
                       and not previous.resolved.program_id and "program_name" in supplied)
    if changed & _PROJECT and not completing_name and (previous.resolved.program_id or changed & _PROJECT & fields.keys()):
        fields.clear()
        ids.clear()
    elif "city" in changed:
        if (fields.get("city") or ids.get("station_id")) and not re.search("同一天|同日|还是那天", message):
            inherited = ((_DATES | {"time_period"}) & fields.keys()) - supplied.keys()
            if group == "policy":
                for key in inherited:
                    fields.pop(key, None)
            else:
                omitted_time = frozenset(inherited)
        fields.pop("venue_name", None)
        ids = {k: v for k, v in ids.items() if k == "program_id"}
    elif changed & _SESSION:
        ids.pop("tier_id", None)
        ids.pop("session_id", None)

    if _DATES & supplied.keys():
        for key in _DATES:
            fields.pop(key, None)
    for key in cleared:
        fields.pop(key, None)
    fields.update(supplied)
    if group == "policy" or (goal == I.TICKET_PRICE and "price_fen" not in supplied):
        fields.pop("price_fen", None)
        ids.pop("tier_id", None)

    sources = {k: v for k, v in previous.sources.items() if k in fields or k in ids}
    sources.update({k: Source(origin="user", request_id=request_id) for k in supplied if k in fields})
    conditions = None
    if group == "policy":
        conditions = policy_conditions(goal, entities, message, previous_goal=previous.active_intent,
                                       previous=previous.policy_conditions)
    state = previous.model_copy(update=dict(active_intent=goal, filters=Filters(**fields), policy_conditions=conditions,
                                            resolved=Resolved(**ids), sources=sources, awaiting_fields=()))
    return state, omitted_time


def _ask(draft, reason, fields):
    return replace(draft, clarification=reason, state=draft.state.model_copy(update=dict(awaiting_fields=fields)))


def prepare_turn(previous: TicketConversationState, result: TicketIntentResult,
                 message: str, request_id: str, *, programs=None, now=None) -> TurnDraft:
    now = time.time() if now is None else now
    previous = current_state(previous, now)
    goal, reason = result.intent, result.clarification_reason
    if "switch" in result.dialogue_acts or re.search(r"换一?个问题|新的问题", message):
        previous = TicketConversationState(revision=previous.revision)
    # 明确询问平台一般要求时不能沿用特定演出范围。
    if goal == I.REAL_NAME_RULE and re.search(r"平台|通用|一般", message) and not (
            result.entities.get("program_name") or result.entities.get("city")):
        previous = TicketConversationState(revision=previous.revision)
    entities = result.entities
    supplied, cleared, conflicts = _changes(previous, entities, message)
    if entities.get("invalid_date"):
        if goal == I.OTHER and previous.active_intent:
            goal = previous.active_intent
        if goal == I.OTHER:
            return TurnDraft(previous, goal, request_id, "invalid_date")
        # 无效日期不能沿用旧日期，也不能丢掉用户同时明确纠正的其他字段。
        cleared.update(_DATES)
        for key in _DATES:
            supplied.pop(key, None)
    if (previous.active_intent in POLICY_TYPES and goal == I.OTHER and reason == "invalid_reference"
            and ("city" in supplied or "program_name" in supplied)):
        goal = previous.active_intent
    if ("refund_scope" in previous.awaiting_fields and entities.get("refund_scope")
            and goal in {I.OTHER, I.REFUND_RULE} and previous.active_intent in {I.REFUND_RULE, I.REFUND_FEE_RULE}):
        goal, reason = previous.active_intent, ""
    if previous.active_intent and goal == I.OTHER and reason in {"", "unclear_goal"} and (
            set(previous.awaiting_fields) & supplied.keys() or "price_fen" in cleared):
        goal, reason = previous.active_intent, ""
    if re.fullmatch(r"谢谢[你您]?[。！!]*", message.strip()):
        return TurnDraft(previous, I.GREETING, request_id)
    if goal in {I.GREETING, I.FEEDBACK, I.OTHER}:
        return TurnDraft(previous, goal, request_id, reason)
    if result.intent_group not in {"program", "policy"} and goal != previous.active_intent:
        return TurnDraft(TicketConversationState(revision=previous.revision), goal, request_id, reason)

    group = "policy" if goal in POLICY_TYPES else result.intent_group
    if (group == "policy" and (previous.filters.city or previous.resolved.station_id)
            and not supplied and not entities.get("candidate_index") and not entities.get("candidate_offset")
            and ambiguous_station_follow_up(message)):
        cleared.add("city")
    if group == "policy" and "month_day" in cleared:
        cleared.update(_DATES)
    if len(_DATES & supplied.keys()) > 1:
        cleared.update(_DATES)
        supplied = {k: v for k, v in supplied.items() if k not in _DATES}
        conflicts = (*conflicts, "date")
    state, omitted_time = _merge(previous, goal, group, supplied, cleared, request_id, message, entities)
    state = current_state(state, now)
    draft = TurnDraft(state, goal, request_id, reason, policy_omitted_time=omitted_time)
    if entities.get("invalid_date") or (group == "policy" and re.search("同一天|同日|还是那天", message)
                                       and not _DATES.intersection(state.filters.values_set())):
        return _ask(draft, "invalid_date", ("date",))
    if "candidate_index" in cleared:
        draft = replace(draft, state=reject_selection(state, entities))
        if not entities.get("candidate_index"):
            return _ask(draft, "invalid_reference", ("selection",) if draft.state.candidates else ())
    if "city" in cleared and not state.filters.city:
        return _ask(draft, "missing_city", ("city",))
    if "date" in cleared and not _DATES.intersection(state.filters.values_set()):
        return _ask(draft, "invalid_date", ("date",))
    if conflicts:
        return _ask(draft, "conflicting_filters", conflicts)
    # 指代本身可以补齐项目，例如在演出列表之后问“第二个什么时候开售”。
    if entities.get("candidate_index") or entities.get("candidate_offset"):
        # 原列表可以带票档。按展示时的全部筛选复核序号，随后只带入已核验的项目、站点和场次。
        page = previous.candidates
        if (group == "policy" and page and page.filters.price_fen is not None
                and "price_fen" not in cleared | supplied.keys()
                and page.filters.model_copy(update={"price_fen": None}) == state.filters
                and page.scope.values_set().items() <= state.resolved.values_set().items()):
            selected = select_candidate(replace(draft, state=previous), programs, entities, now)
            if selected.clarification:
                return replace(draft, clarification=selected.clarification)
            selected_ids = selected.state.resolved.model_copy(update={"tier_id": None})
            sources = state.sources | {k: selected.state.sources[k] for k in selected_ids.values_set()}
            return replace(draft, state=state.model_copy(update={"resolved": selected_ids, "sources": sources}))
        return select_candidate(draft, programs, entities, now)
    if goal in _NEEDS_PROGRAM and not (state.filters.program_name or state.resolved.program_id):
        return _ask(draft, "missing_program", ("program_name",))
    return draft
