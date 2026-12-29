"""正式回答只取当前目标的证据判断。旧的单证据注入仅供非正式模式测试。"""
from datetime import datetime, timezone

from agents.ticket.contracts import GoalResult, TicketAgentResult
from core.intent_schema import TicketIntent as I
from core.performance import measure_stage
from knowledge.answer import PolicyAnswerBuilder


def policy_result(goal, resolutions, decisions):
    """角色视图和合成器原件分别执行，不共享生成结果。"""
    try:
        resolution, = (r for r in resolutions if r.goal == goal)
        if resolution.status != "ready":
            return GoalResult(goal, resolution.status, missing=resolution.missing or "",
                              error_code=resolution.error_code, retryable=resolution.retryable)
        decision, = (d for d in decisions if d.goal == goal)
        answer = PolicyAnswerBuilder.build(resolution.query, decision)
        missing = next(iter(answer.missing_fields), "")
        if missing == "session_id":
            missing = "date"
        return GoalResult(goal, answer.status, answer=answer, missing=missing, retryable=answer.retryable,
                          error_code=answer.reason_codes[0] if answer.status == "failed" else "")
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return GoalResult(goal, "failed", error_code="invalid_policy_answer")


class PolicyAgent:
    role = "policy"

    def __init__(self, evidence=(), *, clock=lambda: datetime.now(timezone.utc)):
        self.evidence = tuple(evidence)
        self.clock = clock

    def lookup(self, context, goal):
        if context.policy_active:
            return policy_result(goal, context.resolutions, context.decisions)
        resolution = next((r for r in context.resolutions if r.goal == goal), None)
        if resolution and resolution.status != "ready":
            return GoalResult(goal, resolution.status, missing=resolution.missing or "",
                              error_code=resolution.error_code, retryable=resolution.retryable)
        fields = context.fields
        if resolution:
            # 多目标使用各自的范围。篡改角色视图不能改变可信的编号。
            primary = context.resolutions[0].query
            if primary and any(fields.get(key) != getattr(primary.scope, key)
                               for key in ("program_id", "station_id", "session_id")):
                return GoalResult(goal, "unverified", error_code="scope_mismatch")
            fields = resolution.query.scope.model_dump()
        if fields.get("program_name") and not fields.get("program_id"):
            return GoalResult(goal, "clarify", missing="program_name")
        if fields.get("city") and not fields.get("station_id"):
            return GoalResult(goal, "clarify", missing="city" if fields.get("program_id") else "program_name")
        if goal in {I.REFUND_RULE, I.REFUND_FEE_RULE, I.RESCHEDULE_RULE}:
            if not fields.get("program_id"):
                return GoalResult(goal, "clarify", missing="program_name")
            if not fields.get("station_id"):
                return GoalResult(goal, "clarify", missing="city")
        now = resolution.query.scope.as_of if resolution else self.clock()
        matches = [item for item in self.evidence if item.applies(goal, fields, now)]
        if len(matches) != 1:
            return GoalResult(goal, "unverified", error_code="no_unique_evidence")
        return GoalResult(goal, "completed", evidence=matches[0])

    async def handle(self, context):
        with measure_stage("policy_generation"):
            return TicketAgentResult(self.role, tuple(self.lookup(context, goal) for goal in context.goals))
