"""只判断公开模拟条款的适用性。每轮按查询时刻重算，判断过程中没有外部调用。"""
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime

from core.intent_schema import TicketIntent as I
from core.policy_conditions import PolicyConditions, REFUND_GOALS
from knowledge.contracts import (CorpusSnapshot, Descriptive, Fee, FrozenModel, Permission,
                                 PolicyChunk, PurchaseLimit, Refund)
from knowledge.filters import plan
from knowledge.index import digest
from knowledge.query import KnowledgeScope, PolicyQuery
from knowledge.semantics import Facts, SemanticContract

if TYPE_CHECKING:
    from knowledge.retrieval import RetrievalResult

VERSION = "policy-evidence-v1"


class EvidenceRef(PolicyChunk):
    evidence_role: Literal["primary", "prerequisite", "overridden", "supporting"]


class Rejection(FrozenModel):
    chunk_id: str
    reason_code: str


class PolicyFinding(FrozenModel):
    policy_type: str
    conditions: PurchaseLimit | Refund | Permission | Fee | Descriptive
    facts: Facts | None = None
    allowed: bool | None = None
    eligible: bool | None = None
    session_id: str | None = None
    session_start_at: AwareDatetime | None = None
    evaluated_at: AwareDatetime | None = None
    deadline_at: AwareDatetime | None = None
    remaining_seconds: float | None = None
    reason_code: str
    citations: tuple[str, ...]


class EvidenceDecision(FrozenModel):
    goal: I
    status: Literal["supported", "clarify", "unverified", "conflict", "failed"]
    scope: KnowledgeScope
    conditions: PolicyConditions
    as_of: AwareDatetime
    findings: tuple[PolicyFinding, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    missing_fields: tuple[str, ...] = ()
    missing_types: tuple[str, ...] = ()
    rejected: tuple[Rejection, ...] = ()
    reason_codes: tuple[str, ...]
    corpus_digest: str
    index_digest: str
    evaluator_version: str = VERSION
    semantic_contract_digest: str
    retryable: bool = False
    degraded: bool = False

    def audit(self, elapsed_ms):
        row = self.model_dump(mode="json", exclude={
            "evidence": {"__all__": {"title", "content", "conditions"}}})
        return dict(row, elapsed_ms=elapsed_ms)


def query_digest(query):
    return digest(query.model_dump(mode="json"))


_SUBJECTS = {
    "purchase_limit": ("general", "purchase_limit"),
    "full_refund": ("general", "advance_time"),
    "partial_refund": ("general", "advance_time"),
    "refund_fee": ("general", "advance_time"),
    "attendee_change": ("general",),
    "reschedule": ("general",),
}


def _finding(query, chunk, facts, citations):
    cond, scope = chunk.conditions, query.scope
    allowed = cond.allowed if isinstance(cond, Permission) else None
    reason = "policy_prohibited" if allowed is False else "policy_verified"
    timing = {}
    if isinstance(cond, Refund) and query.conditions.evaluation_mode == "session_condition":
        timing = dict(session_id=scope.session_id, session_start_at=scope.session_start_at,
                      evaluated_at=scope.as_of, eligible=False,
                      remaining_seconds=(scope.session_start_at - scope.as_of).total_seconds())
        if cond.allowed:
            deadline = scope.session_start_at - timedelta(hours=cond.min_hours)
            eligible = scope.as_of <= deadline
            timing.update(deadline_at=deadline, eligible=eligible)
            reason = "deadline_satisfied" if eligible else "deadline_passed"
    return PolicyFinding(policy_type=chunk.policy_type, conditions=cond, facts=facts,
                         allowed=allowed, reason_code=reason, citations=citations, **timing)


@dataclass(frozen=True)
class PolicyEvidenceEvaluator:
    corpus: CorpusSnapshot
    index_digest: str
    semantics: SemanticContract | None

    def configuration(self):
        return dict(mode="shadow", evaluator_version=VERSION,
                    semantic_contract_digest=self.semantics.digest if self.semantics else "invalid")

    def _decision(self, query, status, *reasons, **details):
        return EvidenceDecision(goal=query.goal, scope=query.scope, conditions=query.conditions,
                                as_of=query.scope.as_of, status=status, reason_codes=tuple(dict.fromkeys(reasons)),
                                corpus_digest=self.corpus.corpus_digest, index_digest=self.index_digest,
                                semantic_contract_digest=self.configuration()["semantic_contract_digest"], **details)

    def failure(self, query):
        return self._decision(query, "failed", "evaluation_failed")

    def evaluate(self, query: PolicyQuery, retrieval: "RetrievalResult") -> EvidenceDecision:
        try:
            return self._evaluate(query, retrieval)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            # 外部结果形状异常不能成为可发布的政策事实。
            return self.failure(query)

    def _evaluate(self, query, retrieval):
        if not self.semantics:
            return self._decision(query, "failed", "semantic_contract_invalid")
        if (retrieval.corpus_digest, retrieval.index_digest) != (self.corpus.corpus_digest, self.index_digest):
            return self._decision(query, "failed", "snapshot_mismatch")
        if query.conditions.evaluation_mode == "session_condition" and not query.scope.session_id:
            return self._decision(query, "clarify", "missing_session", missing_fields=("session_id",))
        try:
            groups, _ = plan(query, self.corpus)
        except (KeyError, ValueError, TypeError, AttributeError):
            return self._decision(query, "failed", "scope_mismatch")
        if retrieval.status == "failed":
            return self._decision(query, "failed", "retrieval_failed", retryable=retrieval.retryable,
                                  degraded=retrieval.degraded)
        kinds = tuple(dict.fromkeys(g.kind for g in groups))
        if (retrieval.goal != query.goal.value or retrieval.query_digest != query_digest(query)
                or retrieval.scopes != tuple(dict.fromkeys(g.key for g in groups))
                or retrieval.policy_types != kinds):
            return self._decision(query, "failed", "scope_mismatch")
        eligible = frozenset().union(*(g.eligible for g in groups))
        selected = {}
        for hit in retrieval.hits:
            chunk = self.corpus.by_id.get(hit.chunk_id)
            if (not chunk or hit.chunk_id in selected or type(hit.version) is not int
                    or any(getattr(hit, k) != getattr(chunk, k)
                           for k in ("document_id", "rule_id", "policy_type", "scope_level", "version"))):
                return self._decision(query, "failed", "snapshot_mismatch")
            if hit.chunk_id not in eligible:
                return self._decision(query, "failed", "scope_mismatch")
            selected[hit.chunk_id] = chunk
        missing = tuple(t for t in kinds if not any(c.policy_type == t for c in selected.values()))
        if (retrieval.status not in {"success", "partial", "empty"}
                or (retrieval.status == "empty") != (not selected)
                or retrieval.missing_types != missing):
            return self._decision(query, "failed", "retrieval_failed")
        options = dict(degraded=retrieval.degraded, retryable=retrieval.retryable, missing_types=missing)
        if (query.goal in REFUND_GOALS and query.conditions.evaluation_mode == "session_condition"
                and not query.conditions.refund_scope):
            return self._decision(query, "clarify", "missing_refund_scope", missing_fields=("refund_scope",), **options)
        if not selected:
            return self._decision(query, "unverified", "no_applicable_policy", **options)

        chunks = [selected[k] for k in sorted(selected)]
        parents = {c.overrides_rule_id for c in chunks if c.overrides_rule_id}
        if parents - {c.rule_id for c in chunks}:
            return self._decision(query, "unverified", "missing_override_parent", **options)
        # 快照只用于发现遗漏，禁止用未召回的条款补结论。
        omitted = eligible - selected.keys()
        # 只有已知缺失费率或前提这一类 partial 可以继续核验。
        missing_fee_part = (query.goal == I.REFUND_FEE_RULE and missing
                            and retrieval.error_code == "missing_type")
        if omitted or (retrieval.status == "partial" and not missing_fee_part):
            reason = ("missing_prerequisite" if query.goal == I.REFUND_FEE_RULE
                      and "refund_fee" not in missing and missing else "incomplete_retrieval")
            return self._decision(query, "unverified", reason, **options)
        return self._resolve(query, chunks, parents, options)

    def _resolve(self, query, chunks, parents, options):
        roles, groups, rejected = {}, {}, []
        fee = query.goal == I.REFUND_FEE_RULE
        for c in chunks:
            if c.rule_id in parents:
                roles[c.chunk_id] = "overridden"
                continue
            declaration = self.semantics.declarations.get(c.chunk_id)
            subjects = declaration.supported_subjects if declaration else _SUBJECTS.get(c.policy_type, ())
            if query.conditions.subject not in subjects:
                rejected.append(Rejection(chunk_id=c.chunk_id, reason_code="unsupported_subject"))
                continue
            facts = declaration.facts if declaration else None
            key = (c.policy_type, c.conditions, facts)
            peers = groups.setdefault(key, [])
            roles[c.chunk_id] = ("supporting" if peers else "prerequisite"
                                 if fee and isinstance(c.conditions, Refund) else "primary")
            peers.append(c)
        if rejected:
            return self._decision(query, "unverified", "unsupported_subject", rejected=tuple(rejected), **options)
        refs = tuple(EvidenceRef(**c.model_dump(), evidence_role=roles[c.chunk_id]) for c in chunks)
        if len(groups) != len({k[0] for k in groups}):
            return self._decision(query, "conflict", "policy_conflict", evidence=refs, **options)
        if query.goal == I.REFUND_RULE and not query.conditions.refund_scope:
            return self._decision(query, "unverified", "no_applicable_policy", **options)

        # 先计算退票前提；费用只描述条件费率，不计算个人实付金额。
        findings = []
        for (_, cond, facts), peers in sorted(groups.items(), key=lambda item: isinstance(item[0][1], Fee)):
            citations = tuple(c.chunk_id for c in peers)
            if isinstance(cond, Fee):
                if not findings or findings[0].policy_type != cond.refund_scope + "_refund":
                    return self._decision(query, "unverified", "missing_prerequisite", **options)
                citations += findings[0].citations
            finding = _finding(query, peers[0], facts, citations)
            findings.append(finding)
            if fee and (finding.allowed is False or (
                    finding.eligible is False and "refund_fee" not in options["missing_types"])):
                evidence = tuple(r.model_copy(update={"evidence_role": "primary"})
                                 if r.evidence_role == "prerequisite" else r
                                 for r in refs if r.policy_type == finding.policy_type)
                return self._decision(query, "supported", finding.reason_code, findings=(finding,),
                                      evidence=evidence, **options)
        if fee and "refund_fee" in options["missing_types"]:
            return self._decision(query, "unverified", "no_applicable_policy", **options)
        return self._decision(query, "supported", *(f.reason_code for f in findings),
                              findings=tuple(findings), evidence=refs, **options)
