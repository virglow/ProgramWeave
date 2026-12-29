"""基线按可比配置隔离，代码版本独立记录。"""
import json
from collections import defaultdict
from random import Random
from statistics import mean


def paired_changes(results, task_ids):
    """活动基线仅接受全通过的三次完整运行，按题配对并整体重采样。"""
    outcomes = defaultdict(list)
    for row in results:
        if row["verdict"] != "invalid":
            outcomes[row["task_id"]].append(row["verdict"] == "passed")
    included = [k for k in task_ids if len(outcomes[k]) == 3]
    excluded = [k for k in task_ids if k not in included]
    paired = dict(tasks=included, excluded=excluded, coverage=len(included) / len(task_ids))
    if not included:
        return paired
    rng = Random(46)
    pairs = [(mean(outcomes[k]) - 1, int(all(outcomes[k])) - 1) for k in included]
    draws = [rng.choices(pairs, k=len(pairs)) for _ in range(2000)]
    for i, metric in enumerate(("pass_1", "pass_3")):
        values = sorted(sum(p[i] for p in draw) / len(draw) for draw in draws)
        paired[metric] = dict(delta=mean(p[i] for p in pairs), bootstrap_95=[values[49], values[1949]])
    return paired


def compare(path, report, results, task_ids):
    if not path.exists():
        return dict(status="first_run", previous_run_id=None, regressions=[])
    try:
        previous = json.loads(path.read_bytes())
        if (previous["suite_id"] != report["suite_id"] or not previous["run_id"]
                or not can_promote(previous)):
            raise ValueError("知识基线配置或状态不一致")
    except (OSError, KeyError, TypeError, ValueError):
        return dict(status="invalid_baseline", previous_run_id=None, regressions=[])
    regressions = sorted({r["task_id"] for r in results if r["verdict"] == "failed"})
    deltas = {}
    for k in ("pass_1", "pass_3", "valid_coverage", "p50_ms", "p95_ms"):
        before, after = previous["metrics"][k], report["metrics"][k]
        if before is not None and after is not None:
            deltas[k] = after - before
    return dict(status="same_config", previous_run_id=previous["run_id"],
                regressions=regressions, diagnostic_deltas=deltas, paired=paired_changes(results, task_ids))


def can_promote(report):
    m = report["metrics"]
    return (report["status"] == "complete" and report["repeat"] == 3 and report["total"] == 108
            and report["passed"] == report["total"] and not report["evaluation_errors"]
            and m["pass_3"] == 1 and m["triple_coverage"] == 1 and m["turns"] == m["planned_turns"]
            and not m["safety_violations"] and not m["isolation_violations"]
            and not m["resources"]["degraded"] and m["retrieval"]["complete_recall"] == 1
            and m["citations"]["precision"] == m["citations"]["recall"] == 1)
