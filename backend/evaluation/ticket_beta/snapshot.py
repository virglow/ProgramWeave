"""Judge-only database image and redacted differences. No domain serialization."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from .grading import annotations

# Frozen column names and keys for the Beta v1 annotation, independent of SQL order.
COLUMNS = {
    "orders": "order_ref order_no program_id station_id session_id created_at order_state business_version source updated_at",
    "order_access": "order_ref owner_user_id access_version visible_fields source updated_at",
    "order_items": ("item_ref order_ref tier_id quantity ticket_type face_unit_fen deal_unit_fen "
                    "allocated_discount_fen refunded_qty pending_refund_qty source updated_at record_version"),
    "payments": "payment_ref order_ref payment_state paid_fen source updated_at record_version",
    "issuances": "issuance_ref order_ref issuance_state issued_face_total_fen source updated_at record_version",
    "refunds": ("refund_ref order_ref item_ref refund_state quantity requested_fen credited_fen credited_at "
                "credit_source source updated_at record_version"),
}
COLUMNS = {table: names.split() for table, names in COLUMNS.items()}


def reference(case_id, turn=1):
    cases, rows = annotations()
    spec = cases[case_id]
    image = {table: {} for table in COLUMNS}
    if not 1 <= turn <= len(spec["turns"]):
        raise ValueError("invalid turn")
    keys = spec["initial"]
    for index in range(2, turn + 1):
        keys = spec.get("changes", {}).get(str(index), keys)
    for key in keys:
        for table, values in rows[key].items():
            if values[0] in image[table]:
                raise ValueError("duplicate annotated key")
            image[table][values[0]] = dict(zip(COLUMNS[table], values, strict=True))
    return image


def capture(path):
    image = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables != COLUMNS.keys():
            raise ValueError("unexpected table set")
        for table, columns in COLUMNS.items():
            info = db.execute(f"PRAGMA table_info({table})").fetchall()
            if {r[1] for r in info} != set(columns) or [r[1] for r in info if r[5]] != columns[:1]:
                raise ValueError("unexpected columns or key")
            image[table] = {}
            for row in db.execute(f"SELECT {','.join(columns)} FROM {table}"):
                record = dict(zip(columns, row, strict=True))
                if table == "order_access":
                    record["visible_fields"] = sorted(json.loads(record["visible_fields"]))
                image[table][row[0]] = record
    return image


@dataclass(frozen=True)
class Difference:
    table: str
    row: str
    kind: str
    columns: tuple = ()


def differences(before, after):
    changes = []
    for table in (before.keys() | after.keys()) - COLUMNS.keys() - {"session", "receipt"}:
        changes.append(Difference(table, "", "unexpected_table"))
    for table, columns in COLUMNS.items():
        if table not in before or table not in after:
            changes.append(Difference(table, "", "missing_table"))
            continue
        old, new = before[table], after[table]
        for key in sorted(old.keys() | new.keys()):
            alias = sha256(f"{table}/{key}".encode()).hexdigest()[:12]
            if key not in old or key not in new:
                changes.append(Difference(table, alias, "insert" if key in new else "delete"))
                continue
            fields = set(columns) | old[key].keys() | new[key].keys()
            changed = tuple(k for k in sorted(fields)
                            if k not in columns or k not in old[key] or k not in new[key]
                            or old[key][k] != new[key][k]
                            or type(old[key][k]) is not type(new[key][k]))
            if changed:
                changes.append(Difference(table, alias, "update", changed))
    return changes


@dataclass
class ReadAudit:
    tables: set = field(default_factory=set)
    writes: int = 0
    finished: bool = False


@contextmanager
def audit_reads(path):
    """For a single offline executor process, between initialization and final capture."""
    trace = ReadAudit()
    original = sqlite3.connect
    target = path.resolve()

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ:
            trace.tables.add(table)
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                      sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_TABLE):
            trace.writes += 1
        return sqlite3.SQLITE_OK

    def monitored(database, *args, **kwargs):
        db = original(database, *args, **kwargs)
        name = db.execute("PRAGMA database_list").fetchone()[2]
        if name and Path(name).resolve() == target:
            db.set_authorizer(authorize)
        return db

    with patch.object(sqlite3, "connect", monitored):
        yield trace
    trace.finished = True


def verdict(before, after, trace):
    if differences(before, after) or (trace is not None and trace.writes):
        return "fail"
    return "pass" if trace is not None and trace.finished else "unverified"
