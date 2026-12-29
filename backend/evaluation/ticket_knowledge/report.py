"""知识专项独立归档，不写入原固定任务报告。"""
import os
import platform
import subprocess
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from uuid import uuid4

from evaluation.ticket_tasks.report import BACKEND, _write, code_version, digest

from . import SUITE
from .comparison import can_promote, compare
from .metrics import aggregate


def _environment():
    packages = {}
    for package in ("chromadb", "onnxruntime", "pydantic"):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = None
    return dict(python=platform.python_version(), system=platform.system(), packages=packages)


def _revision():
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=BACKEND, timeout=3,
                                       stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _markdown(report, comparison, failures):
    m = report["metrics"]
    lines = ["# 票务知识链路开发集回归", "", f"运行编号 `{report['run_id']}`，每题执行 {report['repeat']} 次。",
             f"计划 {report['total']} 次，执行 {report['executed']} 次，有效 {report['valid_total']} 次，"
             f"通过 {report['passed']} 次，失败 {report['failed']} 次，无效 {report['invalid']} 次。",
             f"对照状态 `{comparison['status']}`，旧基线 `{comparison['previous_run_id'] or '无'}`。",
             f"未执行 {report['not_executed']} 次，运行状态 `{report['status']}`。",
             f"套件编号 `{report['suite_id']}`。复跑命令 `{report['replay']}`。",
             "本报告使用模拟政策及确定性离线识别，仅反映已见任务。空分母以 — 表示。", "",
             "## 指标", "", "| 指标 | 值 |", "| --- | --- |"]
    def render(prefix, values):
        for k, v in values.items():
            if isinstance(v, dict):
                render(prefix + k + ".", v)
            else:
                value = "—" if v is None else round(v, 5) if isinstance(v, float) else v
                lines.append(f"| {prefix}{k} | {value} |")
    render("", dict(success_rate=report["pass_rate"], **m))
    render("setup_ms.", report["setup_ms"])
    render("usage.", report["usage_by_role"])
    render("delta.", comparison.get("diagnostic_deltas", {}))
    render("paired.", comparison.get("paired", {}))
    if report["missing_attempts"]:
        lines.extend(["", "未执行的任务与次数", "", ", ".join(report["missing_attempts"])])
    lines.extend(["", "## 失败与无效记录", ""])
    for r in failures:
        lines.append(f"- {r['task_id']} 第 {r['attempt']} 次，{r['verdict']}，"
                     f"{r['primary_failure']}，{r['evaluation_error'] or ', '.join(c['rule'] for c in r['failures'])}")
    if not failures:
        lines.append("未发现失败或无效任务。")
    lines.extend(["", "配置与摘要见 manifest.json。耗时单位为毫秒，缓存按任务隔离。"
                  "召回排名取补齐和重排前的向量候选，完整召回按最终候选计算。"])
    return "\n".join(lines) + "\n"


class KnowledgeArchive:
    def __init__(self, output, plan, config):
        self.repeat = config["repeats"]
        self.tasks = len(plan)
        self.task_ids = [t.task_id for t in plan]
        self.replay = f"python -m evaluation.ticket_tasks --suite {SUITE} --repeat {self.repeat}"
        if self.tasks < 36:
            self.replay += "".join(f" --task-id {k}" for k in self.task_ids)
        self.turns = sum(len(t.steps) for t in plan)
        now = datetime.now(timezone.utc)
        run_id = "knowledge-" + now.strftime("%Y%m%dT%H%M%S-") + uuid4().hex
        self.directory = output / run_id
        self.directory.mkdir(parents=True)
        tasks = [dict(task_id=t.task_id, version=t.version, turns=len(t.steps)) for t in plan]
        suite_id = digest([tasks, config])
        self.baseline = output.parent / "reports" / SUITE / (suite_id + ".json")
        self.info = dict(run_id=run_id, scope=SUITE, suite=SUITE, suite_id=suite_id, repeat=self.repeat,
                         config_id=digest(config), task_set_id=digest([tasks, config["datasets"]]))
        _write(self.directory / "manifest.json", dict(self.info, plan=tasks, configuration=config,
                                                      git_revision=_revision(), code_digest=code_version(),
                                                      started_at=now.isoformat(), environment=_environment()))

    def finish(self, results, usage, setup, status=None):
        summary = aggregate(results, self.tasks, self.repeat, self.turns)
        executed = {(r["task_id"], r["attempt"]) for r in results}
        missing = [f"{key}#{i}" for i in range(1, self.repeat + 1) for key in self.task_ids
                   if (key, i) not in executed]
        usage_by_role = {name: dict(online_calls=0, tokens=0, cost_usd=0) for name in ("agent", "user", "judge")}
        usage_by_role["agent"]["simulated_calls"] = sum(v["calls"] for v in usage.values())
        summary.update(self.info, baseline_updated=False, llm_usage=usage, online_requests=0, setup_ms=setup,
                       usage_by_role=usage_by_role, not_executed=len(missing), missing_attempts=missing,
                       replay=self.replay)
        if status:
            summary["status"] = status
        comparison = compare(self.baseline, summary, results, self.task_ids)
        summary["comparison_status"] = comparison["status"]
        summary.update(previous_run_id=comparison["previous_run_id"], regressions=comparison["regressions"])
        entries, checks, traces = [], [], []
        for result in results:
            entries.append({k: v for k, v in result.items() if k != "turns"})
            for row in result["turns"]:
                key = dict(task_id=result["task_id"], attempt=result["attempt"], turn=row["turn"])
                traces.append(dict(key, **{k: v for k, v in row.items() if k not in {"turn", "checks"}}))
                checks.append(dict(key, checks=row["checks"]))
        failures = [r for r in entries if r["verdict"] != "passed"]
        for name, rows in (("results", entries), ("assertions", checks), ("traces", traces), ("failures", failures)):
            _write(self.directory / (name + ".jsonl"), rows, lines=True)
        _write(self.directory / "metrics.json", summary["metrics"])
        _write(self.directory / "comparison.json", comparison)
        (self.directory / "report.md").write_text(_markdown(summary, comparison, failures), encoding="utf8")
        if can_promote(summary) and not missing and comparison["status"] != "invalid_baseline":
            temp = self.baseline.with_name(summary["run_id"] + ".tmp")
            try:
                self.baseline.parent.mkdir(parents=True, exist_ok=True)
                _write(temp, dict(summary, baseline_updated=True))
                os.replace(temp, self.baseline)
                summary["baseline_updated"] = True
            except OSError:
                summary["baseline_error"] = "write_failed"
        _write(self.directory / "summary.json", summary)
        return dict(summary, results=entries)
