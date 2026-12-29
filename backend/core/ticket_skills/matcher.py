"""一次匹配只接收一个已分配目标及该目标的规范化线索。"""
from core.technical import TechnicalClue

from .contracts import Skill, Snapshot


def match(snapshot: Snapshot, role: str, clue: TechnicalClue) -> Skill | None:
    if not snapshot.enabled:
        return None
    candidates = (s for s in snapshot.skills if s.enabled and role in s.allowed_roles
                  and clue.goal in s.allowed_intents and (not s.scenes or clue.scene in s.scenes))
    return max(candidates, key=lambda s: (bool(s.scenes), s.priority), default=None)
