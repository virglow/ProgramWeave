"""工具名也是 ProgramService 方法名。只允许绑定下列签名，拒绝替换或扩权。"""
from dataclasses import replace
from math import isfinite

from core.intent_schema import TicketIntent as I
from tooling.ticket.contracts import (ProgramKey, ProgramRow, Resolve, Search, SessionKey,
                                      SessionRow, Sessions, StationRow, TicketToolSpec, TierRow)

SESSION_GOALS = frozenset({I.SESSION_QUERY, I.TICKET_PRICE, I.SALE_TIME, I.VENUE_INFO, I.PROGRAM_COMPARE})
PROGRAM_GOALS = SESSION_GOALS | {I.PROGRAM_SEARCH, I.STATION_QUERY}
# 新意图不能通过修改识别字典自行获取系统查询权限。
POLICY_GOALS = frozenset({I.PURCHASE_RULE, I.REAL_NAME_RULE, I.ATTENDEE_CHANGE, I.ENTRY_RULE,
                          I.TICKET_CREDENTIAL, I.REFUND_RULE, I.REFUND_FEE_RULE, I.RESCHEDULE_RULE, I.EVENT_CHANGE})
_VERIFY = {
    "program": {"search_programs", "get_program", "resolve_program_context"},
    "station": {"list_stations", "resolve_program_context"},
    "session": {"resolve_program_context", "list_sessions"},
    "tier": {"resolve_program_context", "list_sessions", "list_ticket_tiers"},
}


def _read_only(name, description, inputs, outputs, goals):
    return TicketToolSpec(name, description, inputs, outputs, goals, allowed_roles=frozenset({"program"}),
                          read_only=True, retry_safe=True)


_SPECS = (
    _read_only("search_programs", "按名称、艺人和类型查项目", Search, ProgramRow, frozenset({I.PROGRAM_SEARCH})),
    _read_only("get_program", "查询选定的项目", ProgramKey, ProgramRow, frozenset({I.PROGRAM_SEARCH})),
    _read_only("list_stations", "查询项目的城市站点", ProgramKey, StationRow, frozenset({I.STATION_QUERY})),
    _read_only("list_sessions", "查询站点场次", Sessions, SessionRow, SESSION_GOALS),
    _read_only("list_ticket_tiers", "查询公开票档", SessionKey, TierRow,
               frozenset({I.TICKET_PRICE, I.PROGRAM_COMPARE})),
    _read_only("resolve_program_context", "按组合条件定位场次", Resolve, SessionRow, PROGRAM_GOALS),
)


def catalog_specs(timeout_seconds=3.0):
    return tuple(replace(s, timeout_seconds=timeout_seconds) for s in _SPECS)


class TicketToolRegistry:
    def __init__(self, specs):
        self._specs = {}
        for spec in specs:
            if (spec.name in self._specs or replace(spec, timeout_seconds=3.0) not in _SPECS
                    or type(spec.timeout_seconds) not in (int, float)
                    or not isinstance(spec.allowed_goals, frozenset) or not isinstance(spec.allowed_roles, frozenset)
                    or not isfinite(spec.timeout_seconds) or spec.timeout_seconds <= 0
                    or spec.read_only is not True or spec.retry_safe is not True):
                raise ValueError("无效或重复的票务工具")
            self._specs[spec.name] = spec

    @property
    def names(self):
        return tuple(self._specs)

    def get(self, name):
        return self._specs.get(name)

    def allows(self, spec, role, goal, purpose, kind):
        if not spec or not spec.read_only:
            return False
        if purpose == "role":
            return role in spec.allowed_roles and goal in spec.allowed_goals
        if role != "system":
            return False
        if purpose == "policy_scope":
            return goal in POLICY_GOALS and spec.name in {"search_programs", "get_program", "list_stations", "list_sessions"}
        return (purpose in {"selection", "presentation"} and goal in PROGRAM_GOALS | POLICY_GOALS
                and spec.name in _VERIFY.get(kind, ()))
