"""仅描述一个公开咨询任务。编号只来自目录，筛选条件只来自用户。"""
from dataclasses import dataclass
from datetime import date as calendar_date
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.intent_schema import TicketIntent, load_dictionary
from core.policy_conditions import PolicyConditions, REFUND_GOALS
from knowledge.contracts import POLICY_TYPES


@lru_cache(maxsize=1)
def _public_goals():
    return frozenset(i for i, definition in load_dictionary().items() if definition.group in {"program", "policy"})


class StateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    def values_set(self):
        return self.model_dump(exclude_none=True)


class Filters(StateModel):
    program_name: str | None = None
    artist: str | None = None
    program_type: str | None = None
    city: str | None = None
    venue_name: str | None = None
    date: str | None = None
    month_day: str | None = Field(default=None, exclude_if=lambda v: v is None, pattern=r"^\d\d-\d\d$")
    relative_date: str | None = None
    time_period: str | None = None
    price_fen: int | None = Field(default=None, strict=True, ge=0, lt=2**63)

    @field_validator("month_day")
    @classmethod
    def valid_month_day(cls, value):
        if value is not None:
            calendar_date.fromisoformat("2000-" + value)
        return value

    @field_validator("date")
    @classmethod
    def valid_date(cls, value):
        return calendar_date.fromisoformat(value).isoformat() if value is not None else None


class Resolved(StateModel):
    program_id: str | None = None
    station_id: str | None = None
    session_id: str | None = None
    tier_id: str | None = None

    @model_validator(mode="after")
    def check_parents(self):
        ids = [self.program_id, self.station_id, self.session_id, self.tier_id]
        if any(child and not parent for parent, child in zip(ids, ids[1:])):
            raise ValueError("业务编号缺少上级绑定")
        return self


class Source(StateModel):
    origin: Literal["user", "catalog", "selection"]
    request_id: str


CandidateKind = Literal["program", "station", "session", "tier"]


class CandidateSet(StateModel):
    kind: CandidateKind
    ordered_ids: tuple[str, ...] = Field(min_length=1)
    filters: Filters
    scope: Resolved
    source_request_id: str
    shown_at: float
    expires_at: float

    @model_validator(mode="after")
    def check_page(self):
        if self.shown_at >= self.expires_at or len(set(self.ordered_ids)) != len(self.ordered_ids):
            raise ValueError("候选有效期或编号错误")
        return self


class TicketConversationState(StateModel):
    schema_version: Literal[2] = 2
    revision: int = Field(default=0, ge=0)
    active_intent: TicketIntent | None = None
    policy_conditions: PolicyConditions | None = Field(default=None, exclude_if=lambda v: v is None)
    filters: Filters = Filters()
    resolved: Resolved = Resolved()
    candidates: CandidateSet | None = None
    awaiting_fields: tuple[str, ...] = ()
    sources: dict[str, Source] = Field(default_factory=dict)
    updated_at: float = 0

    @model_validator(mode="after")
    def check_task(self):
        if self.active_intent is not None and self.active_intent not in _public_goals():
            raise ValueError("当前任务仅限公开演出与政策咨询")
        if self.policy_conditions and self.active_intent not in POLICY_TYPES:
            raise ValueError("政策条件必须属于公开政策任务")
        if self.active_intent not in REFUND_GOALS and (
                "refund_scope" in self.awaiting_fields or self.policy_conditions and (
                    self.policy_conditions.refund_scope or self.policy_conditions.evaluation_mode != "rule")):
            raise ValueError("退票条件与当前任务不匹配")
        if set(self.awaiting_fields) - Filters.model_fields.keys() - {"selection", "refund_scope"}:
            raise ValueError("无效待补充字段")
        return self

    def legacy_v2_json(self):
        """导出 3.6 可读的 v2 数据。旧代码无法理解月日或政策补槽时重新收集条件。"""
        if (self.filters.month_day or self.candidates and self.candidates.filters.month_day
                or {"month_day", "refund_scope"}.intersection(self.awaiting_fields)):
            return TicketConversationState(revision=self.revision, updated_at=self.updated_at).model_dump_json()
        return self.model_dump_json(exclude={"policy_conditions"})


@dataclass(frozen=True)
class TurnDraft:
    state: TicketConversationState
    intent: TicketIntent
    request_id: str
    clarification: str = ""
    policy_omitted_time: frozenset[str] = frozenset()
