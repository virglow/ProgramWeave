"""聊天和评测共用的单轮执行流程。身份校验和 HTTP 映射由入口处理。"""
import asyncio
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from agents.agent_orchestrator import Request
from core.performance import measure_stage, performance_snapshot
from knowledge.answer_contracts import PolicyCitation


@dataclass(frozen=True)
class TurnInput:
    user_id: str
    conv_id: str
    client_request_id: str
    message: str


class TurnResult(BaseModel):
    conv_id:     str
    request_id:  str = ""
    response:    str
    intent:      str
    intent_group: str = "other"
    agent_type:  str
    agent_types: List[str] = Field(default_factory=list)
    primary_agent: str = ""
    supporting_agents: List[str] = Field(default_factory=list)
    tools_used: List[str] = Field(default_factory=list)
    routing_reason: str = ""
    routing_confidence: float = 0.0
    goal_status: Dict[str, str] = Field(default_factory=dict)
    fallback_reasons: Dict[str, str] = Field(default_factory=dict)
    execution_mode: str = ""
    escalated:   bool
    latency_ms:  float
    knowledge_used: bool = False
    citations: List[PolicyCitation] = Field(default_factory=list)
    entities: Dict[str, List[str]] = Field(default_factory=dict)
    intent_confidence: float = 0.0
    intent_source_scores: Dict[str, float] = Field(default_factory=dict)
    intent_embedding_source: str = "local-ngram"
    status: Literal["success", "partial", "failed"] = "success"
    retryable: bool = False
    error_code: Optional[str] = None
    performance: Dict[str, Any] = Field(default_factory=dict)


class TurnConflict(Exception):
    """已有回执与本次请求不兼容。"""


class RetryContextChanged(TurnConflict):
    """无法确认重试仍基于失败时的票务状态。"""

    error_code = "retry_context_changed"


class TurnService:
    def __init__(self, memory, orchestrator, profile_updater=None, *, programs=None,
                 clock: Callable[[], float] = time.perf_counter, ticket_flow=None, private=None):
        self.private = private
        self.programs = programs
        self.ticket_flow = ticket_flow
        self.memory = memory
        self.orchestrator = orchestrator
        self.profile_updater = profile_updater
        self.clock = clock

    async def execute(self, turn: TurnInput) -> TurnResult:
        if self.private is not None:
            async with asyncio.timeout(50):
                return await self.private.execute(turn)
        started = self.clock()
        user, conv, client = turn.user_id, turn.conv_id, turn.client_request_id
        async with asyncio.timeout(50), self.memory.conversation(user, conv):
            receipt = await self.memory.get_turn_receipt(user, conv, client)
            if receipt:
                if receipt["message"] != turn.message:
                    raise TurnConflict("同一 client_request_id 不能用于不同消息")
                saved = TurnResult.model_validate(receipt["response"])
                # 旧回执没有票务执行模式。切换引擎后不回放另一条路径，也不重做原操作。
                if bool(saved.execution_mode) != (self.ticket_flow is not None):
                    raise TurnConflict("该请求由其他服务版本处理，请核对原请求结果")
                if saved.status != "failed" or not saved.retryable:
                    return saved

            if self.ticket_flow is not None:
                # 票务路径直接读取独立状态，不经过旧历史拼接、旧识别器或 merge_state。
                with measure_stage("memory_read"):
                    previous = await self.memory.get_ticket_state(user, conv)
                # 走到这里的已有回执只可能是可重试失败。旧回执缺少版本时也不能安全重试。
                if receipt:
                    base = receipt.get("base_revision")
                    if type(base) is not int or base != previous.revision:
                        raise RetryContextChanged("当前对话条件已变化或无法核对，请重新发送您的问题。")
                response, state, trace = await self.ticket_flow.run(turn, previous, self.programs)
                response.latency_ms = round((self.clock() - started) * 1000, 1)
                response.performance = performance_snapshot()
                retryable_failure = response.status == "failed" and response.retryable
                await self.memory.commit_turn(user, conv, client, turn.message, response.model_dump(),
                                              trace=trace, ticket_state=state,
                                              base_revision=previous.revision if retryable_failure else None)
                if response.status != "failed" and self.profile_updater is not None:
                    self.profile_updater.submit(user, conv)
                return response

            with measure_stage("memory_read"):
                context = await self.memory.get_context(user, conv, query=turn.message)
            history = [{"role": m.role.value, "content": m.content}
                       for m in context.recent_messages[-5:]] or None
            with measure_stage("intent"):
                intent = await self.orchestrator.recognize_intent(turn.message, history=history)
            req = Request(
                message=turn.message, user_id=user, conv_id=conv,
                context=context.to_prompt_text(), history=history, entities=intent.entities,
                intent=intent.intent, intent_group=intent.intent_group,
                urgency=intent.urgency, intent_confidence=intent.confidence,
                conversation_state=getattr(context, "state", {}),
            )

            async def before_unsafe_tool(name):
                # 工具执行前持久化。超时或崩溃时保留不可重放的回执。
                marker = TurnResult(
                    conv_id=conv, request_id=req.request_id,
                    response="该请求涉及可能修改数据的工具，请先核验执行结果再发起新的请求。",
                    intent=intent.intent.value, agent_type="unknown", escalated=False,
                    latency_ms=(self.clock() - started) * 1000,
                    status="failed", retryable=False, error_code="tool_outcome_unknown",
                )
                await self.memory.commit_turn(user, conv, client, turn.message, marker.model_dump())

            req.before_unsafe_tool = before_unsafe_tool
            with measure_stage("agent_execution"):
                result = await self.orchestrator.run(req)
            response = self._result(req, intent, result, started)
            await self.memory.commit_turn(
                user, conv, client, turn.message, response.model_dump(),
                self.orchestrator.get_tool_trace(result.request_id), state=req.conversation_state,
            )
            if response.status != "failed" and self.profile_updater is not None:
                self.profile_updater.submit(user, conv)
            return response

    def _result(self, req: Request, intent_result, result, started: float) -> TurnResult:
        return TurnResult(
            conv_id=req.conv_id,
            request_id=result.request_id,
            response=result.response,
            intent=result.intent.value if result.intent else "other",
            intent_group=intent_result.intent_group,
            agent_type=result.agent_type.value,
            agent_types=[agent_type.value for agent_type in result.agent_types],
            primary_agent=result.primary_agent.value if result.primary_agent else result.agent_type.value,
            supporting_agents=[agent_type.value for agent_type in result.supporting_agents],
            tools_used=result.tools_used,
            routing_reason=result.routing_reason,
            routing_confidence=result.routing_confidence,
            escalated=result.escalated,
            latency_ms=round((self.clock() - started) * 1000, 1),
            knowledge_used=any(t.get("tool_name") == "search_knowledge_base" and t.get("result_success") is True for t in result.tool_traces),
            entities=req.entities,
            intent_confidence=round(intent_result.confidence, 4),
            intent_source_scores=intent_result.source_scores,
            intent_embedding_source=getattr(intent_result, "embedding_source", "local-ngram"),
            status=result.status,
            retryable=result.retryable,
            error_code=result.error_code,
            performance=performance_snapshot(),
        )
