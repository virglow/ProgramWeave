"""Private data reads are always scoped to the supplied server identity."""
import json
import sqlite3
from contextlib import closing, contextmanager
from functools import wraps
from dataclasses import dataclass
from types import MappingProxyType

from .models import (ALL_FIELDS, PARTS, AccessDecision, Evidence, NoMatchingOrder,
                     OrderRef, ReadResult, catalog_digest, instant)


@dataclass(frozen=True, repr=False)
class Association:
    subject: str
    order: str
    access_version: int
    key: str


@dataclass(frozen=True, repr=False)
class ProvenRead(ReadResult):
    links: tuple[Association, ...] = ()


def _valid(key):
    return type(key) is str and bool(key.strip())


def _valid_scope(subject, ref, fields, version):
    return (_valid(subject) and _valid(ref) and type(version) is int and 0 < version < 2**63
            and isinstance(fields, (set, frozenset, list, tuple)) and bool(fields)
            and all(type(key) is str and key in ALL_FIELDS for key in fields))


def _permitted(db, subject, ref, fields, version):
    row = db.execute("""SELECT visible_fields FROM order_access
                        WHERE order_ref=? AND owner_user_id=? AND access_version=?""",
                     (ref, subject, version)).fetchone()
    return bool(row and fields.issubset(json.loads(row[0])))


def _guard_read(method):
    @wraps(method)
    def guarded(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except NoMatchingOrder:
            return ReadResult("NO_MATCH")
        except TimeoutError:
            return ReadResult("TIMEOUT")
        except (OSError, sqlite3.Error):
            return ReadResult("UNAVAILABLE")
        except ValueError:
            return ReadResult("CONFLICT")
    return guarded


class _Queries:
    """Recheck the tool budget at each statement, including within one transaction."""
    def __init__(self, db, guard):
        self._db = db
        self._guard = guard

    def execute(self, sql, parameters=()):
        self._guard()
        return self._db.execute(sql, parameters)


class PrivateReader:
    def __init__(self, current, *, guard=lambda: None):
        self._current = current
        self._guard = guard

    @contextmanager
    def _open(self, path):
        uri = path.as_uri() + "?mode=ro"
        self._guard()
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield _Queries(db, self._guard)

    @contextmanager
    def _connection(self, *, facts=True):
        snap = self._current()
        if facts and catalog_digest(snap.catalog) != snap.catalog_digest:
            raise ValueError("catalog mismatch")
        with self._open(snap.path) as db:
            db.execute("BEGIN")
            yield db, snap

    @_guard_read
    def resolve_ref(self, *, subject, order_no) -> ReadResult[OrderRef]:
        return self._resolve_ref(subject=subject, order_no=order_no, attest=False)

    def _resolve_ref(self, *, subject, order_no, attest):
        if not _valid(subject) or not _valid(order_no):
            return ReadResult("DENIED")
        with self._connection() as (db, snap):
            row = db.execute("""SELECT order_ref, access_version, owner_user_id FROM order_access JOIN orders USING(order_ref)
                                WHERE owner_user_id=? AND order_no=? AND json_array_length(visible_fields)>0""",
                             (subject, order_no)).fetchone()
        if not row:
            return ReadResult("UNVERIFIED")
        if (snap.revisions.get(("numbers", order_no), (None,))[0] != row["order_ref"]
                or snap.revisions.get(("order_access", row["order_ref"]), (None, None))[1] != row["access_version"]):
            return ReadResult("CONFLICT")
        target = OrderRef(row["order_ref"], row["access_version"])
        if attest:
            link = Association(row["owner_user_id"], target.ref, target.access_version, target.ref)
            return ProvenRead("OK", target, links=(link,))
        return ReadResult("OK", target)

    def check_access(self, *, subject, ref, fields, expected_access_version) -> AccessDecision:
        if not _valid_scope(subject, ref, fields, expected_access_version):
            return AccessDecision("DENIED")
        try:
            with self._connection(facts=False) as (db, _):
                allowed = _permitted(db, subject, ref, frozenset(fields), expected_access_version)
            return AccessDecision("ALLOWED" if allowed else "DENIED")
        except NoMatchingOrder:
            return AccessDecision("DENIED")
        except (OSError, sqlite3.Error, ValueError):
            return AccessDecision("UNAVAILABLE")

    @_guard_read
    def read_part(self, *, subject, ref, part, fields, expected_access_version):
        return self._read_part(subject=subject, ref=ref, part=part, fields=fields,
                               expected_access_version=expected_access_version, attest=False)

    def _read_part(self, *, subject, ref, part, fields, expected_access_version, attest):
        if type(part) is not str or not _valid_scope(subject, ref, fields, expected_access_version):
            return ReadResult("DENIED")
        spec = PARTS.get(part)
        fields = frozenset(fields)
        if not spec or not fields <= {f"{part}.{name}" for name in spec.fields}:
            return ReadResult("DENIED")
        with self._connection() as (db, snap):
            if not _permitted(db, subject, ref, fields, expected_access_version):
                return ReadResult("DENIED")
            names = [name for name in spec.fields if f"{part}.{name}" in fields]
            columns = ", ".join(f"d.{part}_state AS state" if key == "state" else f"d.{key}" for key in names)
            version = "business_version" if part == "order" else "record_version"
            rows = db.execute(f"""SELECT a.owner_user_id, a.access_version, d.order_ref, d.{spec.key} AS record_key, o.business_version, d.source, d.updated_at,
                                         d.{version} AS revision, {columns}
                                  FROM {spec.table} d JOIN orders o ON o.order_ref=d.order_ref
                                  JOIN order_access a ON a.order_ref=d.order_ref
                                  WHERE a.owner_user_id=? AND d.order_ref=? AND a.access_version=?
                                  ORDER BY d.{spec.key}""", (subject, ref, expected_access_version)).fetchall()
        if not rows:
            return ReadResult("MISSING", missing_fields=tuple(sorted(fields)))
        try:
            business = rows[0]["business_version"]
            if type(business) is not int or snap.revisions[("orders", ref)][1] != business:
                return ReadResult("CONFLICT")
            for row in rows:
                parent, revision, _ = snap.revisions[(spec.table, row["record_key"])]
                if (row["order_ref"] != ref or row["business_version"] != business
                        or (part != "order" and parent != ref) or row["revision"] != revision
                        or row["source"] != spec.source or type(row["revision"]) is not int or row["revision"] < 1):
                    return ReadResult("CONFLICT")
                for key in names:
                    value = row[key]
                    if key == "state" and value not in spec.states and not (part == "refund" and value is None):
                        return ReadResult("CONFLICT")
                    if key.endswith("_fen") and value is not None and (type(value) is not int or value < 0):
                        return ReadResult("CONFLICT")
            stamps = tuple(Evidence(row["source"], instant(row["updated_at"]), row["revision"]) for row in rows)
            values = tuple(MappingProxyType({key: row[key] for key in names}) for row in rows)
        except (IndexError, KeyError, TypeError, ValueError):
            return ReadResult("CONFLICT")
        missing = tuple(f"{part}.{name}" for name in names if any(r[name] is None for r in rows))
        result = ("PARTIAL" if missing else "OK", values, business, missing, stamps)
        if attest:
            links = tuple(Association(row["owner_user_id"], row["order_ref"], row["access_version"],
                                      row["record_key"]) for row in rows)
            return ProvenRead(*result, links=links)
        return ReadResult(*result)
