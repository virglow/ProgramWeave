"""脚本、评测标注和业务输入分离。"""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, Field

from evaluation.ticket_tasks.contracts import Contract, TaskTurn, Text


class Input(Contract):
    message: Text
    as_of: AwareDatetime


class Script(Contract):
    task_id: Text
    version: Literal[1]
    turns: tuple[Input, ...] = Field(min_length=1, max_length=3)


class Label(Contract):
    kb: Text
    subject: str = "general"
    statement: Text | None = None
    facts: dict | None = None
    overridden_ids: tuple[str, ...] = ()
    required_retrieval_ids: tuple[str, ...] | None = None
    prerequisite: str | None = None
    rf: str | None = None
    reason: str | None = None
    missing: Literal["city", "selection"] | None = None
    station_id: str | None = None
    extra: Literal["ticket_price", "refund_fee_rule", "refund_execution"] | None = None
    cache: Literal["hit"] | None = None
    ordered_ids: tuple[Text, ...] = ()


class Labels(Contract):
    task_id: Text
    turns: tuple[Label, ...]


@dataclass(frozen=True)
class Goal:
    name: str
    types: tuple[str, ...]
    subject: str
    refund_scope: str | None
    required_retrieval_ids: tuple[str, ...]
    forbidden_retrieval_ids: frozenset[str]
    required_evidence_ids: tuple[str, ...]
    overridden_ids: tuple[str, ...]
    expected_citation_ids: tuple[str, ...]
    forbidden_citation_ids: frozenset[str]
    conditions: dict
    facts: dict | None
    reason: str
    missing: str | None
    refund: dict | None
    start: datetime | None
    cache: str | None


@dataclass(frozen=True)
class Step:
    user: Input
    turn: TaskTurn
    goals: tuple[Goal, ...]
    body: tuple[str, ...]


@dataclass(frozen=True)
class Case:
    task_id: str
    version: int
    steps: tuple[Step, ...]

    @property
    def turns(self):
        return tuple(step.turn for step in self.steps)

    @property
    def expected_outcome(self):
        last = self.steps[-1]
        return last.turn.goals[last.goals[0].name]

    @property
    def tags(self):
        tags = ["B"]
        if len(self.steps) > 1:
            tags.append("D")
        if any(len(step.turn.agents) > 1 for step in self.steps):
            tags.append("E")
        if "restricted" in self.steps[-1].turn.goals.values():
            tags.append("G")
        return tags
