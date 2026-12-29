"""复用两套源任务及逐轮断言，避免重新序列化丢失显式空值和证据标注。"""
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from evaluation.ticket_knowledge.contracts import Case
from evaluation.ticket_tasks.contracts import Task, TaskTurn

Suite = Literal["ticket_alpha_v1", "ticket_knowledge_v1"]
Positive = Annotated[StrictInt, Field(gt=0)]


class CaseRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_suite: Suite
    task_id: str = Field(min_length=1)
    version: Positive
    turn_count: Positive


class AcceptanceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    suite: Literal["ticket_acceptance_alpha_v1"]
    version: Positive
    contract_version: Positive
    target_version: Literal["v0.1.0-alpha.1"]
    fixture: Literal["public_v1"]
    as_of: str
    task_count: Positive
    turn_count: Positive
    cases: tuple[CaseRef, ...]
    sha256: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]]

    @model_validator(mode="after")
    def check_plan(self):
        if self.version != 1 or self.contract_version != 1:
            raise ValueError("不支持的验收清单或契约版本")
        if len({c.task_id for c in self.cases}) != len(self.cases):
            raise ValueError("验收任务编号重复")
        if self.task_count != 10 or len(self.cases) != self.task_count:
            raise ValueError("验收任务数不符")
        if self.turn_count != 14 or sum(c.turn_count for c in self.cases) != self.turn_count:
            raise ValueError("验收总轮数不符")
        return self


@dataclass(frozen=True)
class AcceptanceCase:
    source_suite: Suite
    source_case: Task | Case

    @property
    def task_id(self) -> str:
        return self.source_case.task_id

    @property
    def version(self) -> int:
        return self.source_case.version

    @property
    def turns(self) -> tuple[TaskTurn, ...]:
        return self.source_case.turns

    @property
    def messages(self) -> tuple[str, ...]:
        """供聊天或浏览器逐轮发送，不包含预期、后续状态或标注。"""
        return tuple(turn.message for turn in self.turns)


@dataclass(frozen=True)
class AcceptancePlan:
    plan_id: str
    manifest: AcceptanceManifest
    cases: tuple[AcceptanceCase, ...]
