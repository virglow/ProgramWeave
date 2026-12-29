"""面向回答的公开字段白名单。原文、查询和内部轨迹不进入引用。"""
from typing import Literal

from pydantic import Field

from core.intent_schema import TicketIntent
from knowledge.contracts import FrozenModel

TEMPLATE_VERSION = "policy-answer-v1"
CITATION_VERSION = "policy-citation-v1"


class PolicyCitation(FrozenModel):
    index: int = Field(gt=0)
    document_id: str
    chunk_id: str
    title: str
    source: str
    version: int
    scope_level: Literal["platform", "program", "station"]
    program_id: str | None
    station_id: str | None
    evidence_role: Literal["primary", "prerequisite", "supporting"]
    simulated: Literal[True]


class PolicyStatement(FrozenModel):
    statement_id: str
    policy_type: str
    text: str = Field(min_length=1)
    citation_ids: tuple[str, ...] = Field(min_length=1)


class PolicyAnswer(FrozenModel):
    goal: TicketIntent
    status: Literal["completed", "unverified", "clarify", "failed"]
    statements: tuple[PolicyStatement, ...] = ()
    citations: tuple[PolicyCitation, ...] = ()
    notice: str = ""
    missing_fields: tuple[str, ...] = ()
    reason_codes: tuple[str, ...]
    retryable: bool
    degraded: bool
