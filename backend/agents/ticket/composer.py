"""所有目标都经过相同的完整性校验。只展示可核验内容和固定的缺口说明。"""
from time import perf_counter

from agents.ticket.contracts import CandidateResult, GoalResult, TicketExecution, TicketReply, TicketRoutingDecision
from agents.ticket.policy import policy_result
from knowledge.answer import CitationList
from knowledge.answer_contracts import TEMPLATE_VERSION
from agents.ticket.general import GeneralAgent
from core.intent_schema import TicketIntent as I


_LIMITS = {
    "inventory": "暂不提供实时库存或余票查询。",
    "seat_selection": "暂不提供选座服务。",
    "recommendation": "暂不提供个性化推荐，可以比较您指定的场次。",
    "purchase_execution": "暂不提供代购或锁票服务。",
    "refund_execution": "暂不办理退款，可以咨询公开退票规则。",
    "unsupported_write": "当前仅支持公开咨询，无法代为操作。",
}
_ASK = {"program_name": "请问您想查询哪个演出？", "city": "请问您想查询哪个城市？",
        "date": "请提供包含年份的有效演出日期。", "price_fen": "请说明要查询的票价。",
        "refund_scope": "请确认是整单退票还是部分退票，并核对退票数量。"}
_QUESTIONS = {
    "missing_program": _ASK["program_name"], "missing_city": _ASK["city"], "invalid_date": _ASK["date"],
    "invalid_reference": "请根据当前列表重新选择，或说明具体的演出、城市和场次。",
    "reference_kind": "所选类型和当前列表不符，请说明您要查询的对象。",
    "conflicting_filters": "当前有多个查询条件，请先选定一个具体的演出范围。",
}


def _checked(role, goal, execution):
    results, trusted = execution.results, execution.trusted
    matches = [o for result in results if result.role == role for o in result.outcomes if o.goal == goal]
    if len(matches) != 1:
        return GoalResult(goal, "failed", error_code="missing_or_conflicting_result")
    item = matches[0]
    if item.status not in {"completed", "clarify", "restricted", "failed", "not_found", "unverified"}:
        return GoalResult(goal, "failed", error_code="invalid_result")
    if role == "policy" and execution.policy_active:
        expected = policy_result(goal, execution.scopes, execution.decisions)
        if item == expected:
            # 只发布从编排器原件重新生成的内容。
            return expected
        if item.status == "failed" and item.error_code in {
                "role_timeout", "role_error", "role_unavailable", "invalid_result"}:
            return GoalResult(goal, "failed", error_code=item.error_code, retryable=item.retryable)
        return GoalResult(goal, "failed", error_code="invalid_policy_answer")
    if role == "program" and item.status != "failed":
        if item != execution.program_facts.get(goal):
            return GoalResult(goal, "failed", error_code="unverified_result", retryable=True)
    if role == "policy" and item.status != "failed" and execution.scopes:
        scope = next((r for r in execution.scopes if r.goal == goal), None)
        if not scope or (scope.status == "ready" and item.status not in {"completed", "unverified"}):
            return GoalResult(goal, "failed", error_code="invalid_result")
        if scope.status != "ready":
            return GoalResult(goal, scope.status, missing=scope.missing or "",
                              error_code=scope.error_code, retryable=scope.retryable)
    if item.status == "completed":
        if role == "policy":
            if not item.evidence or item.evidence != trusted.get(goal):
                return GoalResult(goal, "unverified", error_code="missing_evidence")
        elif not item.fact.strip() and not item.candidate:
            return GoalResult(goal, "failed", error_code="missing_fact")
    if item.candidate and role != "program":
        return GoalResult(goal, "failed", error_code="invalid_candidate_role")
    return item


def _answer_trace(item, started):
    answer = item.answer
    statements = answer.statements if answer else ()
    refs = answer.citations if answer else ()
    return dict(goal=item.goal.value, answer_status=item.status,
                statement_ids=[s.statement_id for s in statements],
                statement_citations={s.statement_id: list(s.citation_ids) for s in statements},
                used_chunk_ids=[r.chunk_id for r in refs],
                citation_roles={r.chunk_id: r.evidence_role for r in refs},
                reason_codes=list(answer.reason_codes) if answer else list(filter(None, (item.error_code, item.missing))),
                template_version=TEMPLATE_VERSION, validation_passed=item.status != "failed",
                elapsed_ms=round((perf_counter() - started) * 1000, 3))


class TicketResponseComposer:
    def compose(self, plan: TicketRoutingDecision, execution: TicketExecution, *,
                reject_program=False, reject_policy_candidates=False, failure=None):
        lines, statuses, failures = [], {}, {}
        citations, answers = CitationList(), []
        waiting, candidate, retryable, evidence_used = (), None, False, False
        for assignment in plan.assignments:
            role = assignment.role
            for goal in assignment.goals:
                started = perf_counter()
                if reject_program and role == "program":
                    item = GoalResult(goal, "failed", error_code=failure.code if failure else "unverified_result",
                                      retryable=failure.retryable if failure else True)
                else:
                    item = _checked(role, goal, execution)
                if reject_policy_candidates and role == "policy" and item.missing == "selection":
                    item = GoalResult(goal, "failed", error_code=failure.code if failure else "unverified_result",
                                      retryable=failure.retryable if failure else True)
                if role == "policy" and execution.policy_active:
                    answers.append(_answer_trace(item, started))
                statuses[goal.value] = item.status
                if item.status == "failed":
                    failures[role] = item.error_code or "role_failed"
                    retryable |= item.retryable
                    lines.append(GeneralAgent.fallback(role))
                elif item.status == "unverified":
                    if role == "policy" and execution.policy_active:
                        lines.append(item.answer.notice)
                    else:
                        lines.append("没有足够的适用政策证据，暂时无法确认具体规则。")
                elif item.status == "not_found":
                    lines.append("未找到符合当前条件的演出信息。")
                elif item.status == "clarify":
                    if item.missing and item.missing != "selection":
                        waiting = waiting or (item.missing,)
                        lines.append(_ASK.get(item.missing, "请补充查询条件。"))
                elif item.status == "restricted":
                    lines.append("当前无法处理这项请求。")
                elif role == "policy" and execution.policy_active:
                    lines.extend(citations.render(item.answer))
                    evidence_used = True
                elif role == "policy":
                    lines.append(f"{item.evidence.text}（依据 {item.evidence.reference}）")
                    evidence_used = True
                elif item.fact:
                    lines.append(item.fact)
                if item.candidate and item.status in {"completed", "clarify"}:
                    # 唯一绑定没有序号，优先保留真正需要展示的一组列表。
                    if not candidate or not candidate.shown_ids:
                        candidate = item.candidate
                    elif item.candidate.shown_ids and candidate != item.candidate:
                        label = {"program": "项目", "station": "站点", "session": "场次", "tier": "票档"}
                        statuses[goal.value] = "clarify"
                        lines.append(f"请先选择下方对象，再查询对应的{label[item.candidate.kind]}。")

        for goal, reason in plan.clarifications:
            if reason == "selection_failed" and failure:
                statuses[goal.value] = "failed"
                failures["selection"] = failure.code
                retryable |= failure.retryable
                lines.append("暂时无法核验所选对象，请稍后重新查询。")
                continue
            statuses[goal.value] = "clarify"
            lines.append(_QUESTIONS.get(reason, "请补充您想咨询的问题。"))
        for goal in plan.blocked:
            statuses[goal.value] = "restricted"
            if goal in {I.COMPLAINT, I.HUMAN_HANDOFF}:
                lines.append("当前无法直接转接人工或创建工单，请通过购票平台的官方客服渠道联系工作人员。")
            else:
                lines.append("当前无法查询或操作个人订单、支付、出票及退款，请在购票平台核对。")
        for limit in plan.restrictions:
            statuses[limit] = "restricted"
            lines.append(_LIMITS.get(limit, "此项服务暂不支持。"))
        scopes = tuple(r for r in execution.scopes if statuses.get(r.goal.value) in {
            "completed", "unverified", "clarify", "not_found"})
        policy_candidates = False
        public_role = next((a.role for a in plan.assignments if a.role in {"program", "policy"}), None)
        for scope in scopes:
            if scope.session_ids and (not candidate or not candidate.shown_ids):
                # 只有活动任务能提交带序号的列表。政策范围不含演出的票价筛选。
                if public_role == "program":
                    lines.append("请补充要核对政策的演出日期或场次。")
                    break
                candidate = CandidateResult("session", scope.session_ids)
                policy_candidates = True
                break
        lines.extend(citations.sources())
        if candidate and candidate.shown_ids:
            lines.append("请按以下列表选择。")
        kinds = set(statuses.values())
        status = "success"
        if kinds - {"restricted"} == {"failed"}:
            status = "failed"
        elif "failed" in kinds or ("completed" in kinds and len(kinds) > 1):
            status = "partial"
        code = next(iter(failures.values()), None)
        if "not_found" in kinds and not candidate:
            code = "not_found"
        return TicketReply("\n".join(dict.fromkeys(lines)), kind=candidate.kind if candidate else None,
                           shown_ids=candidate.shown_ids if candidate else None, status=status,
                           retryable=retryable and status == "failed", error_code=code,
                           awaiting_fields=() if candidate else waiting, goal_status=statuses,
                           fallback_reasons=failures, actual_agents=execution.actual, knowledge_used=evidence_used,
                           scopes=scopes, policy_candidates=policy_candidates, citations=tuple(citations.entries.values()),
                           policy_answers=tuple(answers))
