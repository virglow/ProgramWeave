"""仅读取目录内的普通 JSON 文件。错误只返回固定分类。"""
import json
from collections import Counter
from itertools import combinations
from pathlib import Path

from .contracts import Skill

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "ticket_skills"


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复键")
    return result


def _conflict(a, b):
    return (a.enabled and b.enabled and a.priority == b.priority
            and a.allowed_intents == b.allowed_intents
            and ((not a.scenes and not b.scenes) or bool(set(a.scenes).intersection(b.scenes))))


def load(directory: Path, max_bytes: int):
    try:
        root = directory.resolve(strict=True)
        paths = sorted(file for file in root.iterdir() if file.suffix.lower() == ".json")
    except (OSError, RuntimeError):
        return (), ["missing_directory"]
    if not paths:
        return (), ["empty_directory"]
    skills, errors = [], []
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file() or path.resolve(strict=True).parent != root:
                errors.append("unsafe_path")
                continue
            with path.open("rb") as source:
                raw = source.read(max_bytes + 1)
            if len(raw) > max_bytes:
                errors.append("file_too_large")
                continue
            # JSON 默认允许同名键，配置中的重复声明必须拒绝。
            json.loads(raw, object_pairs_hook=_unique)
            skills.append(Skill.model_validate_json(raw))
        except (ValueError, OSError, RuntimeError):
            errors.append("invalid_file")

    counts = Counter(s.skill_id for s in skills)
    rejected = {key for key, count in counts.items() if count > 1}
    if rejected:
        errors.append("duplicate_id")
    for a, b in combinations((s for s in skills if counts[s.skill_id] == 1), 2):
        if _conflict(a, b):
            errors.append("ambiguous_match")
            rejected.update((a.skill_id, b.skill_id))
    valid = (s for s in skills if s.skill_id not in rejected)
    return tuple(sorted(valid, key=lambda s: s.skill_id)), errors
