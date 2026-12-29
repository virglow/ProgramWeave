"""3.1 模块回归。命令行固定模拟 LLM 超时，不调用在线服务。"""
import argparse
import asyncio
import hashlib
import json
import math
import os
from collections import Counter
from pathlib import Path

from core.intent_schema import IntentContext
from core.offline_client import offline_client
from core.ticket_intent_recognizer import TicketIntentRecognizer

CASES = Path(os.getenv("PW_INTENT_CASES") or Path(__file__).resolve().parents[2] / "datasets/ticketing/intents/v1.jsonl")


def _f1(expected, predicted):
    size = len(expected) + len(predicted)
    return 2 * len(expected & predicted) / size if size else None


async def evaluate(recognizer, cases):
    """每题只传入问题和上下文。按题号比对标签，仅在已标注字段上统计实体。"""
    n = len(cases)
    if not n or len({c["id"] for c in cases}) != n:
        raise ValueError("识别集不能为空，且需要唯一的样本 ID")
    gold, predicted = set(), set()
    gold_secondary, secondary = set(), set()
    gold_entities, entities = set(), set()
    gold_limits, limits = set(), set()
    groups_correct = 0
    mismatches, rows = [], []
    for c in cases:
        key = c["id"]
        state = IntentContext(**c.get("context", {}))
        result = await recognizer.recognize(c["message"], c.get("history"), context=state)
        gold.add((key, c["intent"]))
        predicted.add((key, result.intent))
        groups_correct += recognizer.group(c["intent"]) == result.intent_group
        gold_secondary.update((key, i) for i in c.get("secondary", []))
        secondary.update((key, i) for i in result.secondary_intents)
        gold_limits.update((key, i) for i in c.get("restrictions", []))
        limits.update((key, i) for i in result.restrictions)
        marked = {**c.get("entities", {}), **dict.fromkeys(c.get("absent", []), [])}
        for field, values in marked.items():
            gold_entities.update((key, field, v) for v in values)
            entities.update((key, field, v) for v in result.entities.get(field, []))
        if not (
            result.intent == c["intent"]
            and result.secondary_intents == c.get("secondary", [])
            and result.restrictions == c.get("restrictions", [])
            and all(result.entities.get(k, []) == v for k, v in marked.items())
            and result.needs_clarification == c.get("clarify", False)
            and set(c.get("acts", [])) <= set(result.dialogue_acts)
            and ("urgency" not in c or result.urgency.name == c["urgency"])
        ):
            mismatches.append(key)
        rows.append({
            "id": key, "expected": c["intent"], "intent": result.intent, "secondary": result.secondary_intents,
            "restrictions": result.restrictions, "acts": result.dialogue_acts, "clarify": result.needs_clarification,
            "predictions": result.source_predictions, "scores": result.source_scores, "corrections": result.corrections,
            "source": result.embedding_source, "degraded": result.degraded, "cached": result.cache_hit,
            "elapsed_ms": result.latency_ms,
        })

    labels = sorted({label for _, label in gold | predicted})
    per_class = {label: _f1({k for k, i in gold if i == label}, {k for k, i in predicted if i == label})
                 for label in labels}
    cached = sum(row["cached"] for row in rows)
    return {
        "total": n, "accuracy": len(gold & predicted) / n, "group_accuracy": groups_correct / n,
        "macro_f1": sum(per_class.values()) / len(per_class), "per_class_f1": per_class,
        "secondary_micro_f1": _f1(gold_secondary, secondary),
        "marked_entity_micro_f1": _f1(gold_entities, entities),
        "restriction_recall": len(gold_limits & limits) / len(gold_limits) if gold_limits else None,
        "clarification_rate": sum(row["clarify"] for row in rows) / n,
        "fallback_rate": sum(row["degraded"] for row in rows) / n,
        "p95_ms": sorted(row["elapsed_ms"] for row in rows)[math.ceil(n * .95) - 1],
        "embedding_sources": dict(Counter(row["source"] for row in rows)),
        "llm_attempts": n - cached, "cache_hits": cached,
        "mismatches": mismatches, "rows": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="新建逐题报告，保留已有文件")
    args = parser.parse_args()
    os.environ["INTENT_EMBEDDING_PROVIDER"] = "local"
    os.environ["INTENT_EMBEDDING_ENABLED"] = "true"
    client = offline_client()
    recognizer = TicketIntentRecognizer(client=client, model="offline")
    raw = CASES.read_bytes()
    report = asyncio.run(evaluate(recognizer, [json.loads(row) for row in raw.splitlines()]))
    report.update(mode="simulated_timeout_local_ngram", online_requests=0,
                  dataset_sha256=hashlib.sha256(raw).hexdigest(), dictionary_version=recognizer.dictionary_version)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
    print(json.dumps({k: v for k, v in report.items() if k not in {"rows", "per_class_f1"}}, indent=2))
    return int(bool(report["mismatches"]))


if __name__ == "__main__":
    raise SystemExit(main())
