"""Only finite vocabulary and anonymous per-execution identifiers enter the ledger."""
from dataclasses import dataclass
from uuid import uuid4

from ticketing.private.models import PARTS
from .policy import FIELDS, GOALS

TERMINALS = frozenset({"OK", "PARTIAL", "DENIED", "UNVERIFIED", "INVALID", "CONFLICT",
                       "NO_MATCH", "MISSING", "TIMEOUT", "CANCELLED", "UNAVAILABLE", "ALLOWED"})
_AUDIT_GOALS = frozenset(GOALS) | {"target"}


def known(value, allowed):
    return value if type(value) is str and value in allowed else "unknown"


@dataclass(frozen=True)
class Event:
    call_id: str
    turn_id: str
    role: str
    goal: str
    purpose: str
    capability: str
    source: str
    status: str
    authorized: bool
    executed: bool
    reused: bool
    identity_checks: int
    reads: tuple
    elapsed_ms: int


def terminal(call, turn_id, capability, role, goal, purpose, status):
    reads = tuple(call.reads)
    facts = [op for op in reads if op != "permission"]
    source = "permission" if reads else "none"
    if facts:
        op = facts[-1]
        source = PARTS[op].source if op in PARTS else {"locate": "locator", "list": "catalog"}[op]
    reused = call.reused and status == "OK"
    return Event(uuid4().hex, turn_id, known(role, ("system", "billing", "general", "program",
                                                    "policy", "escalation", "skill", "model", "mcp")),
                 known(goal, _AUDIT_GOALS), known(purpose, FIELDS) if capability == "read_owned" else capability,
                 capability, "reuse" if reused else source, status, call.authorized, bool(facts),
                 reused, call.identity_checks, reads, max(0, round((call.runtime.clock() - call.start) * 1000)))
