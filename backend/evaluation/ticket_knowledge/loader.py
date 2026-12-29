"""冻结样本，按 ID 关联独立 KB/RF 真值。绝不引用业务判断器或模板。"""
import hashlib
from pathlib import Path

from evaluation.ticket_tasks.contracts import StateExpect, TaskTurn
from knowledge.corpus import ROOT, _decode
from ticketing.seed import SEEDS, instant

from . import SUITE
from .contracts import Case, Goal, Labels, Script, Step

ROOT_EVAL = ROOT.parents[1] / "knowledge_eval/v1"


def _by_id(rows, field):
    result = {r[field]: r for r in rows}
    if len(result) != len(rows):
        raise ValueError("任务或真值编号重复")
    return result


def _ids(prefix, count, digits=3):
    return [f"{prefix}{i:0{digits}}" for i in range(1, count + 1)]


def _step(user, note, kb, rf, labels, corpus):
    base = kb[note.kb]
    label = labels[note.kb]
    refund = rf[note.rf] if note.rf else None
    intent = base["intent"]
    kind = base["policy_type"]
    pid = base["program_id"]
    station = note.station_id or base["station_id"]
    session = refund["session_id"] if refund else base["session_id"]
    start = None
    if session:
        parent, start = corpus.session_parents[session]
        if parent != station:
            raise ValueError("场次与标注站点冲突")
    if station and corpus.station_parents[station][0] != pid:
        raise ValueError("标注项目与站点冲突")
    if note.missing == "city":
        station = None
    status = "clarify" if note.missing else base["expected_status"]
    required = () if note.missing else tuple(base["required_chunks"])
    if refund and (instant(refund["as_of"]) != user.as_of or kind != refund["policy_type"]
                   or [corpus.by_id[k].document_id for k in required] != list(filter(None, [refund["document_id"]]))):
        raise ValueError("退票时钟或来源冲突")
    retrieval = label.required_retrieval_ids if label.required_retrieval_ids is not None else required
    citations = tuple(key for key in required if key not in label.overridden_ids)
    universe = frozenset(corpus.by_id)
    if (not set(required) <= set(retrieval) <= universe or set(label.overridden_ids) - set(required)
            or bool(citations) != (status == "completed") or set(citations) & set(base["forbidden_chunks"])):
        raise ValueError("候选、证据和引用标注冲突")
    scope = {"full_refund": "full", "partial_refund": "partial", "refund_fee": "full"}.get(kind)
    conditions = {}
    body = []
    types = (kind,)
    if label.prerequisite:
        pre = kb[label.prerequisite]
        types += (pre["policy_type"],)
        conditions[pre["policy_type"]] = pre["expected_conditions"]
        body.append(labels[label.prerequisite].statement + "[1]")
    if citations:
        conditions[kind] = base["expected_conditions"]
        body.append(label.statement + ("[1][2]" if label.prerequisite else "[1]"))
    subject = note.subject if refund else label.subject
    reason = note.missing or label.reason or ("policy_verified" if required else "no_applicable_policy")
    if refund and refund["eligible"] is not None and reason != "policy_prohibited":
        reason = "deadline_satisfied" if refund["eligible"] else "deadline_passed"
    goal = Goal(intent, types, subject, scope, retrieval, universe.difference(retrieval), required,
                label.overridden_ids, citations, universe.difference(citations), conditions, label.facts,
                reason, note.missing, refund, start, note.cache)
    goals, targets, agents, tools = [goal], {intent: status}, ("policy",), ()
    primary, secondary = intent, ()
    if note.extra == "ticket_price":
        primary, secondary = "ticket_price", (intent,)
        agents, tools = ("program", "policy"), ("resolve_program_context", "list_ticket_tiers")
        targets[primary] = "completed"
    if note.extra == "refund_execution":
        targets[note.extra] = "restricted"
        body.append("暂不办理退款，可以咨询公开退票规则。")
    if note.extra == "refund_fee_rule":
        secondary = (note.extra,)
        targets[note.extra] = "unverified"
        goals.append(Goal(note.extra, ("refund_fee", "partial_refund"), "general", "partial",
                          retrieval, universe.difference(retrieval), (), (), (), universe, {}, None,
                          "no_applicable_policy", None, None, None, None))
        body.append("没有足够的适用政策证据，暂时无法确认退票手续费规则。")
    state = StateExpect(active_intent=primary, program_id=pid, station_id=station, session_id=session,
                        ordered_ids=note.ordered_ids,
                        awaiting_fields=(note.missing,) if note.missing else ())
    turn = TaskTurn(message=user.message, intent=primary, secondary=secondary, agents=agents, tools=tools,
                    status="partial" if len(set(targets.values())) > 1 else "success", goals=targets,
                    state=state, expected_citations={intent: citations} if citations else {})
    return Step(user, turn, tuple(goals), tuple(body))


def load_plan(corpus, task_ids=(), root=ROOT_EVAL):
    manifest = _decode((root / "manifest.json").read_text(encoding="utf8"))
    paths = {"knowledge/v1/expected.jsonl": ROOT / "expected.jsonl",
             "v1/expected_cases.json": SEEDS / "expected_cases.json",
             "knowledge_eval/v1/tasks.jsonl": root / "tasks.jsonl",
             "knowledge_eval/v1/expectations.jsonl": root / "expectations.jsonl"}
    raw = {k: path.read_text(encoding="utf8") for k, path in paths.items()}
    hashes = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in raw.items()}
    if manifest != dict(suite=SUITE, version=1, tasks=36, turns=42, sha256=hashes):
        raise ValueError("知识评测清单或数据摘要不匹配")
    kb_text, rf_text, scripts, expected = raw.values()
    kb = _by_id([_decode(line) for line in kb_text.splitlines()], "case_id")
    rf = _by_id(_decode(rf_text), "case_id")
    tasks = [Script.model_validate(_decode(line)) for line in scripts.splitlines()]
    rows = [Labels.model_validate(_decode(line)) for line in expected.splitlines()]
    ids = _ids("KB-", 20) + _ids("RF", 8, 2) + _ids("KW-", 8)
    if (list(kb) + list(rf) != ids[:28] or [t.task_id for t in tasks] != ids
            or [e.task_id for e in rows] != ids or sum(len(t.turns) for t in tasks) != 42
            or len(set(task_ids)) != len(task_ids) or set(task_ids) - set(ids)):
        raise ValueError("知识任务编号或计划轮数无效")
    labels = {row.task_id: row.turns[0] for row in rows if row.task_id in kb}
    plan = []
    for task, row in zip(tasks, rows, strict=True):
        key = task.task_id
        if key in kb and (row.turns[0].kb != key or task.turns[0].message != kb[key]["question"]
                          or task.turns[0].as_of != instant(kb[key]["as_of"])):
            raise ValueError("知识问题或时钟与标注冲突")
        if key in rf and row.turns[0].rf != key:
            raise ValueError("退票编号与标注冲突")
        steps = tuple(_step(u, n, kb, rf, labels, corpus)
                      for u, n in zip(task.turns, row.turns, strict=True))
        if not task_ids or key in task_ids:
            plan.append(Case(key, task.version, steps))
    return tuple(plan), hashes
