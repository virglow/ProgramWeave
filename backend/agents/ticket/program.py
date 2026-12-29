"""Program 按目标请求本轮允许的事实。参数和答复均取自服务端快照。"""
from agents.ticket.contracts import CandidateResult, GoalResult, TicketAgentResult
from core.intent_schema import TicketIntent as I
from core.ticket_candidates import candidate_label, catalog_rows
from core.ticket_state import Filters, Resolved
from tooling.ticket.contracts import ToolError


class ProgramAgent:
    role = "program"

    async def handle(self, context, *, query):
        outcomes = []
        for goal in context.goals:
            outcomes.append(await query(goal))
        return TicketAgentResult(self.role, tuple(outcomes))


def program_query(tools, assignment, context, verified):
    """仅向角色交付 query(goal)，与角色的字段副本、工具声明和原始服务隔离。"""
    snapshot = context.model_copy(deep=True)

    async def query(goal):
        if goal not in assignment.goals:
            raise ToolError("forbidden")
        if goal not in verified:
            access = tools.for_role(assignment, snapshot, goal)
            try:
                verified[goal] = await access.run(_query, goal, snapshot.fields)
            except ToolError as exc:
                if exc.code == "missing_info":
                    verified[goal] = GoalResult(goal, "clarify", missing="program_name")
                else:
                    verified[goal] = GoalResult(goal, "failed", error_code=exc.code, retryable=exc.retryable)
        return verified[goal]

    return query


def _query(access, goal, fields):
    filters = Filters(**{k: v for k, v in fields.items() if k in Filters.model_fields})
    scope = Resolved(**{k: v for k, v in fields.items() if k in Resolved.model_fields})
    kind = {I.PROGRAM_SEARCH: "program", I.STATION_QUERY: "station"}.get(goal, "session")
    if not (filters.program_name or scope.program_id or
            (kind == "program" and (filters.artist or filters.program_type))):
        return GoalResult(goal, "clarify", missing="program_name")
    rows = catalog_rows(access, filters, scope, kind)
    if kind == "session" and scope.session_id:
        rows = {k: row for k, row in rows.items() if k == scope.session_id}
    return _answer(access, goal, kind, rows, filters, fields)


def _answer(access, goal, kind, rows, filters, fields):
    if not rows:
        return GoalResult(goal, "not_found")
    projects = tuple(dict.fromkeys(row["program_id"] for row in rows.values()))
    if kind != "program" and len(projects) > 1:
        return GoalResult(goal, "clarify", candidate=CandidateResult("program", projects))
    if goal in {I.PROGRAM_SEARCH, I.STATION_QUERY, I.SESSION_QUERY}:
        if fields.get("selected_kind") == kind:
            selected = fields[f"{kind}_id"]
            if selected not in rows:
                return GoalResult(goal, "not_found")
            return GoalResult(goal, "completed", fact=f"已选择{candidate_label(kind, rows[selected])}。",
                              candidate=CandidateResult(kind))
        return GoalResult(goal, "completed", candidate=CandidateResult(kind, tuple(rows)))
    if goal == I.SALE_TIME and len(rows) > 1:
        return GoalResult(goal, "clarify", candidate=CandidateResult("session", tuple(rows)))
    lines = []
    for key, row in rows.items():
        label = f"{row['name']} {row['city']} {row['start_at'][:16].replace('T', ' ')}"
        if goal == I.SALE_TIME:
            lines.append(f"{label} 场次于 {row['sale_start_at'][:16].replace('T', ' ')} 开售。")
        elif goal == I.VENUE_INFO:
            lines.append(f"{row['venue_name']}，{row['venue_address']}。")
        elif goal in {I.TICKET_PRICE, I.PROGRAM_COMPARE}:
            tiers = access.rows("list_ticket_tiers", session_id=key)
            quantity = fields.get("quantity", 1)
            budget = fields.get("budget_fen")
            labels = []
            for tier in tiers:
                if filters.price_fen not in (None, tier["price_fen"]):
                    continue
                amount = tier["price_fen"] * quantity
                note = ""
                if goal == I.PROGRAM_COMPARE:
                    note = f"（{quantity}张共{amount // 100}.{amount % 100:02d}元"
                    if budget is not None:
                        note += "，预算内" if amount <= budget else "，超预算"
                    note += "）"
                labels.append(tier["tier_name"] + note)
            if not labels:
                return GoalResult(goal, "not_found")
            lines.append(f"{label} 票档有{'、'.join(labels)}。")
    candidate = CandidateResult("session") if len(rows) == 1 else None
    return GoalResult(goal, "completed", "\n".join(dict.fromkeys(lines)), candidate)
