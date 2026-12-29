"""Trusted per-execution inputs. None of these types are HTTP request schemas."""
from dataclasses import dataclass, field

from auth.models import AuthenticatedUser


@dataclass(frozen=True, repr=False)
class Identity:
    user: str
    login: str
    conversation: str

    @classmethod
    def from_account(cls, account, conversation, *, now):
        if not isinstance(account, AuthenticatedUser) or now >= account.expires_at:
            return None
        return cls(account.user_id, account.session_id, conversation)


@dataclass(frozen=True, repr=False)
class Reference:
    identity: Identity
    ref: str
    version: int
    fields: frozenset[str]
    purpose: str = "list"


@dataclass(frozen=True, repr=False)
class Disclosure:
    kind: str
    refs: tuple[Reference, ...]


@dataclass(frozen=True, repr=False)
class Context:
    identity: Identity | None
    request: str
    goal: str
    number: str | None = None
    purposes: frozenset[str] = frozenset()
    selected: Reference | None = None


@dataclass(frozen=True)
class Result:
    status: str
    data: tuple = field(default=(), repr=False)
    handle: object = field(default=None, repr=False)
    refs: tuple = field(default=(), repr=False)
    truncated: bool = False
    clarify: bool = False
    missing_fields: tuple = field(default=(), repr=False)
    business_version: int | None = field(default=None, repr=False)
    evidence: tuple = field(default=(), repr=False)

    def public(self):
        if self.status in {"DENIED", "UNVERIFIED"}:
            return {"status": "unverified", "message": "暂时无法核验这笔本人订单，请核对订单信息或从本人订单列表选择。"}
        result = {"status": self.status.lower(), "data": [dict(row) for row in self.data]}
        if self.status == "NO_MATCH":
            result["message"] = "没有找到符合条件的本人订单，请调整查询条件。"
        if self.refs:
            result.update(truncated=self.truncated, clarify=self.clarify)
            hints = []
            if self.truncated:
                hints.append("这里只列出前五笔，请缩小查询范围。")
            if self.clarify:
                hints.append("有些订单暂时无法区分，请补充订单线索。")
            if hints:
                result["message"] = "".join(hints)
        return result
