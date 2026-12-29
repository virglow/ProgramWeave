"""Opt-in ticket role planning. The router owns no data access or chat state."""


import asyncio
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

from core.private_context import BILLING_PURPOSES, PURPOSES_BY_GOAL, read_purpose, view_for
from core.intent_schema import TicketIntent as I, load_dictionary


@dataclass(frozen=True)
class Assignment:
    goal: I
    role: str | None
    purposes: tuple[str, ...]
    status: Literal["ready", "restricted", "failed", "clarify"]
    # A fresh plan carries one issuer token. Replacing a field constructs an
    # unissued assignment. The router never retains assignments or views.
    _permit: set[object] = field(default_factory=set, init=False, repr=False, compare=False)


class PrivateRouter:
    def __init__(self, *agents, timeout=15):
        self._groups = {goal: item.group for goal, item in load_dictionary().items()}
        self._issuer = object()
        self._agents = {}
        self.timeout = timeout
        for agent in agents:
            role = getattr(agent, "role", None)
            if (type(role) is not str or role not in {"program", "policy", "general", "billing", "escalation"}
                    or role in self._agents or not callable(getattr(agent, "receive", None))):
                raise ValueError("Unknown, duplicate or unavailable ticket role")
            self._agents[role] = agent

    @property
    def billing_enabled(self):
        from agents.ticket.billing import Billing
        return isinstance(self._agents.get("billing"), Billing)

    @property
    def escalation_enabled(self):
        from agents.ticket.escalation import Escalation
        return isinstance(self._agents.get("escalation"), Escalation)

    def plan(self, goals, purposes=(), restrictions=()):
        # Clarify conflicting objects before calling this single-object plan.
        ordered = dict.fromkeys(goal if type(goal) is I else I.OTHER for goal in goals)
        plan = tuple(self._assign(goal, purposes, restrictions) for goal in ordered)
        for item in plan:
            if item.status == "ready":
                item._permit.add(self._issuer)
        return plan

    def _assign(self, goal, purposes, restrictions=()):
        if type(goal) is not I or goal is I.OTHER:
            return Assignment(I.OTHER, None, (), "clarify")
        if goal == I.ORDER_CANCEL or goal == I.SERVICE_GUIDE and restrictions:
            return Assignment(goal, None, (), "restricted")
        role = self._groups[goal]
        mapping = BILLING_PURPOSES if self.billing_enabled else PURPOSES_BY_GOAL
        allowed = mapping.get(goal, ())
        selected = tuple(dict.fromkeys(p for p in purposes if p in allowed)) or allowed[:1]
        return Assignment(goal, role, selected, "ready" if role in self._agents else "failed")

    @staticmethod
    def _checked_views(assignment, views, *, multiple_refunds=()):
        # The caller proves the source. Reject surplus fields, rather than
        # silently dropping them, and pass detached scalar projections.
        role, goal = assignment.role, assignment.goal
        checked, seen = [], set()
        if role == "billing" and not views:
            return None
        for row in views:
            if type(row) is not dict:
                return None
            purpose = row.get("purpose")
            if role == "billing":
                if purpose not in assignment.purposes or purpose in seen:
                    return None
                # A verified, factless sibling still counts towards ambiguity.
                # Keep the exact projection check below, including goal and purpose.
                if len(row) <= 2 and purpose not in multiple_refunds:
                    return None
                seen.add(purpose)
            allowed = view_for(role, facts=row, goal=goal.value, purpose=purpose)
            if allowed != row:
                return None
            checked.append(allowed)
        return tuple(checked)

    async def dispatch(self, assignment, views, *, remaining=15):
        """An acknowledgement is only a delivery receipt, never a transaction result."""
        budget = min(self.timeout, remaining, 15)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        if budget <= 0 or assignment.status != "ready":
            return False
        if type(assignment.goal) is not I or assignment != self._assign(assignment.goal, assignment.purposes):
            return False
        try:
            agent = self._agents[assignment.role]
            checked = self._checked_views(assignment, views)
            if assignment.role == "escalation" and self.escalation_enabled:
                from agents.ticket.escalation import summarize, valid
                if not valid(checked):
                    return False
                expected = summarize(checked)
            else:
                expected = None
            if checked is None or agent.role != assignment.role:
                return False
            if self._issuer not in assignment._permit or loop.time() >= deadline:
                return False
            assignment._permit.remove(self._issuer)
            async with asyncio.timeout_at(deadline) as limit:
                receipt = await agent.receive(assignment.goal, checked)
            if limit.expired() or loop.time() >= deadline:
                return False
            if expected is not None:
                return type(receipt) is tuple and receipt == expected
            return receipt is assignment.goal
        except Exception:
            return False

    def read_purposes(self, item):
        uses = tuple(map(read_purpose, item.purposes))
        if self.billing_enabled and item.goal == I.REFUND_CHECK:
            if "tickets" in item.purposes:
                return ("scope", "tickets", "payment", "issuance")
            if "remaining" in item.purposes:
                return ("tickets",)
        if self.billing_enabled and "refund" in uses and "settlement" not in uses:
            return (*uses, "settlement")
        return uses

    async def answer(self, item, views, *, remaining):
        """Consume one permit for one goal, including every row of each purpose."""
        from agents.ticket.billing import decide
        if (not self.billing_enabled or item.role != "billing" or item.status != "ready"
                or item != self._assign(item.goal, item.purposes) or self._issuer not in item._permit):
            return None
        item._permit.remove(self._issuer)
        deadline = asyncio.get_running_loop().time() + min(self.timeout, remaining, 15)
        try:
            scope = Assignment(item.goal, "billing", self.read_purposes(item), "ready")
            multiple = set()
            if item.goal == I.REFUND_STATUS:
                counts = Counter(row["purpose"] for row in views)
                multiple = {p for p in ("refund", "application", "settlement") if counts[p] > 1}
            checked = tuple(self._checked_views(scope, (row,), multiple_refunds=multiple)[0] for row in views)
            expected = decide(item.goal, item.purposes, checked)
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline) as timer:
                result = await self._agents["billing"].answer(item.goal, item.purposes, checked)
            if timer.expired() or asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            if expected == result:
                return expected
        except TimeoutError:
            raise
        except Exception:
            return None
        return None

    async def safe_fallback(self, code, *, remaining):
        from agents.ticket.escalation import REASONS, SafeGeneral
        if remaining <= 0 or self.timeout <= 0 or type(code) is not str or code not in REASONS:
            return None
        agent = self._agents.get("general")
        if not isinstance(agent, SafeGeneral):
            agent = SafeGeneral()
        deadline = asyncio.get_running_loop().time() + min(remaining, self.timeout, 15)
        try:
            async with asyncio.timeout_at(deadline) as timer:
                message = await agent.guide({"reason_code": code})
            if (not timer.expired() and asyncio.get_running_loop().time() < deadline
                    and type(message) is str and message == REASONS[code]):
                return message
        except Exception:
            pass
        return None
