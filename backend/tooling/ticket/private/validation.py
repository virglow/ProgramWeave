"""Validate returned rows against the request and the immutable snapshot index."""
import re
from types import MappingProxyType

from ticketing.private.models import PARTS, instant
from ticketing.private.repository import ProvenRead

from .contracts import Result


def _valid(name, value, spec):
    if value is None:
        return name not in {"program_id", "station_id", "session_id", "order_state", "quantity"}
    if name.endswith(("_fen", "_qty")) or name == "quantity":
        return type(value) is int and (1 if name == "quantity" else 0) <= value < 2**63
    if type(value) is not str:
        return False
    if name == "state":
        return value in spec.states
    if name == "order_state":
        return value in {"OPEN", "CANCELLED"}
    if name == "credited_at":
        return instant(value) == value
    if name == "credit_source":
        return value == "mock_settlement"
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value))


def validated(reply, snap, *, subject, ref, expected_access_version, part, fields):
    conflict = Result("CONFLICT")
    if reply.outcome not in {"OK", "PARTIAL"}:
        if reply.outcome == "MISSING":
            return Result("MISSING", missing_fields=tuple(sorted(fields)))
        if reply.outcome == "NO_MATCH":
            return Result("UNVERIFIED")
        if reply.outcome in {"DENIED", "TIMEOUT", "UNAVAILABLE"}:
            return Result(reply.outcome)
        return conflict
    if not isinstance(reply, ProvenRead) or not reply.value:
        return conflict
    spec = PARTS[part]
    keys = {k.split(".")[1] for k in fields}
    seen, missing, output = set(), set(), []
    try:
        if (type(reply.business_version) is not int
                or reply.business_version != snap.revisions["orders", ref][1]
                or expected_access_version != snap.revisions["order_access", ref][1]):
            return conflict
        for row, link, source in zip(reply.value, reply.links, reply.evidence, strict=True):
            parent, revision, _ = snap.revisions[spec.table, link.key]
            if (link.subject != subject or link.order != ref or type(link.access_version) is not int
                    or link.access_version != expected_access_version or link.key in seen
                    or (link.key if part == "order" else parent) != ref
                    or source.source != spec.source or type(source.version) is not int
                    or source.version != revision or instant(source.updated_at) != source.updated_at
                    or row.keys() != keys or not all(_valid(k, v, spec) for k, v in row.items())):
                return conflict
            if row.get("state") is None and "state" in row and part != "refund":
                return conflict
            if row.get("state") == "UNPAID" and row.get("paid_fen") is not None:
                return conflict
            if "credited_fen" in row:
                evidence = [row[k] is not None for k in ("credit_source", "credited_at", "credited_fen")]
                if not (all(evidence) if row["state"] == "CREDITED" else not any(evidence)):
                    return conflict
            if "refunded_qty" in row and sum(row[k] or 0 for k in ("refunded_qty", "pending_refund_qty")) > row["quantity"]:
                return conflict
            seen.add(link.key)
            missing.update(f"{part}.{k}" for k, v in row.items() if v is None)
            output.append(MappingProxyType(dict(row)))
        if part in {"item", "refund"}:
            expected = {key for (table, key), (parent, _, _) in snap.revisions.items()
                        if table == spec.table and parent == ref}
            if seen != expected:
                return conflict
        if set(reply.missing_fields) != missing or bool(missing) != (reply.outcome == "PARTIAL"):
            return conflict
        if part in {"order", "payment", "issuance"} and len(output) != 1:
            return conflict
    except (ValueError, KeyError, TypeError, AttributeError):
        return conflict
    return Result(reply.outcome, tuple(output), missing_fields=tuple(sorted(missing)),
                  business_version=reply.business_version, evidence=tuple(reply.evidence))
