"""Build a new offline SQLite snapshot. Never reset an existing file."""
import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from .models import ALL_FIELDS, PARTS, Bundle, Snapshot, catalog_digest


def _catalog(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return {
            (p, t, s, tier): price for p, t, s, tier, price in db.execute("""
                SELECT program_id, station_id, session_id, tier_id, price_fen
                FROM program JOIN station USING(program_id)
                JOIN performance_session USING(station_id) LEFT JOIN ticket_tier USING(session_id)
            """)}


def _rows(data, accounts, catalog):
    sessions = {row[:3] for row in catalog}
    for order in data.orders:
        scope = (order.program_id, order.station_id, order.session_id)
        access = order.access
        if any(row.updated_at < order.created_at for row in (order, access, *order.items)):
            raise ValueError("record predates order")
        if access.owner_user_id not in accounts or access.order_ref != order.order_ref:
            raise ValueError("invalid ownership")
        if not set(access.visible_fields) <= ALL_FIELDS:
            raise ValueError("unknown visible field")
        if scope not in sessions:
            raise ValueError("unknown session or conflicting scope")
        yield "orders", order.model_dump(exclude={"access", "items", "payments", "issuances", "refunds"})
        yield "order_access", dict(access.model_dump(), visible_fields=json.dumps(sorted(access.visible_fields)))
        _check_counts(order)
        for line in order.items:
            if line.order_ref != order.order_ref or (*scope, line.tier_id) not in catalog:
                raise ValueError("invalid line association")
            if line.face_unit_fen is not None and line.face_unit_fen != catalog[*scope, line.tier_id]:
                raise ValueError("face price does not match purchase catalog")
            if (line.deal_unit_fen is not None and line.allocated_discount_fen is not None
                    and line.allocated_discount_fen > line.quantity * line.deal_unit_fen):
                raise ValueError("allocation exceeds gross amount")
            yield "order_items", line.model_dump()
        for payment in order.payments:
            if payment.state == "UNPAID" and payment.paid_fen is not None:
                raise ValueError("unpaid order has a payment amount")
        for part, records in (("payment", order.payments), ("issuance", order.issuances),
                              ("refund", order.refunds)):
            for record in records:
                if record.order_ref != order.order_ref or record.updated_at < order.created_at:
                    raise ValueError("invalid progress association")
                row = record.model_dump()
                if part == "refund":
                    _check_settlement(row, order.created_at)
                row[part + "_state"] = row.pop("state")
                yield PARTS[part].table, row


def _check_counts(order):
    # Only compare known, line-scoped quantities. Absence of a refund is not a zero count.
    counts = {}
    for refund in order.refunds:
        if refund.item_ref is None or refund.quantity is None:
            continue
        if refund.state == "CREDITED" and None in (refund.credit_source, refund.credited_at, refund.credited_fen):
            continue
        key = (refund.item_ref, refund.state)
        counts[key] = counts.get(key, 0) + refund.quantity
    for line in order.items:
        total = 0
        for state, declared in (("CREDITED", line.refunded_qty), ("PROCESSING", line.pending_refund_qty)):
            known = counts.get((line.item_ref, state), 0)
            if declared is not None and known > declared:
                raise ValueError("inconsistent refund quantity")
            total += known if declared is None else declared
        if total > line.quantity:
            raise ValueError("refund quantities exceed purchase")


def _check_settlement(row, created_at):
    fields = ("credited_at", "credited_fen", "credit_source")
    if row["credited_at"] is not None and not created_at <= row["credited_at"] <= row["updated_at"]:
        raise ValueError("inconsistent settlement time")
    if row["state"] != "CREDITED":
        if any(row[k] is not None for k in fields):
            raise ValueError("unexpected settlement evidence")
    elif any(row[k] is None for k in fields):
        # Preserve verified application facts without exposing an unverified credit.
        row.update(dict.fromkeys((*fields, "state")))


def _revisions(rows, previous):
    """Compare consecutive synthetic snapshots, independent of JSON or line order."""
    old = previous.revisions if previous else {}
    retired = previous.retired if previous else frozenset()
    keys = {p.table: p.key for p in PARTS.values()}
    current = {}
    children = {}

    def remember(key, parent, version, facts):
        if key in retired or key in current:
            raise ValueError("duplicate or retired identity")
        digest = sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
        if key in old:
            before, last, fingerprint = old[key]
            if before != parent or version < last or (digest != fingerprint) != (version > last):
                raise ValueError("inconsistent record identity or revision")
        current[key] = (parent, version, digest)

    for table, row in rows:
        ref = row["order_ref"]
        if table == "order_access":
            remember((table, ref), ref, row["access_version"], (row["owner_user_id"], row["visible_fields"]))
        elif table != "orders":
            key = (table, row[keys[table]])
            facts = {k: v for k, v in row.items() if k != "record_version"}
            remember(key, ref, row["record_version"], facts)
            children.setdefault(ref, []).append((key, current[key][2]))
    for table, row in rows:
        if table == "orders":
            ref = row["order_ref"]
            facts = {k: v for k, v in row.items() if k != "business_version"}
            remember((table, ref), row["order_no"], row["business_version"], (facts, sorted(children.get(ref, ()))))
            remember(("numbers", row["order_no"]), ref, 1, ref)
    return MappingProxyType(current), retired.union(old.keys() - current.keys())


def build_snapshot(bundle, *, account_keys, catalog, run_dir, previous=None) -> Snapshot:
    try:
        data = Bundle.model_validate(bundle)
    except ValidationError:
        raise ValueError("invalid private record") from None
    if not data.simulated:
        raise ValueError("synthetic data required")
    catalog = Path(catalog).resolve()
    try:
        digest = catalog_digest(catalog)
        lookup = _catalog(catalog)
        if digest != catalog_digest(catalog):
            raise ValueError("catalog changed during initialization")
    except (OSError, sqlite3.Error):
        raise ValueError("missing or invalid catalog") from None
    rows = list(_rows(data, frozenset(account_keys), lookup))
    revisions, retired = _revisions(rows, previous)
    root = Path(run_dir).absolute()
    if ".." in root.parts or root.resolve() != root:
        raise ValueError("unsafe snapshot directory")
    if root.exists() and (not root.is_dir() or any(
            not p.is_file() or p.is_symlink() or not p.match("pw-private-*.sqlite3") for p in root.iterdir())):
        raise ValueError("a dedicated private directory is required")
    root.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=root, prefix="pw-private-", suffix=".sqlite3", delete=False) as f:
        path = Path(f.name)
    try:
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
            for table, row in rows:
                columns = ",".join(row)
                params = ",".join("?" for _ in row)
                db.execute(f"INSERT INTO {table} ({columns}) VALUES ({params})", tuple(row.values()))
    except sqlite3.Error:
        path.unlink(missing_ok=True)
        raise ValueError("inconsistent private snapshot") from None
    return Snapshot(path, catalog, digest, revisions, retired)
