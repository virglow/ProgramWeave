import json
from dataclasses import dataclass
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.technical import SCENES, SYMPTOMS

_BASIC = {"describe_error", "check_network", "contact_official_support"}
# 配置只能在各自的授权范围内选择步骤。支付场景不能配置刷新、重新支付等动作。
_SCOPE = {
    "service_guide": ("service_guide", {"list_services", "explain_limits"}),
    "login_support": ("technical_login", _BASIC | {"check_login_status", "check_sms_delivery"}),
    "page_troubleshooting": ("technical_error", _BASIC | {"refresh_page"}),
    "payment_troubleshooting": ("technical_error", _BASIC | {"check_payment_record", "avoid_duplicate_payment"}),
}
ELIGIBLE_GOALS = frozenset(intent for intent, _ in _SCOPE.values())


def skill_scopes():
    """提供只读的角色目标与步骤范围，供声明式任务预检使用。"""
    return {name: (goal, frozenset(steps)) for name, (goal, steps) in _SCOPE.items()}


@dataclass(frozen=True)
class Advice:
    goal: str
    text: str


class Skill(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, str_strip_whitespace=True)

    skill_id: str
    name: str = Field(min_length=1, max_length=48)
    description: str = Field(min_length=1, max_length=200)
    version: str = Field(pattern=r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$")
    enabled: bool
    allowed_roles: tuple[str, ...]
    allowed_intents: tuple[str, ...]
    scenes: tuple[str, ...]
    symptoms: tuple[str, ...]
    priority: int = Field(ge=0, le=100)
    steps: tuple[str, ...] = Field(min_length=1)
    max_steps: int = Field(ge=1, le=5)

    @model_validator(mode="after")
    def validate_scope(self):
        if self.skill_id not in _SCOPE:
            raise ValueError("未知 Skill")
        intent, steps = _SCOPE[self.skill_id]
        if self.allowed_roles != ("general",) or self.allowed_intents != (intent,):
            raise ValueError("未授权的角色或目标")
        if self.skill_id == "payment_troubleshooting" and self.scenes != ("支付页面",):
            raise ValueError("支付指引必须限定在支付页面")
        for values, allowed in ((self.steps, steps), (self.scenes, SCENES), (self.symptoms, SYMPTOMS)):
            if len(set(values)) != len(values) or not set(values).issubset(allowed):
                raise ValueError("步骤或条件非法")
        return self


@dataclass(frozen=True)
class Snapshot:
    skills: tuple[Skill, ...]
    enabled: bool
    max_steps: int

    @property
    def digest(self):
        payload = {"enabled": self.enabled, "max_steps": self.max_steps,
                   "matching": "goal-scene-v1", "templates": "advice-v1",
                   "skills": [s.model_dump() for s in self.skills]}
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
