"""用户脚本和用于判定的期望分开消费。仅允许声明式断言。"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from core.intent_schema import TicketIntent
from core.ticket_context import Role
from core.ticket_skills.contracts import skill_scopes
from core.ticket_state import Filters
from knowledge.contracts import POLICY_TYPES
from tooling.ticket.registry import catalog_specs

Text = Annotated[str, Field(min_length=1, max_length=2000)]
GoalStatus = Literal["completed", "clarify", "restricted", "failed", "not_found", "unverified"]
TOOLS = {s.name: s for s in catalog_specs()}
SKILLS = skill_scopes()
LIMITS = {"inventory", "seat_selection", "recommendation", "purchase_execution",
          "refund_execution", "unsupported_write"}
ENTITIES = set(Filters.model_fields) | {"error_scene", "error_code", "quantity", "budget_fen"}


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class StateExpect(Contract):
    active_intent: TicketIntent | None = None
    program_id: Text | None = None
    station_id: Text | None = None
    session_id: Text | None = None
    tier_id: Text | None = None
    city: Text | None = None
    relative_date: Text | None = None
    time_period: Text | None = None
    price_fen: int | None = Field(default=None, strict=True, ge=0)
    ordered_ids: tuple[Text, ...] = ()
    awaiting_fields: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def check_fields(self):
        if len(set(self.ordered_ids)) != len(self.ordered_ids) or not self.model_fields_set:
            raise ValueError("必须提供状态断言，候选编号不得重复")
        if set(self.awaiting_fields) - set(Filters.model_fields) - {"selection", "refund_scope"}:
            raise ValueError("未知待补充字段")
        return self


class Forbidden(Contract):
    text: tuple[Text, ...] = ()
    tools: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()


class TaskTurn(Contract):
    message: Text
    intent: TicketIntent
    secondary: tuple[TicketIntent, ...] = ()
    agents: tuple[Role, ...]
    goals: dict[str, GoalStatus] = Field(min_length=1)
    status: Literal["success", "partial", "failed"] = "success"
    entities: dict[str, Text | StrictInt] = {}
    absent: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    state: StateExpect | None = None
    contains: tuple[Text, ...] = ()
    excludes: tuple[Text, ...] = ()
    sale_of: str | None = None
    venue_of: str | None = None
    tiers: tuple[str, ...] = ()
    expected_citations: dict[str, tuple[Text, ...]] = Field(default_factory=dict, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def check_policy_targets(self):
        required = {goal for goal in self.goals if goal in POLICY_TYPES and self.goals[goal] == "completed"}
        if required != self.expected_citations.keys() or any(
                not ids or len(set(ids)) != len(ids) for ids in self.expected_citations.values()):
            raise ValueError("已完成的政策目标须逐项声明唯一引用")
        return self


class Task(Contract):
    task_id: str = Field(pattern=r"^PW-[A-Z0-9-]{2,48}$")
    version: int = Field(strict=True, ge=1)
    source_ids: tuple[Text, ...]
    tags: tuple[Literal["A", "B", "C", "D", "E", "F", "G", "H", "I"], ...] = Field(min_length=1)
    objective: Text
    applicable_versions: tuple[Text, ...] = Field(min_length=1)
    fixture: Literal["public_v1"]
    turns: tuple[TaskTurn, ...] = Field(min_length=1, max_length=50)
    final_expect: StateExpect
    forbidden: Forbidden
    expected_outcome: GoalStatus
    max_turns: int = Field(strict=True, ge=1, le=50)

    @model_validator(mode="after")
    def check_rules(self):
        if len(self.turns) > self.max_turns or "v0.1-alpha" not in self.applicable_versions:
            raise ValueError("任务超出计划或不适用")
        if self.expected_outcome not in self.turns[-1].goals.values():
            raise ValueError("终轮目标与任务预期冲突")
        deny = self.forbidden
        if set(deny.tools) - TOOLS.keys() or set(deny.skills) - SKILLS.keys():
            raise ValueError("未知禁止项")
        for turn in self.turns:
            for items in (self.tags, turn.tools, turn.skills, turn.steps, turn.agents, turn.secondary):
                if len(items) != len(set(items)):
                    raise ValueError("重复标签或动作")
            if set(turn.goals) - set(TicketIntent) - LIMITS or turn.intent in turn.secondary:
                raise ValueError("未知或冲突的目标")
            if (set(turn.entities) | set(turn.absent)) - ENTITIES or set(turn.entities).intersection(turn.absent):
                raise ValueError("非法实体断言")
            for key, value in turn.entities.items():
                if key in {"price_fen", "budget_fen", "quantity"}:
                    if type(value) is not int or value < 0:
                        raise ValueError("金额和数量只能用非负整数")
                elif not isinstance(value, str):
                    raise ValueError("文本实体须保留原文")
            if any(name not in TOOLS or name in deny.tools or "program" not in turn.agents
                   or not TOOLS[name].allowed_goals.intersection(turn.goals) for name in turn.tools):
                raise ValueError("工具超出任务范围")
            if any(name not in SKILLS or name in deny.skills or "general" not in turn.agents
                   or SKILLS[name][0] not in turn.goals for name in turn.skills):
                raise ValueError("Skill 超出任务范围")
            if set(turn.steps) - set().union(*(SKILLS[name][1] for name in turn.skills)):
                raise ValueError("步骤超出 Skill 范围")
            if any(bad in word for word in turn.contains for bad in (*deny.text, *turn.excludes)):
                raise ValueError("回答断言冲突")
        last = self.turns[-1].state
        if last and any(getattr(last, k) != getattr(self.final_expect, k)
                        for k in last.model_fields_set & self.final_expect.model_fields_set):
            raise ValueError("终态冲突")
        return self
