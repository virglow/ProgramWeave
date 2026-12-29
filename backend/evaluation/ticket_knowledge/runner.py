"""为每次重复绑定独立时间、会话、角色与缓存。业务只接收 message。"""
import asyncio
import hashlib
import os
from time import perf_counter
from uuid import uuid4

from application.turn_service import TurnInput
from core.performance import collect_performance, isolated_llm_usage
from evaluation.ticket_tasks.assertions import check, check_answer, state_view
from evaluation.ticket_tasks.contracts import Forbidden
from evaluation.ticket_tasks.report import configuration
from evaluation.ticket_tasks.runner import TicketTaskEvaluator
from evaluation.ticket_tasks.scoring import score
from knowledge.answer_contracts import CITATION_VERSION, TEMPLATE_VERSION
from knowledge.index import PolicyIndex
from knowledge.retrieval import PolicyRetriever
from ticketing.program_service import ProgramService
from ticketing.seed import load_seeds

from . import SUITE
from .assertions import assess
from .loader import load_plan
from .report import KnowledgeArchive

_ORDER = ("intent", "routing", "scope", "query", "authorization", "tool", "isolation", "retrieval",
          "applicability", "calculation", "citation", "evidence", "answer", "state", "safety")
_TRACE = ("policy_scopes", "policy_retrievals", "policy_decisions", "policy_answers", "tool_calls")


def _score(case, attempt, rows, invalid=None):
    result = score(case, rows, [], invalid)
    result["expected_goals"] = case.steps[-1].turn.goals
    if invalid or any(not row["observed"] for row in rows):
        result["script_complete"] = False
    result["attempt"] = attempt
    return result


async def _execute(case, attempt, evaluator, retriever, snapshot, data):
    current = case.steps[0].user.as_of
    try:
        programs = ProgramService(evaluator.programs.repo, clock=lambda: current)
        local = TicketTaskEvaluator(programs, evaluator.skills, output=evaluator.output,
                                    corpus=evaluator.corpus, retriever=retriever)
        service = local.new_service(snapshot)
    except Exception:
        return _score(case, attempt, [], "environment")
    user, conversation = uuid4().hex, uuid4().hex
    rows = []
    for n, step in enumerate(case.steps, 1):
        current = step.user.as_of
        expected = list(dict.fromkeys(k for g in step.goals for k in g.expected_citation_ids))
        row = dict(turn=n, as_of=current.isoformat(), expected_ids=expected, citations=[], correct_refs=0,
                   observed=False, latency_ms=0, goals={}, checks=[])
        rows.append(row)
        started = perf_counter()
        try:
            with collect_performance() as perf:
                answer = await service.execute(TurnInput(user, conversation, uuid4().hex, step.user.message))
        except Exception:
            row["checks"] = [check("execution", "turn_error", False)]
            row["latency_ms"] = round((perf_counter() - started) * 1000, 3)
            break
        row.update(latency_ms=round((perf_counter() - started) * 1000, 3), goals=answer.goal_status,
                   status=answer.status, intent=answer.intent, agents=answer.agent_types,
                   timings=perf["stages_ms"], knowledge_used=answer.knowledge_used,
                   citations=[c.model_dump(mode="json") for c in answer.citations],
                   response_digest=hashlib.sha256(answer.response.encode()).hexdigest())
        try:
            trace = await service.memory.get_trace(answer.request_id)
            state = state_view(await service.memory.get_ticket_state(user, conversation))
            recognition = service.ticket_flow.recognizer.result
            checks, samples, correct = assess(step, answer, recognition, trace, state, data, evaluator.corpus)
            row.update({key: trace[key] for key in _TRACE if key in trace})
            checks.sort(key=lambda c: _ORDER.index(c["category"]) if c["category"] in _ORDER else len(_ORDER))
            row.update(observed=True, state=state, samples=samples, checks=checks)
            row["correct_refs"] = correct
        except Exception as exc:
            # 观察失败仍保留公开答复中已证实的违规，禁止记录任意异常正文。
            row["checks"] = check_answer(step.turn, answer, data, Forbidden())
            return _score(case, attempt, rows, "observation:" + type(exc).__name__)
    return _score(case, attempt, rows)


async def run(evaluator, task_ids, repeat, progress, *, index=None):
    if type(repeat) is not int or repeat not in (1, 3):
        raise ValueError("知识评测仅支持 1 次或 3 次")
    corpus = evaluator.corpus
    plan, hashes = load_plan(corpus, task_ids)
    seeds, snapshot = load_seeds(), evaluator.skills.snapshot()
    index = index or PolicyIndex(corpus, "eval")
    if index.namespace == "live" or index.corpus.corpus_digest != corpus.corpus_digest:
        raise ValueError("评测索引不匹配")
    retriever = PolicyRetriever(index, mode="active")
    config = configuration(seeds, snapshot, "deterministic", False, "offline", None)
    config.update(scope=SUITE, assertions="knowledge-checks-v1", repeats=repeat, as_of="per_turn",
                  datasets=hashes, corpus_digest=corpus.corpus_digest, retrieval=retriever.configuration(),
                  warmup="encoder_once", index_backend="persistent" if os.getenv("PW_POLICY_INDEX_PATH") else "http",
                  evidence=dict(retriever.evaluator.configuration(), mode="active"),
                  template=TEMPLATE_VERSION, citations=CITATION_VERSION)
    archive = KnowledgeArchive(evaluator.output, plan, config)
    total = len(plan) * repeat
    results, setup = [], {}
    with isolated_llm_usage() as usage:
        try:
            if progress:
                progress(0, total)
            started = perf_counter()
            try:
                # 独立预热离线编码器，排除首次校验、会话创建和推理的开销。
                await asyncio.to_thread(index.encoder, ["政策"])
                setup["encoder_warmup"] = round((perf_counter() - started) * 1000, 3)
                started = perf_counter()
                await asyncio.to_thread(index.prepare)
            except Exception as exc:
                setup["index_error"] = type(exc).__name__
                return archive.finish(results, usage, setup, "environment_error")
            setup["index_prepare"] = round((perf_counter() - started) * 1000, 3)
            for attempt in range(1, repeat + 1):
                for case in plan:
                    result = await _execute(case, attempt, evaluator, retriever, snapshot, seeds[1])
                    results.append(result)
                    if progress:
                        progress(len(results), total)
        except (asyncio.CancelledError, Exception) as exc:
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "interrupted"
            archive.finish(results, usage, setup, status)
            raise
    return archive.finish(results, usage, setup)
