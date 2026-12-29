"""Scoped reads for the trusted tool adapter. Never return these records to roles."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import sqlite3

from .models import AccessDecision, OrderRef, ReadResult, catalog_digest, instant
from .repository import PrivateReader, _guard_read, _valid_scope

LIST_FIELDS = frozenset({"order.program_id", "order.station_id", "order.session_id", "order.created_at"})
LOCAL = timezone(timedelta(hours=8))


@dataclass(frozen=True, repr=False)
class Candidate:
    subject: str
    order: OrderRef
    created: str
    program: str
    city: str
    session_time: str
    tail: str | None


@dataclass(frozen=True, repr=False)
class CandidatePage(ReadResult):
    associations: tuple = ()


class OwnedReader(PrivateReader):
    @_guard_read
    def resolve_ref(self, *, subject, order_no):
        return self._resolve_ref(subject=subject, order_no=order_no, attest=True)

    def check_target(self, subject, ref, version):
        """Check eligibility for clarification only. No field grant is returned."""
        if (not all(type(v) is str and v.strip() for v in (subject, ref))
                or type(version) is not int or not 0 < version < 2**63):
            return AccessDecision("DENIED")
        try:
            with self._connection(facts=False) as (db, snap):
                row = db.execute("""SELECT 1 FROM order_access
                                    WHERE owner_user_id=? AND order_ref=? AND access_version=?
                                    AND json_array_length(visible_fields)>0""",
                                 (subject, ref, version)).fetchone()
                if row and snap.revisions.get(("order_access", ref), (None, None))[1] == version:
                    return AccessDecision("ALLOWED")
                return AccessDecision("DENIED")
        except (OSError, sqlite3.Error, ValueError):
            return AccessDecision("UNAVAILABLE")

    def check_many(self, subject, checks):
        """One permission snapshot; no catalog, order lookup, or fact reads."""
        denied = AccessDecision("DENIED")
        needed = {}
        for ref, version, fields in checks:
            if not _valid_scope(subject, ref, fields, version):
                return denied
            prior, names = needed.setdefault(ref, (version, set()))
            if prior != version:
                return denied
            names.update(fields)
        if not needed:
            return denied
        try:
            with self._connection(facts=False) as (db, snap):
                query = ("SELECT order_ref,access_version,visible_fields FROM order_access "
                         "WHERE owner_user_id=? AND order_ref IN (" + ",".join("?" for _ in needed) + ")")
                rows = db.execute(query, (subject, *needed)).fetchall()
                if len(rows) != len(needed):
                    return denied
                for ref, version, visible in rows:
                    expected, fields = needed[ref]
                    if (version != expected or version != snap.revisions["order_access", ref][1]
                            or not fields.issubset(json.loads(visible))):
                        return denied
                return AccessDecision("ALLOWED")
        except (KeyError, OSError, sqlite3.Error, ValueError):
            return AccessDecision("UNAVAILABLE")

    @_guard_read
    def read_proven(self, **args):
        return self._read_part(**args, attest=True)

    @_guard_read
    def list_owned(self, subject, filters):
        clauses = ["a.owner_user_id = ?"]
        args = [subject]
        for key, column in (("program_id", "p.program_id"), ("station_id", "s.station_id"),
                            ("city", "s.city"), ("session_date", "substr(x.start_at,1,10)")):
            if key in filters:
                clauses.append(column + " = ?")
                args.append(filters[key])
        if "ordered_date" in filters:
            start = datetime.fromisoformat(filters["ordered_date"]).replace(tzinfo=LOCAL)
            clauses.append("o.created_at >= ? AND o.created_at < ?")
            args.extend(instant(x.isoformat()) for x in (start, start + timedelta(days=1)))
        if "station_id" in filters and ("city" in filters or "program_id" in filters):
            snap = self._current()
            if catalog_digest(snap.catalog) != snap.catalog_digest:
                return ReadResult("CONFLICT")
            with self._open(snap.catalog) as db:
                station = db.execute("SELECT city, program_id FROM station WHERE station_id=?",
                                     (filters["station_id"],)).fetchone()
                if not station or any(filters[k] != station[k] for k in ("city", "program_id") if k in filters):
                    return ReadResult("INVALID")
        with self._connection() as (db, snap):
            db.execute("ATTACH DATABASE ? AS catalog", (snap.catalog.as_uri() + "?mode=ro",))
            rows = db.execute(f"""
                SELECT a.owner_user_id, a.access_version, a.visible_fields, o.order_ref, o.created_at,
                       p.program_id, s.station_id, p.name, s.city, x.start_at
                FROM order_access a JOIN orders o USING(order_ref)
                JOIN catalog.program p ON o.program_id=p.program_id
                JOIN catalog.station s ON s.station_id=o.station_id AND s.program_id=p.program_id
                JOIN catalog.performance_session x ON x.session_id=o.session_id AND x.station_id=s.station_id
                WHERE {" AND ".join(clauses)}
                ORDER BY o.created_at DESC, o.order_ref ASC LIMIT 6
            """, args).fetchall()
            tails = {}

            def label(r):
                return r["name"], r["city"], r["start_at"], r["created_at"]

            for row in rows[:5]:
                if ("order.number_tail" in json.loads(row["visible_fields"])
                        and sum(label(r) == label(row) for r in rows[:5]) > 1):
                    tails[row["order_ref"]] = db.execute("""
                        SELECT CASE WHEN length(order_no)>4 THEN '***' || substr(order_no,-4) END
                        FROM orders JOIN order_access USING(order_ref)
                        WHERE owner_user_id=? AND order_ref=? AND access_version=?""",
                        (subject, row["order_ref"], row["access_version"])).fetchone()[0]
        found = []
        for row in rows:
            if not LIST_FIELDS <= set(json.loads(row["visible_fields"])):
                return ReadResult("DENIED")
            order = OrderRef(row["order_ref"], row["access_version"])
            if snap.revisions["order_access", order.ref][1] != order.access_version:
                return ReadResult("CONFLICT")
            found.append(Candidate(row["owner_user_id"], order, row["created_at"],
                                   row["name"], row["city"], row["start_at"], tails.get(order.ref)))
        if not found:
            return ReadResult("NO_MATCH")
        # Keep the original join columns internal, separate from mapped candidates.
        links = tuple((r["owner_user_id"], r["order_ref"], r["access_version"], r["created_at"],
                       r["name"], r["city"], r["start_at"], r["program_id"], r["station_id"])
                      for r in rows)
        return CandidatePage("OK", tuple(found), associations=links)
