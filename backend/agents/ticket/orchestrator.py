"""执行一次已确定的角色分工。分支只能返回结果，整轮提交由 TurnService 完成。"""
import asyncio
import time
from dataclasses import dataclass

from agents.ticket.contracts import GoalResult, TicketAgentResult, TicketExecution, TicketRequest
from agents.ticket.policy import PolicyAgent
from agents.ticket.program import program_query
from agents.ticket.registry import RoleRegistry
from tooling.ticket.executor import TicketToolExecutor, ToolError
from core.performance import measure_stage
from knowledge import load_corpus
from knowledge.scope import resolve_scope
from knowledge.retrieval import RetrievalResult


async def _policy_scope(tools, context, chunks):
    now = tools.business_time()
    resolutions = []
    fields = context.fields.copy()
    for goal, conditions in zip(context.goals, context.conditions, strict=True):
        access = tools.policy_scope(context, goal)
        result = await access.run(resolve_scope, goal, conditions, context.fields, now, chunks)
        resolutions.append(result)
    for key in ("program_id", "station_id", "session_id"):
        fields.pop(key, None)
    primary = resolutions[0]
    if primary.query:
        scope = primary.query.scope
        fields.update({k: getattr(scope, k) for k in ("program_id", "station_id", "session_id") if getattr(scope, k)})
    return context.model_copy(update={"fields": fields, "resolutions": tuple(resolutions)})


@dataclass
class _Counter:
    total: int = 0
    success: int = 0
    elapsed_ms: float = 0

    def snapshot(self):
        return {"total": self.total, "success_rate": self.success / self.total if self.total else 1.0,
                "avg_ms": self.elapsed_ms / self.total if self.total else 0.0}


async def _retrieve(retriever, query):
    try:
        return await retriever.retrieve(query)
    except Exception:
        return RetrievalResult(query.goal.value, "failed", retriever.corpus.corpus_digest,
                               retriever.index.digest, error_code="retrieval_error")


class TicketOrchestrator:
    def __init__(self, registry: RoleRegistry, *, programs, role_timeout=15, tool_timeout=3, corpus=None,
                 retriever=None):
        self.corpus = corpus or load_corpus()
        if retriever and retriever.corpus.corpus_digest != self.corpus.corpus_digest:
            raise ValueError("检索索引与定位快照不一致")
        self.retriever = retriever
        if role_timeout <= 0:
            raise ValueError("角色超时须大于零")
        self.registry = registry
        self.tools = TicketToolExecutor(programs, timeout_seconds=tool_timeout)
        self.role_timeout = role_timeout
        self._counts = {role: _Counter() for role in registry.roles}
        self._observer = None

    def get_stats(self):
        return {role: counter.snapshot() for role, counter in self._counts.items()}

    def observe_latency(self, callback):
        self._observer = callback

    async def __call__(self, request: TicketRequest) -> TicketExecution:
        plan = request.decision
        active = self.retriever is not None and self.retriever.mode == "active"
        trusted = {}
        program_facts = {}
        actual = []
        scopes, retrievals, decisions, decision_ms = [], [], [], []

        async def run(assignment):
            started = time.perf_counter()
            result = await invoke(assignment)
            role = assignment.role
            if role in self._counts:
                elapsed = (time.perf_counter() - started) * 1000
                counter = self._counts[role]
                counter.total += 1
                counter.elapsed_ms += elapsed
                counter.success += int(all(item.status != "failed" for item in result.outcomes))
                if self._observer:
                    self._observer(role, elapsed)
            return result

        async def invoke(assignment):
            role = assignment.role
            agent = self.registry.get(role)
            if agent is None:
                return _failure(assignment, "role_unavailable")
            context = request.for_role(role)
            try:
                async with asyncio.timeout(self.role_timeout) as deadline:
                    if role == "policy":
                        with measure_stage("policy_scope"):
                            context = await _policy_scope(request.tools, context, self.corpus.chunks)
                        scopes.extend(context.resolutions)
                        if self.retriever:
                            # 影子检索自带超时，不占用原有角色的执行预算。
                            end = deadline.when()
                            before = asyncio.get_running_loop().time()
                            if not active:
                                deadline.reschedule(None)
                            queries = [r.query for r in context.resolutions if r.status == "ready"]
                            rows = await asyncio.gather(*(_retrieve(self.retriever, q) for q in queries))
                            retrievals.extend(rows)
                            evaluator = self.retriever.evaluator
                            for query, row in zip(queries, rows, strict=True):
                                start = time.perf_counter()
                                try:
                                    decision = evaluator.evaluate(query, row)
                                except Exception:
                                    decision = evaluator.failure(query)
                                decisions.append(decision)
                                decision_ms.append(round((time.perf_counter() - start) * 1000, 3))
                            if not active:
                                deadline.reschedule(end + asyncio.get_running_loop().time() - before)
                            context = context.model_copy(update={"retrievals": tuple(rows), "policy_active": active,
                                                                 "decisions": tuple(decisions)})
                    elif role == "general":
                        advice = request.skills.advise(role, assignment.goals, context.technical)
                        context = context.model_copy(update={"guidance": advice})
                    actual.append(role)
                    if role == "program":
                        query = program_query(request.tools, assignment, context, program_facts)
                        result = await agent.handle(context, query=query)
                    else:
                        result = await agent.handle(context.model_copy(deep=True) if role == "policy" else context)
                    if (not isinstance(result, TicketAgentResult) or result.role != role
                            or not all(isinstance(item, GoalResult) for item in result.outcomes)):
                        return _failure(assignment, "invalid_result")
                    if role == "policy" and not active and isinstance(agent, PolicyAgent) and agent.evidence:
                        for goal in assignment.goals:
                            trusted[goal] = PolicyAgent.lookup(agent, context, goal).evidence
                    return result
            except TimeoutError:
                return _failure(assignment, "role_timeout")
            except ToolError as exc:
                return _failure(assignment, exc.code, retryable=exc.retryable)
            except Exception:
                return _failure(assignment, "role_error")

        results = await asyncio.gather(*(run(assignment) for assignment in plan.assignments))
        executed = tuple(a.role for a in plan.assignments if a.role in actual)
        return TicketExecution(tuple(results), trusted, executed, program_facts, tuple(scopes), tuple(retrievals),
                               tuple(decisions), tuple(decision_ms), active)


def _failure(assignment, code, *, retryable=None):
    if retryable is None:
        retryable = code != "invalid_result"
    return TicketAgentResult(assignment.role, tuple(
        GoalResult(goal, "failed", error_code=code, retryable=retryable)
        for goal in assignment.goals))
