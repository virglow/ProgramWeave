"""只描述可发布的模拟条款。意图与知识类型相互独立。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Annotated, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


POLICY_TYPES = MappingProxyType({
    "purchase_rule": ("purchase_limit",),
    "real_name_rule": ("real_name",),
    "attendee_change": ("attendee_change",),
    "entry_rule": ("entry",),
    "ticket_credential": ("ticket_credential",),
    "refund_rule": ("refund_general", "full_refund", "partial_refund"),
    "refund_fee_rule": ("refund_fee",),
    "reschedule_rule": ("reschedule",),
    "event_change": ("event_change",),
})
TYPE_NAMES = MappingProxyType({
    "purchase_limit": "购票限制", "real_name": "实名购票", "attendee_change": "观演人修改",
    "entry": "入场要求", "ticket_credential": "票务凭证", "refund_general": "一般退票",
    "full_refund": "整单退票", "partial_refund": "部分退票", "refund_fee": "退票手续费",
    "reschedule": "改签", "event_change": "演出变更公告",
})

RuleId = Annotated[str, Field(pattern=r"^RULE-[A-Z0-9]+(?:-[A-Z0-9]+)*$")]
NonEmpty = Annotated[str, Field(min_length=1)]


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)


class Manifest(FrozenModel):
    corpus_id: Literal["ticket_policy"]
    corpus_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    schema_version: int = Field(ge=1, le=1)
    seed_version: Literal["v1"]
    simulated: bool
    timezone: Literal["Asia/Shanghai"]
    base_count: int = Field(gt=0)
    extension_count: int = Field(ge=0)
    total_count: int = Field(gt=0)


class Descriptive(FrozenModel):
    pass


class Permission(FrozenModel):
    allowed: bool


class Refund(Permission):
    min_hours: int | None = Field(ge=0)

    @model_validator(mode="after")
    def check_window(self):
        if self.allowed != (self.min_hours is not None):
            raise ValueError("允许退票时需声明小时数，禁止退票时不设时间窗口")
        return self


class PurchaseLimit(FrozenModel):
    limit_per_id: int = Field(gt=0)


class Fee(FrozenModel):
    refund_scope: Literal["full", "partial"]
    rate_bps: int = Field(ge=0, le=10000)
    fee_base: Literal["refundable_ticket_amount"]


_CONDITIONS = {
    "purchase_limit": PurchaseLimit, "full_refund": Refund, "partial_refund": Refund,
    "refund_fee": Fee, "attendee_change": Permission, "reschedule": Permission,
}


class PolicyChunk(FrozenModel):
    document_id: str = Field(pattern=r"^POL[0-9]{3,}$")
    chunk_id: str = Field(pattern=r"^POL[0-9]{3,}-[0-9]{2,}$")
    rule_id: RuleId
    title: NonEmpty
    policy_type: str
    version: int = Field(gt=0)
    source: NonEmpty
    simulated: bool
    scope_level: Literal["platform", "program", "station"]
    program_id: NonEmpty | None
    station_id: NonEmpty | None
    applicable_session_ids: tuple[NonEmpty, ...]
    effective_from: datetime
    effective_to: datetime
    content: NonEmpty
    conditions: PurchaseLimit | Refund | Permission | Fee | Descriptive
    overrides_rule_id: RuleId | None

    @field_validator("effective_from", "effective_to", mode="before")
    @classmethod
    def parse_instant(cls, value):
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime) or value.utcoffset() != timedelta(hours=8):
            raise ValueError("政策时间需要明确的东八区时区")
        return value

    @field_validator("applicable_session_ids", mode="before")
    @classmethod
    def unique_sessions(cls, values):
        if isinstance(values, list):
            values = tuple(values)
        if isinstance(values, tuple) and all(isinstance(v, str) for v in values):
            clean = tuple(sorted(v.strip() for v in values))
            if len(set(clean)) != len(clean):
                raise ValueError("场次重复")
            return clean
        return values

    @model_validator(mode="after")
    def check_policy(self):
        if not self.simulated or not self.chunk_id.startswith(self.document_id + "-"):
            raise ValueError("需要模拟标记且片段编号须属于来源文档")
        if self.effective_from >= self.effective_to:
            raise ValueError("政策有效区间为空或倒置")
        scope = "station" if self.station_id else "program" if self.program_id else "platform"
        if (self.scope_level != scope or (self.station_id and not self.program_id)
                or (self.applicable_session_ids and not self.station_id)):
            raise ValueError("政策层级与范围不一致")
        if self.policy_type not in TYPE_NAMES or type(self.conditions) is not _CONDITIONS.get(
                self.policy_type, Descriptive):
            raise ValueError("未知政策类型或条件与类型不符")
        expected = self._template()
        if expected and expected != self.content:
            raise ValueError(f"政策原文与结构化条件不一致，应为 {expected}")
        return self

    def _template(self):
        """只核对 v1 中带计算或许可条件的受控模拟文本。"""
        cond = self.conditions
        if isinstance(cond, Refund):
            label = TYPE_NAMES[self.policy_type]
            if not cond.allowed:
                return f"不支持{label}。"
            return f"距开演不少于 {cond.min_hours} 小时允许{label}。"
        if isinstance(cond, PurchaseLimit):
            return f"每个有效身份证件限购 {cond.limit_per_id} 张。"
        if isinstance(cond, Fee):
            scope = "整单" if cond.refund_scope == "full" else "部分"
            rate = Decimal(cond.rate_bps) / 100
            return f"符合{scope}退票条件时，按可退票款的 {rate}% 收取手续费。"
        if isinstance(cond, Permission):
            verb = "支持" if cond.allowed else "不支持"
            if self.policy_type == "attendee_change":
                return f"购票成功后{verb}修改观演人。"
            return f"{verb}改签或更换场次。"
        return None


@dataclass(frozen=True, slots=True)
class CorpusSnapshot:
    corpus_id: str
    corpus_version: str
    schema_version: int
    corpus_digest: str
    catalog_digest: str
    chunks: tuple[PolicyChunk, ...]
    by_id: Mapping[str, PolicyChunk]
    by_rule: Mapping[str, tuple[PolicyChunk, ...]]
    search_text: Mapping[str, str]
    potential_conflicts: tuple[tuple[str, str], ...]
    program_names: Mapping[str, str]
    station_parents: Mapping[str, tuple[str, str]]
    session_parents: Mapping[str, tuple[str, datetime]]
