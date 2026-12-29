"""Fixed server grants, never populated by a role, skill, or tool parameter."""
from types import MappingProxyType


def _part(part, names):
    return part, tuple(f"{part}.{name}" for name in names.split())


FIELDS = MappingProxyType({
    "order": _part("order", "program_id station_id session_id order_state"),
    "quantity": _part("item", "quantity"),
    "scope": _part("order", "program_id station_id session_id"),
    "tickets": _part("item", "ticket_type quantity refunded_qty pending_refund_qty"),
    "payment": _part("payment", "state"),
    "amount": _part("payment", "state paid_fen"),
    "issuance": _part("issuance", "state"),
    "refund": _part("refund", "state"),
    "application": _part("refund", "state requested_fen"),
    "settlement": _part("refund", "state credited_at credited_fen credit_source"),
})
GOALS = MappingProxyType({
    "order_query": frozenset({"order", "quantity"}),
    "payment_status": frozenset({"payment", "amount"}),
    "issuance_status": frozenset({"issuance", "payment"}),
    "refund_status": frozenset({"refund", "application", "settlement"}),
    "refund_check": frozenset({"scope", "tickets", "payment", "issuance"}),
})
