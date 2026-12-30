"""Only internal references, never permissions or historical transaction facts."""
from typing import Annotated, Literal
from core.ticket_state import CandidateSet
from core.compare_input import Comparison
from pydantic import BaseModel, ConfigDict, Field, model_validator

Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Instant = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Goal = Literal["order_query", "issuance_status", "payment_status", "refund_status", "refund_check"]
Purpose = Literal["order", "payment", "amount", "issuance", "refund", "settlement", "scope", "quantity", "application", "remaining", "tickets",
                  "session", "order_status", "credit_amount", "credit_time", "credit_detail"]
Pending = Literal["selection", "question", "progress"]
Version = Annotated[int, Field(gt=0, lt=2**63)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, revalidate_instances="always")


class RefundRequest(Record):
    """Only the user's question. All transaction quantities must be read again."""
    count: int | None = Field(default=None, gt=0)
    scope: Literal["full", "partial"] | None = None


class Candidates(Record):
    order: tuple[Key, ...] = Field(min_length=1, max_length=5)
    shown: Instant
    origin: Key
    filters: tuple[Key, ...] = ()
    source: Key | None = None
    purpose: Purpose = "order"
    questions: tuple[Purpose, ...] = ()

    @model_validator(mode="after")
    def ordered(self):
        if len(set(self.order)) != len(self.order):
            raise ValueError("duplicate reference")
        return self


class Paused(Record):
    refund_request: RefundRequest | None = None
    goal: Goal
    ref: Key | None = None
    since: Instant
    conditions: tuple[Key, ...] = ()
    version: Version | None = None
    origin: Key | None = None
    pending: Pending | None = None
    questions: tuple[Purpose, ...] = ()


class Conflict(Record):
    kind: Literal["replace", "resume"]
    since: Instant
    paused_origin: Key
    task_origin: Key
    origin: Key
    questions: tuple[Purpose, ...] = ()


class State(Record):
    refund_request: RefundRequest | None = None
    protected: bool = True
    goal: Goal | None = None
    bound: Key | None = None
    bound_version: Version | None = None
    bound_origin: Key | None = None
    questions: tuple[Purpose, ...] = ()
    needs_target: bool = False
    page: Candidates | None = None
    paused: Paused | None = None
    pending: Pending | None = None
    task_origin: Key | None = None
    pending_questions: tuple[Purpose, ...] = ()
    conflict: Conflict | None = None
    locating: Key | None = None
    public_shown: Instant | None = None
    public_page: CandidateSet | None = None
    comparison: Comparison | None = Field(default=None, exclude_if=lambda v: v is None)
    handoff_source: Key | None = Field(default=None, exclude_if=lambda v: v is None)

    def display_sources(self):
        return (self.page.origin if self.page else None,
                self.public_page.source_request_id if self.public_page else None)

    def checked(self):
        """Fail closed on incomplete persisted provenance, even in a signed old record."""
        slot = self.paused
        if slot and (not slot.origin or not slot.pending or slot.conditions
                     or bool(slot.ref) != bool(slot.version)
                     or bool(slot.ref) == (slot.pending == "selection")
                     or (slot.pending == "question") == bool(slot.questions)
                     or len(set(slot.questions)) != len(slot.questions)):
            raise ValueError("unproven pause")
        if (bool(self.pending) != bool(self.task_origin)
                or self.pending and (not self.goal or bool(self.bound) == (self.pending == "selection")
                                      or (self.pending == "question") == bool(self.pending_questions))
                or not self.pending and self.pending_questions
                or self.locating and (not slot or slot.ref or slot.origin != self.locating)
                or self.conflict and (not slot or self.conflict.paused_origin != slot.origin
                                      or self.conflict.task_origin != self.task_origin)):
            raise ValueError("invalid task provenance")
        return self

    def binding_basis(self, sequence):
        return (sequence, self.bound_origin, self.bound_version, self.needs_target, self.questions,
                self.refund_request, self.paused if self.locating else None, self.handoff_source)

    def task_basis(self, sequence):
        return (self.binding_basis(sequence), self.task_origin, self.paused, self.conflict, self.locating)

    def effective(self, now, *, invalidated=False):
        public = self.public_page
        if public and not (public.shown_at <= now < min(public.expires_at, public.shown_at + 600)):
            public = None
        comparison = self.comparison
        if comparison and not 0 <= now - comparison.shown_at < 600:
            comparison = None
        if invalidated:
            keep = self.paused
            if keep and ((keep.ref and keep.ref == self.bound)
                         or (keep.origin and keep.origin == self.task_origin)
                         or not 0 <= now-keep.since < 900):
                keep = None
            return State(needs_target=True, paused=keep, public_page=public, comparison=comparison)
        page = self.page
        paused = self.paused if self.paused and 0 <= now-self.paused.since < 900 else None
        if self.locating and not paused:
            # The fresh selection page depended on that unfinished question.
            page = None
        conflict = self.conflict
        if conflict and (not paused or conflict.paused_origin != paused.origin
                         or conflict.task_origin != self.task_origin or now < conflict.since):
            conflict = None
        return self.model_copy(update=dict(
            page=page if page and 0 <= now-page.shown < 300 else None,
            paused=paused, conflict=conflict,
            locating=self.locating if paused and self.locating == paused.origin else None,
            public_page=public, comparison=comparison,
            public_shown=self.public_shown if self.public_shown is not None
            and 0 <= now-self.public_shown < 600 else None))
