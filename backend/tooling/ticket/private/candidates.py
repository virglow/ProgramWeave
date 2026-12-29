"""Validate filters before opening the private store and minimize displayed data."""
from collections import Counter
from datetime import date, datetime
from types import MappingProxyType
import re

from ticketing.private.models import instant

from ticketing.private.owned import CandidatePage, LIST_FIELDS, LOCAL
from .contracts import Reference, Result


def valid_filters(filters):
    if type(filters) is not dict:
        return False
    for key, value in filters.items():
        if type(value) is not str or not value.strip() or value.strip() != value:
            return False
        if key in ("station_id", "program_id"):
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
                return False
        elif key == "city":
            if not re.fullmatch(r"[\u4e00-\u9fff]{1,32}", value):
                return False
        elif key in ("session_date", "ordered_date"):
            try:
                day = date.fromisoformat(value)
                if value != day.isoformat() or day in (date.min, date.max):
                    return False
            except ValueError:
                return False
        else:
            return False
    return True


def project(result, identity, filters, snap):
    if result.outcome != "OK":
        return Result(result.outcome if result.outcome in {
            "NO_MATCH", "INVALID", "DENIED", "TIMEOUT", "UNAVAILABLE"} else "CONFLICT")
    if not isinstance(result, CandidatePage) or len(result.associations) != len(result.value):
        return Result("CONFLICT")
    rows = result.value
    if not rows or len(rows) > 6 or len({r.order.ref for r in rows}) != len(rows):
        return Result("CONFLICT")
    for i, row in enumerate(rows):
        *facts, program_id, station_id = result.associations[i]
        if (row.subject != identity.user or instant(row.created) != row.created
                or type(row.order.access_version) is not int
                or snap.revisions.get(("order_access", row.order.ref), (None, None))[1] != row.order.access_version
                or facts != [identity.user, row.order.ref, row.order.access_version, row.created,
                             row.program, row.city, row.session_time]):
            return Result("CONFLICT")
        actual = dict(program_id=program_id, station_id=station_id, city=row.city,
                      session_date=row.session_time[:10],
                      ordered_date=datetime.fromisoformat(row.created).astimezone(LOCAL).date().isoformat())
        if any(actual[k] != v for k, v in filters.items()):
            return Result("CONFLICT")
        if i:
            prior = rows[i-1]
            if prior.created < row.created or (prior.created == row.created and prior.order.ref >= row.order.ref):
                return Result("CONFLICT")
    shown = rows[:5]
    names = Counter((r.program, r.city, r.session_time) for r in shown)
    ties = Counter((r.program, r.city, r.session_time, r.created) for r in shown)
    for i, row in enumerate(rows):
        if row.tail is None:
            continue
        if i >= 5 or ties[row.program, row.city, row.session_time, row.created] < 2:
            return Result("CONFLICT")
        if not re.fullmatch(r"\*{3}[a-zA-Z0-9_-]{4}", row.tail):
            return Result("CONFLICT")
    data, refs = [], []
    for i, row in enumerate(shown, 1):
        item = dict(position=i, program=row.program, city=row.city, session_time=row.session_time)
        if names[row.program, row.city, row.session_time] > 1:
            item["ordered_at"] = row.created
        fields = LIST_FIELDS
        if row.tail and ties[row.program, row.city, row.session_time, row.created] > 1:
            item["tail"] = row.tail
            fields = fields | {"order.number_tail"}
        refs.append(Reference(identity, row.order.ref, row.order.access_version, fields))
        data.append(MappingProxyType(item))
    labels = [tuple(v for k, v in item.items() if k != "position") for item in data]
    return Result("OK", tuple(data), refs=tuple(refs), truncated=len(rows) > 5,
                  clarify=len(set(labels)) < len(labels))
