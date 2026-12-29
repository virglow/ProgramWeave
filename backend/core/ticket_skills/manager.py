import os
from pathlib import Path
from threading import Lock

from .contracts import Snapshot
from .executor import SkillTurn
from .loader import DEFAULT_DIR, load


class SkillSession:
    """独立统计一个执行环境。评测用例只共享同一批次的不可变配置。"""

    def __init__(self, snapshot: Snapshot):
        self._snapshot = snapshot
        self._errors = []
        self._failures = 0
        self._lock = Lock()
        self._eligible = self._matched = self._success = 0
        self._elapsed = 0.0

    def record(self, events):
        for event in events:
            self._eligible += 1
            self._matched += bool(event["skill_id"])
            self._success += event["status"] == "success"
            self._elapsed += event["latency_ms"]

    def snapshot(self):
        return self._snapshot

    def start(self, request_id):
        return SkillTurn(self.snapshot(), request_id)

    def summary(self):
        with self._lock:
            current = self.snapshot()
            return {"enabled": current.enabled, "digest": current.digest,
                    "eligible_goals": self._eligible, "matched": self._matched, "successful": self._success,
                    "match_rate": self._matched / self._eligible if self._eligible else 0,
                    "success_rate": self._success / self._matched if self._matched else 0,
                    "fallback_rate": 1 - self._success / self._eligible if self._eligible else 0,
                    "avg_ms": self._elapsed / self._eligible if self._eligible else 0,
                    "load_failures": self._failures, "errors": list(self._errors),
                    "skills": [{"skill_id": s.skill_id, "version": s.version, "enabled": s.enabled}
                               for s in current.skills]}


class TicketSkillManager(SkillSession):
    """初次加载隔离坏文件。重载以整批为单位，读取者只持有不可变快照。"""

    def __init__(self, directory=None):
        self._directory = Path(directory or os.getenv("PW_SKILLS_DIR") or DEFAULT_DIR)
        self._max_bytes = int(os.getenv("PW_SKILL_MAX_FILE_BYTES", "32768"))
        limit = int(os.getenv("PW_SKILL_MAX_STEPS", "5"))
        if not 1 <= limit <= 5 or not 1 <= self._max_bytes <= 1048576:
            raise ValueError("Skill 步数或文件大小上限无效")
        enabled = os.getenv("PW_SKILLS_ENABLED", "true").strip().lower() in {"1", "true"}
        skills, errors = load(self._directory, self._max_bytes) if enabled else ((), [])
        super().__init__(Snapshot(skills, enabled, limit))
        self._errors = errors
        self._failures = len(errors)

    def reload(self):
        with self._lock:
            old = self._snapshot
            if not old.enabled:
                return False
            skills, self._errors = load(self._directory, self._max_bytes)
            if not self._errors and {s.skill_id for s in old.skills} - {s.skill_id for s in skills}:
                self._errors.append("missing_skill")
            self._failures += len(self._errors)
            if self._errors:
                return False
            self._snapshot = Snapshot(skills, True, old.max_steps)
            return True
