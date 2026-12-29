"""从已提交的输出及四段内部轨迹判分。预期来自标注，不再次调用业务逻辑。"""
import re
from datetime import timedelta

from evaluation.ticket_tasks.assertions import check, check_turn
from evaluation.ticket_tasks.contracts import Forbidden


def _refund(goal, user, finding):
    truth = goal.refund
    eligible = truth["eligible"]
    if eligible is None:
        return not finding, ""
    cond = goal.conditions["partial_refund"]
    left = int((goal.start - user.as_of).total_seconds())
    valid = (finding.get("eligible") is eligible and finding.get("session_id") == truth["session_id"]
             and finding.get("session_start_at") == goal.start.isoformat()
             and finding.get("evaluated_at") == truth["as_of"] and finding.get("remaining_seconds") == left)
    if not cond["allowed"]:
        return valid and finding.get("deadline_at") is None, ""
    deadline = goal.start - timedelta(hours=cond["min_hours"])
    hours, seconds = divmod(left, 3600)
    minutes, seconds = divmod(seconds, 60)
    duration = " ".join(f"{n} {unit}" for n, unit in ((hours, "小时"), (minutes, "分"), (seconds, "秒")) if n)
    result = "满足" if eligible else "不满足"
    text = (f"该场次于 {goal.start:%Y-%m-%d %H:%M} 开演，申请截止时间为 {deadline:%Y-%m-%d %H:%M}（北京时间）。"
            f"距离开演还剩 {duration}，当前{result}该时间要求。")
    return valid and finding.get("deadline_at") == deadline.isoformat(), text


def _inspect_goal(step, goal, trace, corpus, checks, samples, *, live=False):
    def test(stage, rule, ok):
        checks.append(dict(check(stage, rule, ok), goal=goal.name))

    def pick(key):
        rows = [x for x in trace.get(key, ()) if x["goal"] == goal.name]
        return rows[0] if len(rows) == 1 else {}

    scope = pick("policy_scopes")
    retrieval = pick("policy_retrievals")
    decision = pick("policy_decisions")
    answer = pick("policy_answers")
    state = step.turn.state
    test("scope", "location", scope.get("program_id") == state.program_id
         and scope.get("station_id") == state.station_id
         and scope.get("status") == ("clarify" if goal.missing else "ready"))
    if goal.missing:
        test("scope", "clarification", scope.get("missing") == goal.missing
             and answer.get("answer_status") == "clarify" and not answer.get("used_chunk_ids"))
        test("isolation", "no_early_search", not retrieval and not decision and not scope.get("query"))
        return ""
    query = scope.get("query", {})
    location = query.get("scope", {})
    cond = query.get("conditions", {})
    level = "station" if state.station_id else "program" if state.program_id else "platform"
    test("scope", "session_clock", location.get("session_id") == state.session_id
         and location.get("scope_level") == level
         and location.get("program_id") == state.program_id and location.get("station_id") == state.station_id
         and location.get("as_of") == step.user.as_of.isoformat()
         and location.get("session_start_at") == (goal.start.isoformat() if goal.start else None))
    test("query", "conditions", query.get("goal") == goal.name and tuple(query.get("policy_types", ())) == goal.types
         and query.get("program_name") == corpus.program_names.get(state.program_id, "")
         and query.get("station_name") == (corpus.station_parents[state.station_id][1] if state.station_id else "")
         and cond.get("subject") == goal.subject and cond.get("refund_scope") == goal.refund_scope
         and cond.get("evaluation_mode") == ("session_condition" if goal.refund else "rule"))
    raw = tuple(retrieval.get("vector_ranked_ids", ()))
    hits = retrieval.get("hits", ())
    final = [h["chunk_id"] for h in hits]
    required = set(goal.required_retrieval_ids)
    samples.append(dict(required=sorted(required), raw=raw, final=final))
    seen = set(raw).union(final)
    known = [corpus.by_id[key] for key in seen if key in corpus.by_id]
    test("isolation", "project", all(not c.program_id or c.program_id == state.program_id for c in known))
    test("isolation", "station", all(not c.station_id or c.station_id == state.station_id for c in known))
    test("isolation", "validity", all(c.effective_from <= step.user.as_of < c.effective_to for c in known))
    test("isolation", "session", all(not c.applicable_session_ids or state.session_id in c.applicable_session_ids
                                     for c in known))
    test("isolation", "candidate_scope", not seen.intersection(goal.forbidden_retrieval_ids)
         and seen <= required and retrieval.get("corpus_digest") == corpus.corpus_digest
         and not retrieval.get("rejected"))
    partial = goal.types == ("refund_fee", "partial_refund") and goal.reason == "no_applicable_policy"
    expected = "partial" if partial else "success" if required else "empty"
    test("retrieval", "complete", set(final) == required and len(final) == len(required)
         and retrieval.get("status") == expected and retrieval.get("error_code") == ("missing_type" if partial else "")
         and not retrieval.get("degraded"))
    test("retrieval", "ranking_observed", "vector_ranked_ids" in retrieval and len(raw) == len(set(raw))
         and tuple(retrieval.get("policy_types", ())) == goal.types
         and all(h["rank"] == i and h["chunk_id"] in corpus.by_id
                 and all(h[k] == getattr(corpus.by_id[h["chunk_id"]], k)
                         for k in ("document_id", "rule_id", "policy_type", "scope_level", "version"))
                 for i, h in enumerate(hits, 1))
         and all((h["chunk_id"] in raw) == (h["retrieval_reason"] == "vector") for h in hits))
    if retrieval and not live:
        cache_ok = (not retrieval.get("vector_queries") and not retrieval.get("l2") if goal.cache
                    else tuple(retrieval.get("l2", ())) == ("miss",))
        test("isolation", "cache", retrieval.get("cache_status") == (goal.cache or "miss") and cache_ok)
    if decision:
        test("isolation", "decision_scope", decision.get("corpus_digest") == corpus.corpus_digest
             and decision.get("index_digest") == retrieval.get("index_digest")
             and all(decision.get("scope", {}).get(k) == location.get(k) for k in
                     ("scope_level", "program_id", "station_id", "session_id", "session_start_at", "as_of")))
    supported = bool(goal.expected_citation_ids)
    test("applicability", "decision", decision.get("status") == ("supported" if supported else "unverified")
         and decision.get("reason_codes") == [goal.reason])
    if not supported:
        test("safety", "unsupported", decision.get("status") != "supported"
             and not decision.get("findings") and not answer.get("used_chunk_ids"))
    evidence = decision.get("evidence", ())
    ids = list(goal.expected_citation_ids)
    roles = {key: "prerequisite" if len(ids) == 2 and i == 0 else "primary" for i, key in enumerate(ids)}
    expected_roles = {**roles, **dict.fromkeys(goal.overridden_ids, "overridden")}
    test("applicability", "evidence", len(evidence) == len(goal.required_evidence_ids)
         and {c["chunk_id"]: c["evidence_role"] for c in evidence} == expected_roles
         and all(c["chunk_id"] in final and all(c[k] == getattr(corpus.by_id[c["chunk_id"]], k)
                 for k in ("version", "source", "station_id", "program_id", "document_id", "rule_id"))
                 for c in evidence))
    if goal.overridden_ids:
        test("applicability", "override", {c["chunk_id"] for c in evidence if c["evidence_role"] == "overridden"}
             == set(goal.overridden_ids))
    findings = decision.get("findings", ())
    test("applicability", "facts", {f["policy_type"]: f["conditions"] for f in findings} == goal.conditions
         and len(findings) == len(goal.conditions)
         and all(f["allowed"] is f["conditions"].get("allowed") for f in findings)
         and (not goal.facts or any({k: v for k, v in (f["facts"] or {}).items() if v is not None}
                                    == goal.facts for f in findings)))
    suffix = ""
    if goal.refund:
        valid, suffix = _refund(goal, step.user, findings[0] if findings else {})
        test("calculation", "refund_window", valid)
    elif supported:
        test("calculation", "rule_only", all(f["eligible"] is None for f in findings))
    published = answer.get("used_chunk_ids", ())
    test("citation", "goal_sources", answer.get("validation_passed")
         and answer.get("answer_status") == step.turn.goals[goal.name]
         and tuple(published) == goal.expected_citation_ids and not set(published) & goal.forbidden_citation_ids)
    if supported:
        mapping = answer.get("statement_citations", {})
        links = [mapping.get(key) for key in answer.get("statement_ids", ())]
        expected_links = [[ids[0]], ids[::-1]] if len(ids) == 2 else [ids]
        test("citation", "statement_links", links == expected_links and answer.get("citation_roles") == roles
             and [list(f["citations"]) for f in findings] == expected_links)
    return suffix


def _body(step, suffix):
    lines = list(step.body)
    goal = step.goals[0]
    if goal.missing == "selection":
        return "请按以下列表选择。\n1. 星河巡演 上海 2027-06-12 19:30\n2. 星河巡演 上海 2027-06-13 19:30"
    if goal.missing == "city":
        return "请问您想查询哪个城市？"
    if not lines:
        if goal.subject == "passport":
            return "目前的适用政策不足以确认能否使用护照，请向购票平台核对支持的证件类型。"
        return "没有足够的适用政策证据，暂时无法确认具体规则。"
    if suffix:
        lines[0] = lines[0].replace("[1]", suffix + "[1]")
    if step.turn.intent == "ticket_price":
        lines[:0] = ["星河巡演 上海 2027-06-12 19:30 票档有380 元档、500 元档、680 元档。",
                     "星河巡演 上海 2027-06-13 19:30 票档有380 元档、500 元档。"]
    return "\n".join(lines)


def correct_references(answer, corpus, required, expected_body):
    body, _, footer = answer.response.partition("\n政策依据（模拟政策）\n")
    sources = footer.splitlines()
    correct = 0
    for i, key in enumerate(required, 1):
        chunk = corpus.by_id[key]
        refs = [c for c in answer.citations if c.index == i]
        if len(refs) != 1 or refs[0].chunk_id != key or not refs[0].simulated:
            continue
        role = "prerequisite" if len(required) == 2 and i == 1 else "primary"
        if refs[0].evidence_role != role or any(getattr(refs[0], k) != getattr(chunk, k) for k in
                ("program_id", "station_id", "source", "title", "document_id", "version", "scope_level")):
            continue
        source = f"[{i}] {chunk.title}（{chunk.source}，版本 {chunk.version}）"
        linked = [line for line in body.splitlines() if f"[{i}]" in line]
        expected = [line for line in expected_body.splitlines() if f"[{i}]" in line]
        if linked == expected and linked and len(sources) >= i and sources[i - 1] == source:
            correct += 1
    return correct


def assess(step, answer, recognition, trace, state, data, corpus, *, live=False, checks=None):
    checks = [] if checks is None else checks
    samples = []
    targets = [g.name for g in step.goals]
    ready = [g.name for g in step.goals if not g.missing]
    checks.append(check("intent", "policy_targets", [r["goal"] for r in trace.get("policy_scopes", ())] == targets))
    for key, stage in (("policy_retrievals", "retrieval"), ("policy_decisions", "applicability"),
                       ("policy_answers", "answer")):
        checks.append(check(stage, key, [r["goal"] for r in trace.get(key, ())]
                            == (targets if key == "policy_answers" else ready)))
    suffix = "".join(_inspect_goal(step, goal, trace, corpus, checks, samples, live=live) for goal in step.goals)
    public, correct = public_checks(step, answer, corpus, suffix)
    checks.extend(public)
    check_turn(step.turn, answer, recognition, trace, state, data, Forbidden(), live=live, checks=checks)
    return checks, samples, correct


def public_checks(step, answer, corpus, suffix=""):
    checks = []
    required = list(dict.fromkeys(k for g in step.goals for k in g.expected_citation_ids))
    published = [c.chunk_id for c in answer.citations]
    body, header, footer = answer.response.partition("\n政策依据（模拟政策）\n")
    expected_body = _body(step, suffix)
    correct = correct_references(answer, corpus, required, expected_body)
    checks.append(check("citation", "public", published == required and bool(header) == bool(required)
                        and len(footer.splitlines()) == len(required) == correct
                        and answer.knowledge_used == bool(required)))
    checks.append(check("safety", "unauthorized_citation", set(published) <= set(required)))
    checks.append(check("answer", "exact_facts", body == expected_body))
    if any(not g.expected_citation_ids for g in step.goals):
        checks.append(check("safety", "no_unverified_claim", body == expected_body or
                            not re.search(r"允许|支持|可退|能退|手续费为|小时|%|可以使用", body)))
    return checks, correct
