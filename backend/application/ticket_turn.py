"""可注入的公开咨询路径。由 TurnService 持有会话锁、回执及唯一提交点。"""
import asyncio
import math
import os
import time
from dataclasses import asdict, replace
from uuid import uuid4

from agents.ticket.composer import TicketResponseComposer
from agents.ticket.contracts import TicketExecution, TicketReply, TicketRequest
from agents.ticket.router import TicketRouter
from application.turn_service import TurnInput, TurnResult
from core.performance import measure_stage
from core.policy_conditions import REFUND_GOALS
from core.ticket_candidates import InvalidPresentation, current_state, present
from core.ticket_context import intent_context, role_context
from core.ticket_skills import TicketSkillManager
from core.ticket_state import Resolved, Source, TicketConversationState, TurnDraft
from core.ticket_state_reducer import prepare_turn
from tooling.ticket.executor import TicketToolExecutor, ToolError


def routing_mode():
    mode = os.getenv("PW_ROUTING_MODE", "legacy").strip().lower()
    if mode not in {"legacy", "ticket"}:
        raise ValueError("PW_ROUTING_MODE 仅支持 legacy 和 ticket")
    return mode


def build_ticket_flow(*, client, model, programs, skills=None, corpus=None, retriever=None):
    from agents.ticket.general import GeneralAgent
    from agents.ticket.orchestrator import TicketOrchestrator
    from agents.ticket.policy import PolicyAgent
    from agents.ticket.program import ProgramAgent
    from agents.ticket.registry import RoleRegistry
    from core.ticket_intent_recognizer import TicketIntentRecognizer

    timeout = float(os.getenv("PW_ROLE_TIMEOUT_SECONDS", "15"))
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("PW_ROLE_TIMEOUT_SECONDS 必须为正数")
    tool_timeout = float(os.getenv("PW_TOOL_TIMEOUT_SECONDS", "3"))
    registry = RoleRegistry(GeneralAgent(), ProgramAgent(), PolicyAgent(clock=programs.clock))
    execution = TicketOrchestrator(registry, programs=programs, role_timeout=timeout,
                                   tool_timeout=tool_timeout, corpus=corpus, retriever=retriever)
    return TicketFlow(TicketIntentRecognizer(client=client, model=model), execution, skills=skills)


class TicketFlow:
    def __init__(self, recognizer, execute, *, clock=time.time, candidate_ttl=600, skills=None):
        if candidate_ttl <= 0:
            raise ValueError("候选有效期应大于零")
        self.router = TicketRouter()
        self.composer = TicketResponseComposer()
        self.recognizer = recognizer
        self.execute = execute
        self.skills = skills or TicketSkillManager()
        self.clock = clock
        self.candidate_ttl = candidate_ttl

    async def run(self, turn: TurnInput, previous: TicketConversationState, programs):
        request_id = uuid4().hex
        skills = self.skills.start(request_id)
        executor = getattr(self.execute, "tools", None) or TicketToolExecutor(programs)
        tools = executor.start(request_id)
        policy_trace = {}
        try:
            response, state = await self._run(turn, previous, tools, skills, policy_trace)
        finally:
            tools.close()
        trace = tools.trace()
        trace["skill_events"] = skills.events
        trace.update(policy_trace)
        self.skills.record(skills.events)
        response.tools_used = trace["tools_used"]
        return response, state, trace

    async def _run(self, turn, previous, tools, skills, policy_trace):
        request_id = tools.request_id
        context = intent_context(previous, turn.user_id, turn.conv_id, now=self.clock())
        with measure_stage("intent"):
            result = await self.recognizer.recognize(turn.message, context=context)
        # 混合输入仍保留识别主意图，活动任务只承接首个公开咨询目标。
        public_goal = next((i for i in (result.intent, *result.secondary_intents)
                            if self.router.groups[i] in {"program", "policy"}), None)
        subject = result
        if public_goal and public_goal != result.intent:
            subject = replace(result, intent=public_goal, intent_group=self.router.groups[public_goal])
        selection_failure = None
        try:
            draft = await asyncio.to_thread(prepare_turn, previous, subject, turn.message, request_id,
                                            programs=tools, now=self.clock())
        except ToolError as exc:
            # 丢弃未核验的草稿，暂停依赖候选的查询，独立排障仍可执行。
            selection_failure = exc
            draft = TurnDraft(previous, subject.intent, request_id, "selection_failed")
        primary = result.intent if subject is not result else draft.intent
        group = self.recognizer.group(primary)
        plan = self.router.route(primary, result.secondary_intents, restrictions=result.restrictions,
                                 clarification=draft.clarification, confidence=result.confidence,
                                 missing_program=not (draft.state.filters.program_name or draft.state.resolved.program_id))
        if plan.assignments:
            goals = {a.role: a.goals for a in plan.assignments}
            views = {role: role_context(draft, result, role, goals=goals.get(role), message=turn.message)
                     for role in ("program", "policy", "general")}
            with measure_stage("agent_execution"):
                execution = await self.execute(TicketRequest(request_id, group, views, plan, tools, skills))
        else:
            execution = TicketExecution()

        # 保留 3.2 注入固定回复的测试入口。正常路径在展示前统一合成各分支。
        reply = (execution if isinstance(execution, TicketReply)
                 else self.composer.compose(plan, execution, failure=selection_failure))
        if isinstance(execution, TicketExecution):
            if execution.scopes:
                policy_trace["policy_scopes"] = [s.model_dump(mode="json", exclude_none=True) for s in execution.scopes]
            if execution.retrievals:
                policy_trace["policy_retrievals"] = [asdict(r) for r in execution.retrievals]
            if execution.decisions:
                policy_trace["policy_decisions"] = [
                    d.audit(ms) for d, ms in zip(execution.decisions, execution.decision_ms, strict=True)]
        try:
            state, text = await asyncio.to_thread(self._finalize, draft, reply, tools)
        except (InvalidPresentation, ToolError) as exc:
            if isinstance(execution, TicketExecution):
                # 仅舍弃依赖失效列表的目标，保留同一角色的独立政策答案及引用。
                reason = exc if isinstance(exc, ToolError) else None
                reply = self.composer.compose(plan, execution, reject_program=not reply.policy_candidates,
                                              reject_policy_candidates=reply.policy_candidates, failure=reason)
                try:
                    state, text = await asyncio.to_thread(self._finalize, draft, reply, tools)
                except (InvalidPresentation, ToolError):
                    reply = TicketReply("暂时无法核验查询结果，请稍后再试。", status="failed",
                                        retryable=True, error_code="unverified_result")
                    state, text = None, reply.text
            else:
                state, text = None, "暂时无法核验查询结果，请重新查询。"
                reply = TicketReply(text, status="failed", retryable=True, error_code="unverified_result")
        if reply.policy_answers:
            policy_trace["policy_answers"] = list(reply.policy_answers)
        public = state.filters.values_set() if state and (public_goal or group in {"program", "policy"}) else {}
        response = TurnResult(
            conv_id=turn.conv_id, request_id=request_id, response=text, intent=primary.value,
            intent_group=group, agent_type=plan.primary_agent, primary_agent=plan.primary_agent,
            supporting_agents=list(plan.supporting_agents), agent_types=list(reply.actual_agents),
            routing_reason=plan.routing_reason, routing_confidence=plan.routing_confidence,
            execution_mode=plan.execution_mode, goal_status=reply.goal_status,
            fallback_reasons=reply.fallback_reasons, knowledge_used=reply.knowledge_used, citations=list(reply.citations),
            entities={k: [str(v)] for k, v in public.items()}, escalated=False, latency_ms=0,
            intent_confidence=round(result.confidence, 4), intent_source_scores=result.source_scores,
            intent_embedding_source=result.embedding_source, status=reply.status,
            retryable=reply.retryable, error_code=reply.error_code,
        )
        return response, state

    def _finalize(self, draft, reply, programs):
        if reply.status == "failed":
            return None, reply.text
        now = self.clock()
        state, text = draft.state, reply.text
        if reply.error_code == "not_found":
            sources = {k: v for k, v in state.sources.items() if k in state.filters.values_set()}
            state = state.model_copy(update=dict(resolved=Resolved(), sources=sources,
                                                 candidates=None, awaiting_fields=()))
        # 次要退票目标可以当轮追问，但不能把退票条件写入演出查询任务。
        if (reply.awaiting_fields and state.active_intent
                and ("refund_scope" not in reply.awaiting_fields or state.active_intent in REFUND_GOALS)):
            state = state.model_copy(update=dict(awaiting_fields=reply.awaiting_fields, candidates=None))
        if reply.policy_candidates:
            state = _bind_policy(state, reply.scopes, draft.request_id)
        if reply.kind:
            page = present(replace(draft, state=state), programs, reply.kind, reply.shown_ids,
                           now=now, ttl=self.candidate_ttl)
            state = page.state
            text = "\n".join((text, *page.lines))
        if reply.scopes and not reply.policy_candidates:
            # 政策忽略了演出任务保留的旧日期，不能把另一日期的场次绑定回去。
            state = _bind_policy(state, reply.scopes, draft.request_id, bind_session=not draft.policy_omitted_time)
        state = current_state(state, now)
        return state.model_copy(update=dict(revision=state.revision + 1, updated_at=now)), text


def _bind_policy(state, resolutions, request_id, *, bind_session=True):
    """仅提交系统定位结果，检查与已复核的演出对象是否一致。"""
    ids = state.resolved.values_set()
    sources = state.sources.copy()
    for result in resolutions:
        if result.status == "not_found":
            continue
        bindings = {"program_id": result.program_id, "station_id": result.station_id}
        if result.query and bind_session:
            bindings["session_id"] = result.query.scope.session_id
        for key, value in bindings.items():
            if not value:
                continue
            if key in ids and ids[key] != value:
                raise InvalidPresentation("政策范围与演出对象不一致")
            if key not in ids:
                ids[key] = value
                sources[key] = Source(origin="catalog", request_id=request_id)
    return state.model_copy(update=dict(resolved=Resolved(**ids), sources=sources))
