"""Run a reconstructed public goal without a conversation, lease or private tools."""
import asyncio
from dataclasses import dataclass
from time import monotonic

from application.mixed_turn import Section
from application.ticket_turn import build_ticket_flow
from application.turn_service import TurnInput
from core.intent_schema import TicketIntent as I
from core.ticket_state import TicketConversationState


class Recognition:
    """A fresh recognizer per public branch. A vote cannot grant another goal."""

    def __init__(self, recognizer, goal, audit):
        self.inner, self.goal, self.audit = recognizer, goal, audit
        self.group = recognizer.group
        recognizer.embedding.enabled = False

    async def recognize(self, message, *, context):
        result = await self.inner.recognize(message, context=context)
        enabled = ["pattern"]
        if self.inner.client is not None:
            enabled.insert(0, "llm")
        if self.inner.use_vectors:
            enabled.append("embedding")
        self.audit.update(goal=self.goal.value, enabled=enabled, scores=dict(result.source_scores),
                          embedding=result.embedding_source, degraded=result.degraded,
                          scope="turn", cache_hit=result.cache_hit)
        if result.intent != self.goal or result.secondary_intents or result.restrictions:
            raise ValueError("unconfirmed public goal")
        return result


@dataclass(frozen=True)
class PublicQuestions:
    programs: object
    client: object
    skills: object
    audit: object

    async def answer(self, question, deadline, request_id):
        goal = question.goal
        if goal == I.SERVICE_GUIDE:
            limits = {
                "inventory": "无法查询实时库存或确认是否有票，请以官方购票页为准。",
                "recommendation": "仅列出指定方案的事实，不代选或推荐。",
                "seat_selection": "不提供选座、锁座或座位判断。",
                "purchase_execution": "不代购、不代为下单或锁票。",
            }
            return Section("restricted", limits[question.code])
        if goal in (I.SALE_TIME, I.TICKET_PRICE) and "program_name" not in dict(question.fields):
            return Section("clarify", "请补充演出项目和站点。")
        trace = {}
        try:
            async with asyncio.timeout(min(15, deadline - monotonic())):
                flow = build_ticket_flow(client=self.client, model="offline",
                                         programs=self.programs, skills=self.skills)
                flow.recognizer = Recognition(flow.recognizer, goal, trace)
                turn = TurnInput(request_id, request_id, request_id, question.text)
                reply, _, _ = await flow.run(turn, TicketConversationState(), self.programs)
                status = reply.goal_status[goal.value]
                if status not in ("completed", "clarify") or not reply.response.strip():
                    raise ValueError("missing answer")
                return Section(status, reply.response, recognition=trace)
        except (ValueError, KeyError, OSError, TypeError, RuntimeError, AttributeError):
            return Section("failed", "该项暂时无法核验，请稍后再试。", recognition=trace)
        finally:
            if self.audit and trace:
                from copy import deepcopy
                self.audit(deepcopy(trace))
