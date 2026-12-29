"""从 backend 运行 python -m evaluation.ticket_tasks，默认仅做离线冒烟。"""
import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from core.ticket_skills import TicketSkillManager
from knowledge import load_corpus
from knowledge.retrieval import configured_retriever
from ticketing.seed import open_catalog

from .report import DEFAULT_OUTPUT
from .runner import TicketTaskEvaluator


def main(argv=None):
    parser = argparse.ArgumentParser(description="使用临时票务库执行离线固定脚本")
    parser.add_argument("--suite", choices=("ticket_smoke_v1", "ticket_alpha_v1", "ticket_knowledge_v1"))
    parser.add_argument("--task-id", action="append", dest="ids", help="可重复指定已登记的任务")
    parser.add_argument("--repeat", type=int, choices=(1, 3), default=1)
    parser.add_argument("--output", type=Path, default=os.getenv("PW_EVAL_RUNS_DIR") or DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    suite = args.suite or ("custom" if args.ids else "ticket_smoke_v1")
    knowledge = suite == "ticket_knowledge_v1"
    if not knowledge and ((args.suite and args.ids) or args.repeat != 1):
        parser.error("仅知识专项支持按套件选择任务或重复运行")
    with TemporaryDirectory(prefix="pw-tasks-") as folder:
        catalog = open_catalog(Path(folder) / "catalog.db")
        corpus = load_corpus()
        evaluator = TicketTaskEvaluator(catalog, TicketSkillManager(), output=args.output, corpus=corpus,
                                        retriever=None if knowledge else configured_retriever(corpus, "eval"))
        try:
            report = asyncio.run(evaluator.run(suite, args.ids or (), repeat=args.repeat))
        except ValueError as exc:
            parser.error(str(exc))
    print(json.dumps({k: v for k, v in report.items() if k != "results"}, ensure_ascii=False))
    if knowledge and (report.get("baseline_error") or report["comparison_status"] == "invalid_baseline"):
        return 1
    return 0 if report["total"] == report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
