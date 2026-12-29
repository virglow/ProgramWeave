"""公开接待和技术指引。只消费允许的技术线索。"""
from agents.ticket.contracts import GoalResult, TicketAgentResult
from core.intent_schema import TicketIntent as I


class GeneralAgent:
    role = "general"

    @staticmethod
    def fallback(role):
        return {"program": "演出信息暂时无法核验，请稍后重试。",
                "policy": "政策服务暂时不可用，当前无法确认适用规则。",
                "general": "暂时无法提供操作指引，请稍后重试。"}[role]

    async def handle(self, context):
        messages = {
            I.GREETING: "您好！您可以咨询演出信息、票务规则或页面问题。",
            I.FEEDBACK: "谢谢您的反馈。",
            **{item.goal: item.text for item in context.guidance},
        }
        return TicketAgentResult(self.role, tuple(
            GoalResult(goal, "completed", messages[goal]) if messages.get(goal)
            else GoalResult(goal, "failed", error_code="missing_guidance")
            for goal in context.goals))
