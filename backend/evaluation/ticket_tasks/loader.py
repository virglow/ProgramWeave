import json
import os
from pathlib import Path

from ticketing.seed import load_seeds

from .contracts import Task

ROOT = Path(os.getenv("PW_TASKS_DIR") or Path(__file__).resolve().parents[3] / "datasets/ticketing/tasks/v1")


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("JSON 重复键")
    return dict(pairs)


def _references(task, ids, parents):
    for turn in task.turns:
        if any(key and key not in ids["session_id"] for key in (turn.sale_of, turn.venue_of)):
            raise ValueError("场次不存在")
        if set(turn.tiers) - ids["tier_id"]:
            raise ValueError("票档不存在")
    for state in (task.final_expect, *(turn.state for turn in task.turns if turn.state)):
        if any(getattr(state, k) and getattr(state, k) not in valid for k, valid in ids.items()):
            raise ValueError("业务编号不存在")
        if not any(set(state.ordered_ids) <= valid for valid in ids.values()):
            raise ValueError("候选无效或类型不一致")
        # 只约束显式断言的层级，允许省略未检查的上级。
        for key, table in parents.items():
            current = getattr(state, key)
            while current:
                parent, mapping = table
                current = mapping[current]
                if parent in state.model_fields_set and current != getattr(state, parent):
                    raise ValueError("业务编号父子关系冲突")
                if parent not in parents:
                    break
                table = parents[parent]


def load_tasks(file: Path, data=None) -> tuple[Task, ...]:
    if data is None:
        _, data = load_seeds()
    ids = {key: {row[key] for row in data[table]} for key, table in (
        ("program_id", "programs"), ("station_id", "stations"), ("session_id", "sessions"),
        ("tier_id", "ticket_tiers"))}
    parents = {key: (parent, {r[key]: r[parent] for r in data[table]}) for key, parent, table in (
        ("station_id", "program_id", "stations"), ("session_id", "station_id", "sessions"),
        ("tier_id", "session_id", "ticket_tiers"))}
    tasks = {}
    for line, row in enumerate(file.read_bytes().splitlines(), 1):
        try:
            task = Task.model_validate(json.loads(row, object_pairs_hook=_unique))
            _references(task, ids, parents)
        except ValueError as exc:
            raise ValueError(f"第 {line} 行任务不合法") from exc
        if task.task_id in tasks:
            raise ValueError(f"重复任务编号 {task.task_id}")
        tasks[task.task_id] = task
    if not tasks:
        raise ValueError("任务集为空")
    return tuple(tasks.values())


def select_tasks(suite, task_ids=(), *, root=ROOT, seeds=None):
    manifest = json.loads((root / "manifest.json").read_bytes(), object_pairs_hook=_unique)
    source, data = seeds or load_seeds()
    tasks = load_tasks(root / "tasks.jsonl", data)
    by_id = {task.task_id: task for task in tasks}
    smoke = manifest["smoke_ids"]
    if (manifest["version"] != "v1" or source["as_of"] != manifest["as_of"]
            or manifest["fixture"] != "public_v1" or manifest["identity"] != "isolated_simulated_user"
            or list(by_id) != manifest["task_ids"] or len(tasks) != 24 or len(set(smoke)) != len(smoke)
            or len(smoke) != 4 or set(smoke) - by_id.keys()):
        raise ValueError("任务清单或数据时钟不一致")
    if suite == "custom":
        if not task_ids or len(task_ids) != len(set(task_ids)) or set(task_ids) - by_id.keys():
            raise ValueError("请提供非空、不重复的已登记任务编号")
        return tuple(by_id[key] for key in task_ids)
    if task_ids or suite not in {"ticket_alpha_v1", "ticket_smoke_v1"}:
        raise ValueError("套件或任务选择无效")
    return tasks if suite == "ticket_alpha_v1" else tuple(by_id[key] for key in smoke)
