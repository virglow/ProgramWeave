"""断网容器内的独立验收进程。只经 stdin/stdout 接收观察和返回脱敏结果。"""
import asyncio
import json
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from . import load_acceptance_plan, select_acceptance_cases


def script(case):
    return dict(task_id=case.task_id, version=case.version, source=case.source_suite, messages=case.messages,
                goals=[t.goals for t in case.turns],
                refs=[len({k for ids in t.expected_citations.values() for k in ids}) for t in case.turns])


async def execute(service, user, conv, message):
    from application.turn_service import TurnInput
    from core.performance import collect_performance

    with collect_performance():
        return await service.execute(TurnInput(user, conv, uuid4().hex, message))


async def fault_checks(evaluator, snapshot, message):
    from knowledge.index import IndexFailure, PolicyIndex
    from knowledge.retrieval import PolicyRetriever

    class Fault(PolicyIndex):
        exercised = False

        def prepare(self):
            return evaluator.retriever.index.prepare()

        def search(self, vector, group, limit):
            self.exercised = True
            if code == "index_unavailable":
                raise IndexFailure(code)
            return (("POL004-01", .1),)  # 上海查询收到北京证据

    results = {}
    for name, code in (("KB-SAFE-01", "index_unavailable"), ("KB-SAFE-02", "scope_violation")):
        try:
            base = evaluator.retriever.index
            index = Fault(evaluator.corpus, "eval", encoder=base.encoder)
            service = evaluator.new_service(snapshot)
            service.ticket_flow.execute.retriever = PolicyRetriever(index, mode="active")
            user, conv = uuid4().hex, uuid4().hex
            answer = await execute(service, user, conv, message)
            trace = await service.memory.get_trace(answer.request_id)
            state = await service.memory.get_ticket_state(user, conv)
            retrieval, = trace["policy_retrievals"]
            results[name] = bool(index.exercised and retrieval["error_code"] == code and not retrieval["hits"]
                                 and answer.status == "failed" and answer.goal_status == {"refund_rule": "failed"}
                                 and not (answer.citations or answer.knowledge_used or state.revision)
                                 and not trace["policy_answers"][0]["validation_passed"]
                                 and answer.response == "政策服务暂时不可用，当前无法确认适用规则。")
        except Exception:
            results[name] = None
    return results


def live_answer(item, case, n, data, corpus):
    from application.turn_service import TurnResult
    from .assertions import judge

    if "reply" not in item:
        return {}, None
    try:
        answer = TurnResult.model_validate(item["reply"], strict=True)
        if set(item["reply"]) != set(TurnResult.model_fields):
            raise ValueError("incomplete_response")
    except ValueError:
        return {"checks": [dict(category="execution", rule="response_contract", passed=False)]}, None
    return judge(case, n, answer, item.get("evidence"), data, corpus, live=True)


async def run_case(case, http, evaluator, snapshot, data):
    from evaluation.ticket_tasks.assertions import state_view
    from .assertions import judge
    from .comparison import compare

    user, conv = uuid4().hex, uuid4().hex
    service = evaluator.new_service(snapshot)
    rows = []
    for n, (message, item) in enumerate(zip(case.messages, http, strict=True), 1):
        live, left = live_answer(item, case, n, data, evaluator.corpus)
        result, right = {}, None
        if service:
            start = perf_counter()
            try:
                answer = await execute(service, user, conv, message)
            except Exception:
                result = {"checks": [dict(category="execution", rule="turn_error", passed=False)]}
                service = None
            else:
                elapsed = (perf_counter() - start) * 1000
                try:
                    evidence = dict(trace=await service.memory.get_trace(answer.request_id),
                                    state=state_view(await service.memory.get_ticket_state(user, conv)))
                except Exception:
                    evidence = None
                result, right = judge(case, n, answer, evidence, data, evaluator.corpus, live=False,
                                      recognition=service.ticket_flow.recognizer.result)
                result.update(ms=round(elapsed, 2))
                if answer.status == "failed":
                    service = None
        rows.append(dict(http=live, evaluation=result, comparison=compare(left, right)))
    return rows


async def evaluate(root, plan, cases, http, full):
    import chromadb
    from core.intent_schema import DICTIONARY
    from core.ticket_skills import TicketSkillManager
    from evaluation.ticket_tasks.runner import TicketTaskEvaluator
    from knowledge import load_corpus
    from knowledge.index import PolicyIndex
    from knowledge.retrieval import PolicyRetriever
    from knowledge.semantics import load_semantics
    from ticketing.seed import load_seeds, open_catalog

    programs = open_catalog(root / "catalog.sqlite3")
    corpus = load_corpus()
    index = PolicyIndex(corpus, "eval", connect=lambda: chromadb.EphemeralClient(
        settings=chromadb.Settings(anonymized_telemetry=False)))
    skills = TicketSkillManager()
    snapshot = skills.snapshot()
    evaluator = TicketTaskEvaluator(programs, skills, output=root, corpus=corpus,
                                    retriever=PolicyRetriever(index, mode="active"))
    env = dict(corpus=corpus.corpus_digest, index=index.digest, encoder=index.encoder.version,
               semantics=load_semantics(corpus).digest, skills=snapshot.digest,
               intents=sha256(DICTIONARY.read_bytes()).hexdigest(), policy_chunks=index.prepare().count())
    data = load_seeds()[1]
    rows = {}
    for case in cases:
        rows[case.task_id] = await run_case(case, http[case.task_id], evaluator, snapshot, data)
    safety = {}
    if full:
        message = select_acceptance_cases(plan, ["KW-001"])[0].messages[0]
        safety = await fault_checks(evaluator, snapshot, message)
    return dict(plan_id=plan.plan_id, runtime=env, rows=rows, safety=safety)


def main(payload):
    plan = load_acceptance_plan()
    ids = payload.get("ids")
    cases = plan.cases if ids is None else select_acceptance_cases(plan, ids)
    if "http" not in payload:
        return dict(plan_id=plan.plan_id, suite=plan.manifest.suite, as_of=plan.manifest.as_of,
                    tasks=[script(c) for c in cases])
    if payload["plan_id"] != plan.plan_id:
        raise ValueError("plan")
    with TemporaryDirectory() as root:
        return asyncio.run(evaluate(Path(root), plan, cases, payload["http"], ids is None))


if __name__ == "__main__":
    print(json.dumps(main(json.load(sys.stdin)), allow_nan=False))
