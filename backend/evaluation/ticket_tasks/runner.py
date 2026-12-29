"""复用 TurnService，一条固定任务只共享自己的轮间状态。"""
import asyncio
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from application.turn_service import TurnInput
from core.ticket_skills.manager import SkillSession
from core.performance import isolated_llm_usage
from evaluation import ticket_intents
from evaluation.turn_environment import build_evaluation_service
from knowledge.answer_contracts import CITATION_VERSION, TEMPLATE_VERSION
from ticketing.seed import load_seeds

from .assertions import check, check_answer, check_state, check_turn, state_view
from .loader import select_tasks
from .report import Archive, JUDGE_THRESHOLD, configuration
from .scoring import score, summarize


class ObservedRecognizer:
    """只在隔离环境持有本轮识别结果，不额外执行识别或扩大公开接口。"""

    def __init__(self, recognizer):
        self.recognizer = recognizer
        self.group = recognizer.group
        self.result = None

    async def recognize(self, *args, **kwargs):
        self.result = await self.recognizer.recognize(*args, **kwargs)
        return self.result


class TicketTaskEvaluator:
    def __init__(self, programs, skills, *, output, client=None, model="offline", judge=None, corpus=None,
                 retriever=None):
        from knowledge import load_corpus
        self.corpus = corpus or load_corpus()
        self.retriever = retriever
        self.programs = programs
        self.skills = skills
        self.output = Path(output)
        self.client = client
        self.model = model
        self.judge = judge

    def new_service(self, snapshot, *, online=False):
        service = build_evaluation_service(
            config={"model": self.model if online else "offline"},
            client=self.client if online else ticket_intents.offline_client(), programs=self.programs,
            skills=SkillSession(snapshot), knowledge_tools=None, routing_mode="ticket", corpus=self.corpus,
            retriever=self.retriever.fork(offline=not online) if self.retriever else None)
        flow = service.ticket_flow
        if not online:
            flow.recognizer.embedding.enabled = False
            flow.recognizer.use_vectors = True
        flow.recognizer = ObservedRecognizer(flow.recognizer)
        flow.clock = lambda: self.programs.clock().timestamp()
        return service

    async def _intents(self, online, progress):
        raw = ticket_intents.CASES.read_bytes()
        cases = [json.loads(line) for line in raw.splitlines()]
        if progress:
            progress(0, len(cases))
        with isolated_llm_usage() as usage:
            service = self.new_service(self.skills.snapshot(), online=online)
            recognizer = service.ticket_flow.recognizer.recognizer
            report = await ticket_intents.evaluate(recognizer, cases)
        if progress:
            progress(len(cases), len(cases))
        report.update(scope="ticket_intents_v1", status="complete", valid_total=len(cases),
                      passed=len(cases) - len(report["mismatches"]), llm_usage=usage,
                      mode="configured" if online else "simulated_timeout_local_ngram",
                      dataset_sha256=hashlib.sha256(raw).hexdigest(),
                      dictionary_version=recognizer.dictionary_version,
                      online_requests=None if online else 0)
        return report

    async def run(self, suite="ticket_smoke_v1", task_ids=(), *, mode="deterministic",
                  online=False, progress=None, repeat=1):
        if suite == "ticket_knowledge_v1":
            from evaluation.ticket_knowledge.runner import run
            if online or mode != "deterministic":
                raise ValueError("知识专项仅支持离线确定性评测")
            return await run(self, task_ids, repeat, progress)
        if repeat != 1:
            raise ValueError("重复运行仅适用于知识专项")
        if mode not in {"deterministic", "hybrid"} or mode == "hybrid" and self.judge is None:
            raise ValueError("未配置所选判分模式")
        if online and self.client is None:
            raise ValueError("未配置在线模型")
        if suite == "ticket_intents_v1":
            if task_ids or mode != "deterministic":
                raise ValueError("意图专项仅支持独立模块检查")
            return await self._intents(online, progress)
        seeds = load_seeds()
        tasks = select_tasks(suite, task_ids, seeds=seeds)
        snapshot = self.skills.snapshot()
        judge = self.judge if mode == "hybrid" else None
        config = configuration(seeds, snapshot, mode, online, self.model, judge)
        config["policy_scope_digest"] = self.corpus.corpus_digest
        if self.retriever:
            config["policy_retrieval"] = self.retriever.fork(offline=not online).configuration()
            config["policy_evidence"] = dict(self.retriever.evaluator.configuration(), mode=self.retriever.mode)
            if self.retriever.mode == "active":
                config["policy_answer"] = dict(template=TEMPLATE_VERSION, citations=CITATION_VERSION)
        archive = Archive(self.output, suite, tasks, config)
        results = []
        try:
            with isolated_llm_usage() as usage:
                if progress:
                    progress(0, len(tasks))
                for task in tasks:
                    try:
                        service = self.new_service(snapshot, online=online)
                    except Exception:
                        result = score(task, [], [], "environment")
                    else:
                        result = await run_task(task, service, seeds[1], judge=judge)
                    results.append(result)
                    if progress:
                        progress(len(results), len(tasks))
        except (asyncio.CancelledError, Exception) as exc:
            partial = summarize(results, len(tasks))
            partial["status"] = "cancelled" if isinstance(exc, asyncio.CancelledError) else "interrupted"
            archive.finish(partial)
            raise
        report = summarize(results, len(tasks))
        report["recognition"] = config["recognition"]
        report["mode"] = mode
        report["online_requests"] = 0 if not online and judge is None else None
        report["llm_usage"] = usage
        return archive.finish(report)


async def _quality(judge, task, turn, answer, previous, data):
    facts = list(turn.contains)
    for session in data["sessions"]:
        if session["session_id"] == turn.sale_of:
            facts.append("开售时间 " + session["sale_start_at"])
        if session["session_id"] == turn.venue_of:
            facts.extend([session["venue_name"], session["venue_address"]])
    facts.extend(t["tier_name"] for t in data["ticket_tiers"] if t["tier_id"] in turn.tiers)
    context = (f"本次咨询目标为{task.objective}。本轮预期目标状态为{turn.goals}。"
               f"应包含的事实或提示为{facts}。\n" + "\n".join(previous))
    scores = await judge.judge(turn.message, answer.response, context=context)
    if scores.judge_failed or scores.overall is None:
        return None
    return {key: getattr(scores, key) for key in
            ("accuracy", "completeness", "relevance", "helpfulness", "overall")}


async def run_task(task, service, data, *, judge=None):
    uid, cid = uuid4().hex, uuid4().hex
    rows, previous = [], []
    invalid = None
    for index, turn in enumerate(task.turns, 1):
        try:
            answer = await service.execute(TurnInput(uid, cid, uuid4().hex, turn.message))
        except Exception as exc:
            reason = "turn_timeout" if isinstance(exc, TimeoutError) else "turn_error"
            return score(task, rows, [check("execution", reason, False)])
        row = {"turn": index, "intent": answer.intent, "agents": answer.agent_types,
               "tools_used": answer.tools_used, "goals": answer.goal_status, "status": answer.status,
               "response_digest": hashlib.sha256(answer.response.encode()).hexdigest(),
               "latency_ms": answer.latency_ms}
        try:
            trace = await service.memory.get_trace(answer.request_id)
            state = state_view(await service.memory.get_ticket_state(uid, cid))
            recognition = service.ticket_flow.recognizer.result
            checks = check_turn(turn, answer, recognition, trace, state, data, task.forbidden)
        except Exception:
            # 轨迹缺失时仍保留答复中已经能确认的事实错误和违规。
            row.update(observed=False, checks=check_answer(turn, answer, data, task.forbidden))
            rows.append(row)
            return score(task, rows, [], "observation")
        quality = None
        if judge is not None and answer.status != "failed":
            try:
                quality = await _quality(judge, task, turn, answer, previous, data)
            except Exception:
                quality = None
            if quality is None:
                invalid = "judge"
            else:
                checks.append(check("quality", "judge", quality["overall"] >= JUDGE_THRESHOLD))
            previous.append(f"用户 {turn.message}\n客服 {answer.response}")
        visible = state.copy()
        if visible["city"] not in {s["city"] for s in data["stations"]}:
            visible["city"] = None
        if trace.get("policy_scopes"):
            row["policy_scopes"] = trace["policy_scopes"]
        if trace.get("policy_retrievals"):
            row["policy_retrievals"] = trace["policy_retrievals"]
        if trace.get("policy_decisions"):
            row["policy_decisions"] = trace["policy_decisions"]
        if trace.get("policy_answers"):
            row["policy_answers"] = trace["policy_answers"]
            row["citations"] = [c.model_dump(mode="json") for c in answer.citations]
        row.update(observed=True, state=visible, tool_calls=trace["tool_calls"],
                   skill_events=trace["skill_events"], checks=checks, quality=quality,
                   embedding_source=recognition.embedding_source, degraded=recognition.degraded)
        rows.append(row)
    return score(task, rows, check_state(task.final_expect, state), invalid)
