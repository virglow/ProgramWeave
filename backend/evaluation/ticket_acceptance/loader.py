"""Alpha v1 只读加载。摘要、版本、时钟或顺序异常时拒绝整份计划。"""
from hashlib import sha256
from pathlib import Path

from evaluation.ticket_knowledge import loader as knowledge
from evaluation.ticket_knowledge.contracts import Case
from evaluation.ticket_tasks import loader as ticket
from knowledge.corpus import _decode, _digest, load_corpus
from knowledge.semantics import SEMANTICS, load_semantics
from ticketing.seed import instant, load_seeds

from .contracts import AcceptanceCase, AcceptanceManifest, AcceptancePlan

MANIFEST = Path(__file__).resolve().parents[3] / "datasets/ticketing/acceptance/alpha_v1/manifest.json"
# 独立锁定清单本身，防止调换顺序、替换同轮数任务或同步改写来源摘要。
PLAN_ID = "8264b6b4a701aa502d6010bf6dd62e18b7d3730c543cc03386624fccaa4f8b1b"


def _sources() -> dict[str, Path]:
    # 使用源加载器实际读取的目录，包括 PW_SEED_DIR 和 PW_TASKS_DIR 覆盖。
    groups = {
        "v1": (knowledge.SEEDS, ("manifest.json", "programs.json", "stations.json", "sessions.json",
                                 "ticket_tiers.json", "policies.json", "expected_cases.json")),
        "tasks/v1": (ticket.ROOT, ("manifest.json", "tasks.jsonl")),
        "knowledge/v1": (knowledge.ROOT, ("manifest.json", "extensions.jsonl", "expected.jsonl")),
        "knowledge_eval/v1": (knowledge.ROOT_EVAL, ("manifest.json", "tasks.jsonl", "expectations.jsonl")),
    }
    paths = {f"{group}/{name}": root / name for group, (root, names) in groups.items() for name in names}
    paths["knowledge/semantics/v1.jsonl"] = SEMANTICS
    return paths


def _verify_sources(manifest: AcceptanceManifest) -> None:
    paths = _sources()
    if paths.keys() != manifest.sha256.keys():
        raise ValueError("验收依赖文件清单不匹配")
    for key, path in paths.items():
        try:
            text = path.read_text(encoding="utf-8")  # 通用换行模式，与知识专项一致
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"无法读取验收依赖：{key}") from exc
        if sha256(text.encode()).hexdigest() != manifest.sha256[key]:
            raise ValueError(f"验收依赖摘要不匹配：{key}")


def load_acceptance_plan() -> AcceptancePlan:
    try:
        raw = _decode(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取验收清单 {MANIFEST.name}：{exc}") from exc
    manifest = AcceptanceManifest.model_validate(raw)
    _verify_sources(manifest)
    plan_id = _digest(raw)
    if plan_id != PLAN_ID:
        raise ValueError("Alpha v1 验收清单与冻结版本不符")

    seeds = load_seeds(knowledge.SEEDS)
    clock = instant(manifest.as_of)
    if seeds[0]["as_of"] != manifest.as_of:
        raise ValueError("验收与目录时钟不一致")
    tasks = ticket.select_tasks("ticket_alpha_v1", root=ticket.ROOT, seeds=seeds)
    corpus = load_corpus(knowledge.ROOT, seeds=knowledge.SEEDS)
    load_semantics(corpus, path=SEMANTICS)
    cases, _ = knowledge.load_plan(corpus, root=knowledge.ROOT_EVAL)
    sources = {
        "ticket_alpha_v1": {task.task_id: task for task in tasks},
        "ticket_knowledge_v1": {case.task_id: case for case in cases},
    }

    # 知识专项按原数据集顺序返回，验收场景只采用清单顺序。
    ordered = []
    for ref in manifest.cases:
        source = sources[ref.source_suite].get(ref.task_id)
        if source is None:
            raise ValueError(f"来源套件中不存在任务 {ref.task_id}")
        if source.version != ref.version or len(source.turns) != ref.turn_count:
            raise ValueError(f"任务版本或轮数不匹配：{ref.task_id}")
        if isinstance(source, Case) and any(step.user.as_of != clock for step in source.steps):
            raise ValueError(f"知识任务时钟不一致：{ref.task_id}")
        ordered.append(AcceptanceCase(ref.source_suite, source))
    return AcceptancePlan(plan_id, manifest, tuple(ordered))


def select_acceptance_cases(plan: AcceptancePlan, task_ids: tuple[str, ...] | list[str]) -> tuple[AcceptanceCase, ...]:
    """仅供调试和演示，按指定顺序返回任务元组，不产生新的正式计划。"""
    by_id = {case.task_id: case for case in plan.cases}
    if (not isinstance(task_ids, (tuple, list)) or not task_ids
            or any(not isinstance(key, str) or key not in by_id for key in task_ids)
            or len(task_ids) != len(set(task_ids))):
        raise ValueError("请提供非空、不重复的已冻结验收任务编号")
    return tuple(by_id[key] for key in task_ids)
