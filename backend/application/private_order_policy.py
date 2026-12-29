"""Current anonymous order scope -> public station rule. No retained order facts."""
from datetime import datetime, timezone
from uuid import uuid4

from core.intent_schema import TicketIntent
from core.policy_conditions import PolicyConditions
from core.ticket_context import RoleContext
from knowledge.answer import CitationList, PolicyAnswerBuilder
from knowledge.scope import resolve_scope
from tooling.ticket.contracts import ToolError
from tooling.ticket.executor import TicketToolExecutor


def _unverified():
    return dict(response="暂时无法确认本站的退票规则，请向购票平台核实。", citations=[])


def _resolve(access, context, now, corpus):
    fields = context.fields
    resolution = resolve_scope(access, context.intent, context.conditions[0], fields, now, corpus.chunks)
    if resolution.status != "ready":
        return None
    if "program_name" in fields:
        return resolution.query
    # A station-wide rule can omit the session from its query. The order must
    # still match the live catalog and the immutable index's session parent.
    station, session = fields["station_id"], fields["session_id"]
    sessions = access.rows("list_sessions", station_id=station)
    for row in sessions:
        if row["session_id"] == session:
            start = datetime.fromisoformat(row["start_at"])
            if corpus.session_parents.get(session) == (station, start):
                return resolution.query
    return None


def _current_evidence(retriever, result, decision):
    """Only the exact candidates and corpus that supported this decision."""
    version = retriever.corpus.corpus_digest, retriever.index.digest
    if (decision.status != "supported" or not decision.evidence
            or (decision.corpus_digest, decision.index_digest) != version
            or (result.corpus_digest, result.index_digest) != version):
        return False
    hits = {hit.chunk_id for hit in result.hits}
    for ref in decision.evidence:
        chunk = retriever.corpus.by_id.get(ref.chunk_id)
        if (not chunk or ref.chunk_id not in hits
                or ref.model_dump(exclude={"evidence_role"}) != chunk.model_dump()):
            return False
    return True


class OrderPolicy:
    def __init__(self, programs, retriever):
        self.catalog = TicketToolExecutor(programs)
        self.retriever = retriever

    async def lookup(self, fields, *, at, refund_scope="partial", evaluation_mode="rule", fee=False):
        if not isinstance(fields, dict) or fields.keys() != {"program_id", "station_id", "session_id"}:
            return _unverified()
        return await self._answer(fields, at, refund_scope, evaluation_mode, fee)

    async def public_lookup(self, program_name, city, *, at):
        return await self._answer(dict(program_name=program_name, city=city), at, "partial")

    async def _answer(self, fields, at, refund_scope, evaluation_mode="rule", fee=False):
        if (self.retriever is None or self.retriever.mode != "active"
                or evaluation_mode not in ("rule", "session_condition")
                or refund_scope not in ("full", "partial")
                or not all(type(v) is str and v for v in fields.values())):
            return _unverified()
        goal = TicketIntent.REFUND_FEE_RULE if fee else TicketIntent.REFUND_RULE
        conditions = PolicyConditions(refund_scope=refund_scope, evaluation_mode=evaluation_mode)
        context = RoleContext(role="policy", intent=goal, fields=fields,
                              secondary_intents=(), restrictions=(), conditions=(conditions,))
        turn = self.catalog.start(uuid4().hex)
        try:
            query = await turn.policy_scope(context).run(
                _resolve, context, datetime.fromtimestamp(at, timezone.utc), self.retriever.corpus)
        except (ToolError, ValueError):
            return _unverified()
        finally:
            turn.close()
        if query is None:
            return _unverified()
        try:
            result = await self.retriever.retrieve(query)
            decision = self.retriever.evaluator.evaluate(query, result)
            if not _current_evidence(self.retriever, result, decision):
                return _unverified()
            answer = PolicyAnswerBuilder.build(query, decision)
        except (TimeoutError, ValueError):
            return _unverified()
        if answer.status != "completed" or not answer.citations:
            return _unverified()
        entries = CitationList()
        lines = list(entries.render(answer))
        return dict(response="\n".join([*lines, *entries.sources()]),
                    citations=[r.model_dump(mode="json") for r in entries.entries.values()])
