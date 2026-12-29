"""识别前只传当前任务摘要。执行端按角色单独投影，禁止拼接旧历史或整段原话。"""
import json
from typing import Literal

from core.intent_schema import IntentContext, TicketIntent, TicketIntentResult
from core.technical import TechnicalClue, technical_clues
from core.ticket_candidates import current_state
from core.ticket_skills.contracts import Advice
from core.ticket_state import StateModel, TicketConversationState, TurnDraft
from core.policy_conditions import PolicyConditions, policy_conditions
from knowledge.query import ScopeResolution
from knowledge.evidence import EvidenceDecision
from knowledge.retrieval import RetrievalResult

Role = Literal["program", "policy", "general"]


class RoleContext(StateModel):
    role: Role
    intent: TicketIntent
    secondary_intents: tuple[TicketIntent, ...]
    restrictions: tuple[str, ...]
    fields: dict[str, str | int]
    task_description: str = ""
    technical: tuple[TechnicalClue, ...] = ()
    guidance: tuple[Advice, ...] = ()
    conditions: tuple[PolicyConditions, ...] = ()
    resolutions: tuple[ScopeResolution, ...] = ()
    retrievals: tuple[RetrievalResult, ...] = ()
    decisions: tuple[EvidenceDecision, ...] = ()
    policy_active: bool = False

    @property
    def symptoms(self):
        return tuple(dict.fromkeys(s for clue in self.technical for s in clue.symptoms))

    @property
    def goals(self):
        return (self.intent, *self.secondary_intents)


def intent_context(previous: TicketConversationState, user_id: str, conv_id: str, *, now) -> IntentContext:
    state = current_state(previous, now)
    page = state.candidates
    summary = dict(filters=state.filters.values_set(), awaiting=state.awaiting_fields,
                   candidate_kind=page.kind if page else None)
    if state.policy_conditions:
        summary["policy"] = state.policy_conditions.model_dump(exclude_none=True)
    return IntentContext(user_id=user_id, conv_id=conv_id, active_intent=state.active_intent,
                         candidate_ids=page.ordered_ids if page else (),
                         state_version=f"ticket-v2:{state.revision}:{page.source_request_id if page else '-'}",
                         summary=json.dumps(summary, ensure_ascii=False)[:800])


def role_context(draft: TurnDraft, result: TicketIntentResult, role: Role, *,
                 goals: tuple[TicketIntent, ...] | None = None, message: str = "") -> RoleContext:
    state = draft.state
    goals = goals or (draft.intent, *result.secondary_intents)
    description = "、".join(goals)
    clues = ()
    conditions = ()
    if role == "general":
        fields = {}
        clues = tuple(clue for clue in technical_clues(message) if clue.goal in goals)
        for clue in clues:
            if clue.code:
                fields.setdefault("error_code", clue.code)
            if clue.scene:
                fields.setdefault("error_scene", clue.scene)
        symptoms = dict.fromkeys(s for clue in clues for s in clue.symptoms)
        description = "、".join([description, *symptoms])
    else:
        fields = state.filters.values_set() | state.resolved.values_set()
        if role == "policy":
            fields = {k: v for k, v in fields.items() if k in {
                "program_name", "city", "date", "month_day", "relative_date", "time_period", "venue_name",
                "program_id", "station_id", "session_id"}}
            # Program 可沿用原日期，Policy 换站只接受本轮给出的时间条件。
            for key in draft.policy_omitted_time:
                fields.pop(key, None)
            conditions = tuple(
                state.policy_conditions if goal == state.active_intent and state.policy_conditions
                else policy_conditions(goal, result.entities, message) for goal in goals)
            if result.entities.get("refund_conflict") or len(result.entities.get("refund_scope", ())) > 1:
                fields["refund_conflict"] = 1
            if conditions[0].refund_scope:
                fields["refund_scope"] = conditions[0].refund_scope
        else:
            # 只有本轮核验过的选择才是确认操作，不能把历史绑定当作再次选择。
            if page := state.candidates:
                source = state.sources.get(f"{page.kind}_id")
                if source and source.origin == "selection" and source.request_id == draft.request_id:
                    fields["selected_kind"] = page.kind
            for k in ("quantity", "budget_fen"):
                if result.entities.get(k):
                    fields[k] = result.entities[k][0]
    return RoleContext(role=role, intent=goals[0], fields=fields, task_description=description, technical=clues,
                       secondary_intents=goals[1:], restrictions=tuple(result.restrictions), conditions=conditions)
