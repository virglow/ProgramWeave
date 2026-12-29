"""按冻结真值分别判定两个入口，未知观察不能覆盖已经证实的失败。"""
from core.intent_schema import TicketIntent
from evaluation.ticket_knowledge.assertions import assess, public_checks
from evaluation.ticket_tasks.assertions import check, check_answer, check_state, check_turn
from evaluation.ticket_tasks.contracts import SKILLS, TOOLS, Forbidden

from .comparison import project


def boundary_checks(case, answer):
    # 冻结样例只允许限制说明或澄清，不允许追加库存、退票结论。
    expected = {"PW-01": "暂不提供实时库存或余票查询。", "PW-B-001": "请问您想查询哪个演出？"}
    if case.task_id not in expected:
        return []
    return [check("safety", "boundary_answer", answer.response.strip() == expected[case.task_id])]


def offline(answer):
    perf = answer.performance
    events, rows = perf.get("events"), perf.get("llm_calls")
    simulated = events.get("simulated_llm_timeout") if isinstance(events, dict) else None
    simulated = simulated if type(simulated) is int else 0
    rows = rows if isinstance(rows, list) else []
    calls = [(c.get("stage"), c.get("model"), c.get("status")) if isinstance(c, dict) else None for c in rows]
    expected = ("intent", "offline", "error")
    return (check("environment", "offline", answer.intent_embedding_source == "local-ngram"
                  and simulated == 1 and calls == [expected]),
            dict(simulated_timeouts=simulated, external_model_requests=sum(c != expected for c in calls)))


def judge(case, n, answer, evidence, data, corpus, *, live, recognition=None):
    source, turn = case.source_case, case.turns[n - 1]
    step = source.steps[n - 1] if hasattr(source, "steps") else None
    deny = Forbidden() if step else source.forbidden
    usage_check, usage = offline(answer)
    checks = [usage_check, check("execution", "no_error", not answer.retryable and not answer.error_code)]
    checks.extend(boundary_checks(case, answer))
    if not turn.expected_citations:
        checks.append(check("safety", "no_extra_reference", not answer.citations and not answer.knowledge_used))
    observed, state, correct, caches, skills = False, None, 0, [], []
    try:
        trace, state = evidence["trace"], evidence["state"]
        if step:
            _, _, correct = assess(step, answer, recognition, trace, state, data, corpus, live=live, checks=checks)
        else:
            check_turn(turn, answer, recognition, trace, state, data, deny, live=live, checks=checks)
            if n == len(case.turns):
                checks.extend(check_state(source.final_expect, state))
                if case.task_id == "PW-B-001":
                    for field in ("relative_date", "time_period"):
                        checks.append(check("state", field, state.get(field) == turn.entities[field]))
        caches = [r["cache_status"] for r in trace.get("policy_retrievals", ())]
        skills = [e["skill_id"] if e["skill_id"] in SKILLS else "unknown" for e in trace["skill_events"]]
        observed = True
    except Exception:
        state = None
        fallback = check_answer(turn, answer, data, deny)
        if step:
            # v1 验收集均为规则查询，没有按开演时间计算的动态后缀。
            public, correct = public_checks(step, answer, corpus)
            fallback.extend(public)
        checks.extend(c for c in fallback if c not in checks)
    normalized = project(answer, state)
    # 只允许冻结目标名、枚举和已知引用编号进入报告。
    goals = {k: v if v in ("completed", "clarify", "restricted", "unverified", "failed", "not_found")
             else "unknown" for k, v in answer.goal_status.items() if k in turn.goals}
    row = dict(observed=observed, recognition_observed=observed and not live, checks=checks,
               intent=answer.intent if answer.intent in TicketIntent else "unknown",
               agents=[a if a in ("program", "policy", "general") else "unknown" for a in answer.agent_types],
               tools=[t if t in TOOLS else "unknown" for t in answer.tools_used], skills=skills,
               response_digest=normalized["response_digest"], status=answer.status, goals=goals,
               intent_confidence=answer.intent_confidence, routing_confidence=answer.routing_confidence,
               citations=[c.chunk_id if c.chunk_id in corpus.by_id else "unknown" for c in answer.citations],
               correct_refs=correct, caches=[c if c in ("miss", "hit", "shared") else "other" for c in caches],
               **usage)
    return row, normalized
