"""只从核验后的目录名称和固定政策词构建查询，不传入用户原话。"""
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from core.intent_schema import TicketIntent as I
from core.policy_conditions import PolicyConditions
from knowledge.contracts import FrozenModel, POLICY_TYPES, TYPE_NAMES


class KnowledgeScope(FrozenModel):
    scope_level: Literal["platform", "program", "station"]
    program_id: str | None = Field(default=None, pattern=r"^P[0-9]+$")
    station_id: str | None = Field(default=None, pattern=r"^ST[0-9]+$")
    session_id: str | None = Field(default=None, pattern=r"^S[0-9]+$")
    session_start_at: AwareDatetime | None = None
    as_of: AwareDatetime

    @model_validator(mode="after")
    def consistent(self):
        level = "station" if self.station_id else "program" if self.program_id else "platform"
        if (level != self.scope_level or self.station_id and not self.program_id
                or self.session_id and not self.station_id
                or bool(self.session_id) != bool(self.session_start_at)):
            raise ValueError("知识范围缺少上级或场次时间")
        return self


def query_types(goal, conditions):
    scope = conditions.refund_scope
    if goal == I.REFUND_RULE and scope:
        return (scope + "_refund",)
    if goal == I.REFUND_FEE_RULE and scope:
        return ("refund_fee", scope + "_refund")
    return POLICY_TYPES[goal]


class PolicyQuery(FrozenModel):
    goal: I
    policy_types: tuple[str, ...]
    conditions: PolicyConditions
    scope: KnowledgeScope
    query_text: str = Field(min_length=1)
    program_name: str = ""
    station_name: str = ""

    @model_validator(mode="after")
    def consistent(self):
        if self.goal not in POLICY_TYPES or self.policy_types != query_types(self.goal, self.conditions):
            raise ValueError("政策目标和知识类型不匹配")
        if self.conditions.evaluation_mode == "session_condition" and not self.scope.session_id:
            raise ValueError("场次条件判断缺少场次")
        return self


class ScopeResolution(FrozenModel):
    goal: I
    status: Literal["ready", "clarify", "not_found", "failed"]
    query: PolicyQuery | None = None
    missing: Literal["program_name", "city", "date", "selection", "refund_scope"] | None = None
    session_ids: tuple[str, ...] = ()
    program_id: str | None = None
    station_id: str | None = None
    error_code: str = ""
    retryable: bool = False

    @model_validator(mode="after")
    def consistent(self):
        if ((self.status == "ready") != bool(self.query) or (self.status == "clarify") != bool(self.missing)
                or (self.missing == "selection") != bool(self.session_ids)
                or self.station_id and not self.program_id
                or self.query and (self.goal, self.program_id, self.station_id) != (
                    self.query.goal, self.query.scope.program_id, self.query.scope.station_id)):
            raise ValueError("定位结果不一致")
        return self


_SUBJECT_TEXT = {
    "general": "", "passport": "护照 证件要求", "purchase_limit": "限购数量", "child_ticket": "儿童购票",
    "entry_document": "入场证件", "entry_time": "检票时间", "postponement": "延期",
    "entry_time_change": "检票时间调整", "advance_time": "提前时间要求", "cancellation": "演出取消",
    "identity_document": "购票证件", "ticket_collection": "取票方式", "order_cancellation": "订单取消规则",
}


def build_query(goal, conditions, scope, *, program_name="", station_name=""):
    types = query_types(goal, conditions)
    topic = TYPE_NAMES[types[0]]
    if goal == I.REFUND_FEE_RULE and conditions.refund_scope:
        topic = TYPE_NAMES[types[1]] + "手续费"
    detail = _SUBJECT_TEXT[conditions.subject]
    if conditions.evaluation_mode == "session_condition":
        detail = "提前时间要求"
    text = " ".join(filter(None, (program_name, station_name, topic, detail)))
    return PolicyQuery(goal=goal, policy_types=types, conditions=conditions, scope=scope, query_text=text,
                       program_name=program_name, station_name=station_name)
