"""每个对话用例独立持有短期记忆、路由状态和工具缓存。"""
import asyncio
from copy import deepcopy

from agents.agent_orchestrator import AgentOrchestrator
from application.turn_service import TurnService
from core.ticket_state import TicketConversationState
from memory.conversation_memory import MemoryContext, MemoryManager, Message, MsgRole, turn_receipt


class EvaluationMemory:
    """仅存活于一个用例，不连接 Redis、用户画像或长期记忆。"""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._contexts = {}
        self._tickets = {}
        self._receipts = {}
        self._traces = {}

    def conversation(self, user_id, conv_id):
        return self._lock

    async def get_context(self, user_id, conv_id, query=""):
        context = self._contexts.get((user_id, conv_id))
        return deepcopy(context) if context else MemoryContext([], [], {}, "")

    async def get_turn_receipt(self, user_id, conv_id, request_id):
        return deepcopy(self._receipts.get((user_id, conv_id, request_id)))

    async def get_trace(self, request_id):
        return deepcopy(self._traces.get(request_id))

    async def get_ticket_state(self, user_id, conv_id):
        return deepcopy(self._tickets.get((user_id, conv_id), TicketConversationState()))

    async def commit_turn(self, user_id, conv_id, request_id, message, response, trace=None, *,
                          state=None, ticket_state=None, base_revision=None):
        # 与 MemoryManager 一致，失败轮只保存回执。持锁期间无异步切换。
        if response["status"] != "failed":
            context = self._contexts.setdefault((user_id, conv_id), MemoryContext([], [], {}, ""))
            context.recent_messages.extend([
                Message(MsgRole.USER, message), Message(MsgRole.ASSISTANT, response["response"]),
            ])
            context.recent_messages = context.recent_messages[-MemoryManager.WORKING_MAX:]
            if state is not None:
                context.state = deepcopy(state)
            if ticket_state is not None:
                self._tickets[user_id, conv_id] = deepcopy(ticket_state)
        self._receipts[user_id, conv_id, request_id] = turn_receipt(message, deepcopy(response), base_revision)
        if trace:
            self._traces[response["request_id"]] = deepcopy(trace)


def build_evaluation_service(*, config, client, skills, knowledge_tools, programs=None,
                             routing_mode="legacy", corpus=None, retriever=None):
    """复用模型连接和只读知识源。每题重新构造识别器、角色池与工具运行状态。"""
    if routing_mode == "ticket":
        from application.ticket_turn import build_ticket_flow
        from core.ticket_skills.manager import SkillSession
        session = SkillSession(skills.snapshot()) if skills is not None else None
        if retriever and retriever.index.namespace == "live":
            raise ValueError("评测禁止使用聊天索引")
        flow = build_ticket_flow(client=client, model=config["model"], programs=programs, skills=session,
                                 corpus=corpus, retriever=retriever)
        return TurnService(EvaluationMemory(), None, programs=programs, ticket_flow=flow)
    if routing_mode != "legacy":
        raise ValueError("未知评测路径")
    orchestrator = AgentOrchestrator(
        **config, client=client, skill_manager=skills, rag_tool_manager=knowledge_tools.fork(),
    )
    return TurnService(EvaluationMemory(), orchestrator, programs=programs)
