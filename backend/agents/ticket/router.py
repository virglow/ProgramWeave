"""只看结构化意图和状态，不重新扫描原文或按领域关键词投票。"""
from agents.ticket.contracts import RoleAssignment, TicketRoutingDecision
from core.intent_schema import TicketIntent as I, load_dictionary


class TicketRouter:
    def __init__(self):
        self.groups = {i: d.group for i, d in load_dictionary().items()}
        self.groups[I.OTHER] = "other"
        if set(self.groups) != set(I):
            raise ValueError("存在未配置的票务意图")

    def route(self, primary: I, secondary=(), *, restrictions=(), clarification="",
              confidence=0.0, missing_program=False) -> TicketRoutingDecision:
        goals = tuple(dict.fromkeys((primary, *secondary)))
        grouped, blocked, questions = {}, [], []
        for goal in goals:
            group = self.groups[goal]
            if group in {"billing", "escalation"}:
                blocked.append(goal)
            elif goal == I.OTHER:
                questions.append((goal, clarification or "unclear_goal"))
            elif goal == I.SERVICE_GUIDE and restrictions:
                # 纯限制请求已经由合成器负责，不能算作完成了业务目标。
                continue
            elif group in {"program", "policy"} and clarification and clarification != "missing_program":
                questions.append((goal, clarification))
            elif (missing_program or clarification == "missing_program") and goal in {
                    I.TICKET_PRICE, I.SALE_TIME, I.VENUE_INFO, I.STATION_QUERY}:
                questions.append((goal, "missing_program"))
            else:
                grouped.setdefault(group, []).append(goal)

        assignments = tuple(RoleAssignment(role, tuple(items)) for role, items in grouped.items())
        if assignments:
            mode = "parallel" if len(assignments) > 1 else "single"
        else:
            mode = "clarify" if questions else "restricted"
        reasons = [f"{','.join(a.goals)} → {a.role}" for a in assignments]
        if blocked or restrictions:
            reasons.append("能力限制")
        if questions:
            reasons.append("候选核验失败" if clarification == "selection_failed" else "需要澄清")
        return TicketRoutingDecision(primary, goals[1:], assignments, tuple(questions), tuple(blocked),
                                     tuple(dict.fromkeys(restrictions)), mode, " / ".join(reasons), confidence)
