"""政策版本、目录归属和例外关系。有效期统一采用左闭右开。"""
from collections import defaultdict
from itertools import combinations

from .contracts import POLICY_TYPES, PolicyChunk


def _check_versions(versions):
    first = versions[0]
    for previous, current in zip(versions, versions[1:]):
        if (current.program_id, current.station_id, current.policy_type) != (
                first.program_id, first.station_id, first.policy_type):
            raise ValueError(f"{first.rule_id} 版本间项目、站点或政策类型改变")
        if current.version <= previous.version or current.effective_from < previous.effective_to:
            raise ValueError(f"{first.rule_id} 版本重复、倒序或时间重叠")


def _check_override(child, parents):
    if not parents:
        raise ValueError(f"{child.chunk_id} 被覆盖规则不存在")
    parent = parents[0]
    # 仅允许严格向上引用，因而不可能形成环。
    broader = (parent.scope_level == "platform" and child.scope_level != "platform") or (
        parent.scope_level == "program" and child.scope_level == "station"
        and parent.program_id == child.program_id)
    if not broader or parent.policy_type != child.policy_type:
        raise ValueError(f"{child.chunk_id} 必须覆盖同类型的上层通用规则")
    # 多个相邻的上层版本可以共同支撑一个例外，不能留下空档。
    covered = child.effective_from
    for version in parents:
        if version.effective_from <= covered < version.effective_to:
            covered = version.effective_to
        if covered >= child.effective_to:
            return
    raise ValueError(f"{child.chunk_id} 例外超出上层规则有效期")


def _potential_conflict(a, b):
    if a.policy_type != b.policy_type or max(a.effective_from, b.effective_from) >= min(
            a.effective_to, b.effective_to):
        return False
    if a.program_id and b.program_id and a.program_id != b.program_id:
        return False
    if a.station_id and b.station_id and a.station_id != b.station_id:
        return False
    if a.applicable_session_ids and b.applicable_session_ids and set(a.applicable_session_ids).isdisjoint(
            b.applicable_session_ids):
        return False
    return (a.rule_id != b.overrides_rule_id and b.rule_id != a.overrides_rule_id
            and a.content != b.content)


def validate_corpus(chunks: tuple[PolicyChunk, ...], catalog):
    by_rule = defaultdict(list)
    seen = set()
    for item in chunks:
        if item.chunk_id in seen:
            raise ValueError(f"重复片段 {item.chunk_id}")
        seen.add(item.chunk_id)
        if item.program_id and item.program_id not in catalog["programs"]:
            raise ValueError(f"{item.chunk_id} 项目不存在")
        if item.station_id and catalog["stations"].get(item.station_id, {}).get("program_id") != item.program_id:
            raise ValueError(f"{item.chunk_id} 站点与项目不符")
        for sid in item.applicable_session_ids:
            if catalog["sessions"].get(sid, {}).get("station_id") != item.station_id:
                raise ValueError(f"{item.chunk_id} 场次与站点不符")
        by_rule[item.rule_id].append(item)

    for versions in by_rule.values():
        versions.sort(key=lambda v: v.effective_from)
        _check_versions(versions)
    for item in chunks:
        if item.overrides_rule_id:
            _check_override(item, by_rule.get(item.overrides_rule_id))
    types = {c.policy_type for c in chunks}
    for goal, allowed in POLICY_TYPES.items():
        if types.isdisjoint(allowed):
            raise ValueError(f"缺少 {goal} 对应语料")
    conflicts = tuple((a.chunk_id, b.chunk_id) for a, b in combinations(chunks, 2)
                      if _potential_conflict(a, b))
    return {key: tuple(values) for key, values in by_rule.items()}, conflicts
