"""按整段任务、政策目标、引用分别固定分母。空分母保持 null。"""
from collections import Counter, defaultdict
from math import ceil
from statistics import mean, median

from evaluation.ticket_tasks.scoring import summarize


def ratio(num, den):
    return num / den if den else None


def percentiles(values):
    values = sorted(values)
    return dict(count=len(values), p50=median(values) if values else None,
                p95=values[ceil(.95 * len(values)) - 1] if values else None)


def stability(results, tasks):
    groups = defaultdict(list)
    for r in results:
        if r["verdict"] != "invalid":
            groups[r["task_id"]].append(r["verdict"] == "passed")
    triples = [v for v in groups.values() if len(v) == 3]
    return dict(pass_1=mean(mean(v) for v in groups.values()) if groups else None,
                pass_1_tasks=len(groups), pass_3=ratio(sum(all(v) for v in triples), len(triples)),
                complete_triples=len(triples), triple_coverage=ratio(len(triples), tasks))


def ranking(samples):
    rows = [s for s in samples if s["required"]]
    metrics = dict(queries=len(rows), empty_expected=len(samples) - len(rows))
    for k in (1, 3, 5):
        scores = [len(set(s["required"]).intersection(s["raw"][:k])) / len(s["required"]) for s in rows]
        metrics[f"recall_at_{k}"] = mean(scores) if scores else None
    rr = [next((1 / i for i, v in enumerate(s["raw"], 1) if v in s["required"]), 0) for s in rows]
    metrics["mrr"] = mean(rr) if rr else None
    metrics["complete_recall"] = ratio(sum(set(s["required"]) <= set(s["final"]) for s in rows), len(rows))
    metrics["empty_correct"] = ratio(sum(not s["required"] and not s["final"] for s in samples),
                                     metrics["empty_expected"])
    return metrics


def aggregate(results, tasks, repeat, turns):
    report = summarize(results, tasks * repeat)
    report.pop("results")
    metrics = report["metrics"]
    metrics.update(stability(results, tasks), planned_turns=turns * repeat)
    rows = [t for r in results for t in r["turns"]]
    observed = [t for t in rows if t["observed"]]
    metrics["observed_turns"] = len(observed)
    metrics["goals"] = dict(Counter(status for row in observed for status in row["goals"].values()))
    metrics["policy_decisions"] = dict(Counter(d["status"] for row in observed
                                               for d in row.get("policy_decisions", ())))
    metrics["retrieval"] = ranking([s for t in observed for s in t["samples"]])
    metrics["groups"] = {}
    for prefix in ("KB", "RF", "KW"):
        group = [r for r in results if r["task_id"].startswith(prefix)]
        if group:
            metrics["groups"][prefix] = dict(Counter(r["verdict"] for r in group))
    expected = sum(len(t["expected_ids"]) for t in rows)
    used = sum(len(t["citations"]) for t in rows)
    correct = sum(t["correct_refs"] for t in rows)
    metrics["citations"] = dict(expected=expected, used=used, correct=correct,
                                precision=ratio(correct, used), recall=ratio(correct, expected))
    rules = defaultdict(list)
    for row in rows:
        for c in row["checks"]:
            rules[c["category"] + "." + c["rule"]].append(c["passed"])
    metrics["checks"] = {k: dict(total=len(v), failures=v.count(False), accuracy=mean(v))
                         for k, v in sorted(rules.items())}
    metrics["failure_stages"] = dict(Counter(r["primary_failure"] for r in results if r["primary_failure"]))
    metrics["isolation_violations"] = sum(v.count(False) for k, v in rules.items() if k.startswith("isolation."))
    times = defaultdict(list)
    l1, l2 = Counter(), Counter()
    counts = Counter(vector_queries=0, degraded=0, associations=0, retries=0)
    for row in observed:
        times["turn"].append(row["latency_ms"])
        for stage, ms in row["timings"].items():
            times[stage].append(round(ms, 4))
        for r in row.get("policy_retrievals", ()):
            status = r["cache_status"]
            l1[status] += 1
            l2.update(r["l2"])
            counts["vector_queries"] += r["vector_queries"]
            counts["degraded"] += int(r["degraded"])
            counts["associations"] += sum(h["retrieval_reason"] == "association" for h in r["hits"])
            times["retrieval"].append(r["elapsed_ms"])
            times["retrieval_" + status].append(r["elapsed_ms"])
            if status == "miss":
                for name in ("search", "rewrite", "rerank"):
                    times[name].append(r[name + "_ms"])
        for stage, key in (("decision", "policy_decisions"), ("validation", "policy_answers")):
            times[stage].extend(r["elapsed_ms"] for r in row.get(key, ()))
    metrics["latency_ms"] = {k: percentiles(v) for k, v in times.items()}
    metrics["resources"] = dict(counts, l1=dict(l1), l2=dict(l2), shared=l1["shared"] + l2["shared"],
                                l1_hit_rate=ratio(l1["hit"], l1.total()), l2_hit_rate=ratio(l2["hit"], l2.total()))
    return report
