"""每次运行独立归档。只有完整通过的任务集可以替换同配置的有效基线。"""
import hashlib
import json
import os
from datetime import datetime, timezone
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from core.intent_embedding import IntentEmbedding
from core.intent_schema import DICTIONARY
from evaluation.evaluator import LLMJudge
from evaluation.few_shot import JUDGE_FEW_SHOT_EXAMPLES, JUDGE_FEW_SHOT_VERSION

SCOPE = "ticket_tasks_v1"
JUDGE_THRESHOLD = 0.75
BACKEND = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = BACKEND.parent / "benchmarks/runs"


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def code_version():
    # 容器不依赖 .git。比较时保留代码差异，运行配置和任务版本单独标识。
    tree = hashlib.sha256()
    for pkg in ("agents/ticket", "application", "core", "knowledge", "ticketing", "tooling/ticket", "evaluation"):
        for file in sorted((BACKEND / pkg).rglob("*.py")):
            tree.update(file.relative_to(BACKEND).as_posix().encode())
            tree.update(file.read_bytes().replace(b"\r\n", b"\n"))
    return tree.hexdigest()


def configuration(seeds, snapshot, mode, online, model, judge):
    settings = {
        "scope": SCOPE, "assertions": "ticket-checks-v1", "fixture": "public_v1",
        "as_of": seeds[0]["as_of"], "seed_digest": digest(seeds), "skill_digest": snapshot.digest,
        "dictionary_digest": digest(json.loads(DICTIONARY.read_bytes())),
        "recognition": "configured" if online else "simulated_timeout_local_ngram",
        "recognition_model": model if online else "offline",
        "embedding": os.getenv("INTENT_EMBEDDING_PROVIDER", "auto") if online else "local",
        "embedding_enabled": os.getenv("INTENT_EMBEDDING_ENABLED", "true") if online else "true",
        "mode": mode, "repeats": 1, "cache": "per_task", "faults": [],
    }
    if online:
        settings.update(intent_timeout_s=float(os.getenv("ECHOMIND_INTENT_TIMEOUT_S", "8")),
                        intent_temperature=0.1, intent_max_tokens=512,
                        embedding_model=IntentEmbedding().status()["model"])
    if online or judge is not None:
        settings["endpoint_digest"] = digest(os.getenv("ANTHROPIC_BASE_URL") or "default")
    if judge is not None:
        settings["judge"] = {
            "model": getattr(judge, "_model", "") if isinstance(judge, LLMJudge) else "test",
            "threshold": JUDGE_THRESHOLD, "prompt": digest(LLMJudge.JUDGE_PROMPT),
            "examples": digest([JUDGE_FEW_SHOT_VERSION, JUDGE_FEW_SHOT_EXAMPLES]),
            "max_tokens": getattr(judge, "_max_tokens", None) if isinstance(judge, LLMJudge) else None,
            "timeout_s": judge._timeout if isinstance(judge, LLMJudge) else None,
        }
    return settings


def _write(path, data, *, lines=False):
    with path.open("x", encoding="utf8", newline="\n") as stream:
        for row in data if lines else [data]:
            json.dump(row, stream, ensure_ascii=False, allow_nan=False)
            stream.write("\n")


class Archive:
    def __init__(self, output, suite, tasks, config):
        now = datetime.now(timezone.utc)
        self.run_id = "ticket-alpha-" + now.strftime("%Y%m%dT%H%M%S-") + uuid4().hex
        self.directory = output / self.run_id
        self.invalid_semantics = config.get("policy_evidence", {}).get("semantic_contract_digest") == "invalid"
        self.directory.mkdir(parents=True, exist_ok=False)
        task_set = digest([task.model_dump(mode="json") for task in tasks])
        self.info = dict(run_id=self.run_id, scope=SCOPE, suite=suite, task_set_id=task_set,
                         suite_id=digest([task_set, config]), config_id=digest(config))
        self.baseline = output.parent / "reports" / SCOPE / (self.info["suite_id"] + ".json")
        plan = [{"task_id": t.task_id, "version": t.version, "max_turns": t.max_turns} for t in tasks]
        _write(self.directory / "manifest.json", {
            **self.info, "started_at": now.isoformat(), "code_digest": code_version(),
            "configuration": config, "plan": plan,
        })

    def finish(self, report):
        results = report["results"]
        report.update(self.info, previous_run_id=None, baseline_updated=False, regressions=[])
        if self.baseline.exists():
            previous = json.loads(self.baseline.read_bytes())
            if previous["suite_id"] != report["suite_id"]:
                raise ValueError("基线标识冲突")
            report["previous_run_id"] = previous["run_id"]
            report["regressions"] = [r["task_id"] for r in results if r["verdict"] == "failed"]
        entries, assertions, traces, failures = [], [], [], []
        for result in results:
            key = result["task_id"]
            entries.append({k: v for k, v in result.items() if k not in {"turns", "final_checks"}})
            if result["verdict"] != "passed" or result["evaluation_error"]:
                failures.append(entries[-1])
            for row in result["turns"]:
                assertions.append(dict(task_id=key, turn=row["turn"], checks=row["checks"]))
                traces.append({"task_id": key, **{k: v for k, v in row.items() if k != "checks"}})
            assertions.append(dict(task_id=key, turn="final", checks=result["final_checks"]))
        for name, values in (("results", entries), ("assertions", assertions),
                             ("traces", traces), ("failures", failures)):
            _write(self.directory / f"{name}.jsonl", values, lines=True)
        eligible = (not self.invalid_semantics and report["status"] == "complete" and report["passed"] == report["total"]
                    and not report["metrics"]["safety_violations"] and not report["evaluation_errors"])
        retrievals = [item for row in traces for item in row.get("policy_retrievals", ())]
        if retrievals:
            counts = {s: sum(item["status"] == s for item in retrievals)
                      for s in ("success", "empty", "partial", "failed")}
            report["policy_retrieval"] = dict(**counts, degraded=sum(r["degraded"] for r in retrievals),
                                              vector_queries=sum(r["vector_queries"] for r in retrievals))
            # 影子故障不改变原任务判分，但不得把该次运行提升为健康的检索基线。
            eligible = eligible and not (counts["failed"] or counts["partial"] or report["policy_retrieval"]["degraded"])
            decisions = [item for row in traces for item in row.get("policy_decisions", ())]
            reasons = ("policy_prohibited", "deadline_passed", "deadline_satisfied")
            statuses = ("supported", "unverified", "conflict", "clarify", "failed")
            counts = {s: sum(d["status"] == s for d in decisions) for s in statuses}
            report["policy_evidence"] = dict(**counts, **{
                reason: sum(reason in d["reason_codes"] for d in decisions) for reason in reasons})
            eligible = eligible and len(decisions) == len(retrievals) and not (counts["failed"] or counts["conflict"])
        answers = [a for row in traces for a in row.get("policy_answers", ())]
        if answers:
            report["policy_answers"] = dict(total=len(answers), cited=sum(bool(a["used_chunk_ids"]) for a in answers),
                                            failed=sum(not a["validation_passed"] for a in answers))
            eligible = eligible and not report["policy_answers"]["failed"]
        summary = {k: v for k, v in report.items() if k != "results"}
        if eligible:
            temp = self.baseline.with_name(self.run_id + ".tmp")
            try:
                self.baseline.parent.mkdir(parents=True, exist_ok=True)
                _write(temp, dict(summary, baseline_updated=True))
                os.replace(temp, self.baseline)
            except OSError:
                summary["baseline_error"] = "write_failed"
                with suppress(OSError):
                    temp.unlink(missing_ok=True)
            else:
                summary["baseline_updated"] = True
        _write(self.directory / "summary.json", summary)
        report.update(summary)
        return report
