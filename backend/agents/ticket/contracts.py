"""路由决策各字段只描述本轮，不作为跨轮的业务状态。"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from core.intent_schema import TicketIntent
from core.ticket_context import Role, RoleContext
from core.ticket_skills.executor import SkillTurn
from core.ticket_state import CandidateKind, Filters
from knowledge.answer_contracts import PolicyAnswer, PolicyCitation
from knowledge.query import ScopeResolution
from knowledge.evidence import EvidenceDecision
from knowledge.retrieval import RetrievalResult
from tooling.ticket.executor import ToolTurn


@dataclass(frozen=True)
class RoleAssignment:
    role: Role
    goals: tuple[TicketIntent, ...]


@dataclass(frozen=True)
class TicketRoutingDecision:
    primary_intent: TicketIntent
    secondary_intents: tuple[TicketIntent, ...]
    assignments: tuple[RoleAssignment, ...]
    clarifications: tuple[tuple[TicketIntent, str], ...]
    blocked: tuple[TicketIntent, ...]
    restrictions: tuple[str, ...]
    execution_mode: Literal["single", "parallel", "clarify", "restricted"]
    routing_reason: str
    routing_confidence: float

    @property
    def primary_agent(self) -> Role:
        return self.assignments[0].role if self.assignments else "general"

    @property
    def supporting_agents(self) -> tuple[Role, ...]:
        return tuple(a.role for a in self.assignments[1:])


@dataclass(frozen=True)
class CandidateResult:
    kind: CandidateKind
    shown_ids: tuple[str, ...] | None = None


@dataclass(frozen=True)
class PolicyEvidence:
    goal: TicketIntent
    reference: str
    text: str
    program_id: str | None
    station_id: str | None
    valid_from: datetime
    expires_at: datetime

    def applies(self, goal, fields, now):
        return (self.goal == goal and bool(self.reference.strip() and self.text.strip())
                and self.valid_from <= now < self.expires_at
                and (not self.station_id or bool(self.program_id))
                and self.program_id == fields.get("program_id")
                and self.station_id == fields.get("station_id"))


@dataclass(frozen=True)
class GoalResult:
    goal: TicketIntent
    status: Literal["completed", "clarify", "restricted", "failed", "not_found", "unverified"]
    fact: str = ""
    candidate: CandidateResult | None = None
    missing: str = ""
    error_code: str = ""
    retryable: bool = False
    evidence: PolicyEvidence | None = None
    answer: PolicyAnswer | None = None


@dataclass(frozen=True)
class TicketAgentResult:
    role: Role
    outcomes: tuple[GoalResult, ...]


@dataclass(frozen=True)
class TicketExecution:
    results: tuple[TicketAgentResult, ...] = ()
    trusted: dict[TicketIntent, PolicyEvidence | None] = field(default_factory=dict)
    actual: tuple[Role, ...] = ()
    program_facts: dict[TicketIntent, GoalResult] = field(default_factory=dict)
    scopes: tuple[ScopeResolution, ...] = ()
    retrievals: tuple[RetrievalResult, ...] = ()
    decisions: tuple[EvidenceDecision, ...] = ()
    decision_ms: tuple[float, ...] = ()
    policy_active: bool = False


@dataclass(frozen=True)
class TicketRequest:
    request_id: str
    group: str
    _views: dict[Role, RoleContext]
    decision: TicketRoutingDecision
    tools: ToolTurn
    skills: SkillTurn

    def for_role(self, role: Role) -> RoleContext:
        return self._views[role].model_copy(deep=True)


@dataclass(frozen=True)
class TicketReply:
    text: str
    kind: CandidateKind | None = None
    shown_ids: tuple[str, ...] | None = None
    status: Literal["success", "partial", "failed"] = "success"
    retryable: bool = False
    error_code: str | None = None
    awaiting_fields: tuple[str, ...] = ()
    goal_status: dict[str, str] = field(default_factory=dict)
    fallback_reasons: dict[Role | Literal["selection"], str] = field(default_factory=dict)
    actual_agents: tuple[Role, ...] = ()
    knowledge_used: bool = False
    scopes: tuple[ScopeResolution, ...] = ()
    policy_candidates: bool = False
    citations: tuple[PolicyCitation, ...] = ()
    policy_answers: tuple[dict, ...] = ()

    def __post_init__(self):
        if self.kind and self.error_code == "not_found":
            raise ValueError("无匹配结果时不能指定绑定")
        if self.shown_ids is not None and not self.kind:
            raise ValueError("展示列表缺少类型")
        if self.awaiting_fields and (self.kind or not set(self.awaiting_fields) <= (
                Filters.model_fields.keys() | {"refund_scope"})):
            raise ValueError("只能追问当前公开任务的筛选条件")
