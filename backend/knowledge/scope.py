"""每个政策目标通过系统授权定位。只读取快照的范围元数据，不召回正文。"""
from datetime import date, datetime, timedelta, timezone

from core.intent_schema import TicketIntent as I
from core.policy_conditions import REFUND_GOALS
from core.ticket_candidates import _matches_time
from core.ticket_state import Filters
from knowledge.query import KnowledgeScope, ScopeResolution, build_query, query_types
from tooling.ticket.contracts import ToolError

_EAST = timezone(timedelta(hours=8))


def _resolve(access, goal, conditions, filters, fields, now, chunks):
    ids = {}

    def clarify(missing, session_ids=()):
        return ScopeResolution(goal=goal, status="clarify", missing=missing, session_ids=session_ids, **ids)

    def absent():
        return ScopeResolution(goal=goal, status="not_found", **ids)

    pid, sid, session = (fields.get(key) for key in ("program_id", "station_id", "session_id"))
    program_name = station_name = ""
    day = date.fromisoformat(filters.date) if filters.date else None
    has_time = any((day, filters.month_day, filters.relative_date, filters.time_period, filters.venue_name))
    if filters.program_name:
        matches = access.rows("search_programs", name=filters.program_name)
        if not matches:
            return absent()
        if len(matches) != 1:
            return clarify("program_name")
        if pid and pid != matches[0]["program_id"]:
            return absent()
        pid, program_name = matches[0]["program_id"], matches[0]["name"]
    elif pid:
        matches = access.rows("get_program", program_id=pid)
        if not matches:
            return absent()
        program_name = matches[0]["name"]
    elif goal != I.REAL_NAME_RULE or sid or session or filters.city or has_time:
        return clarify("program_name")

    ids["program_id"] = pid
    if filters.city or sid:
        rows = access.rows("list_stations", program_id=pid)
        matches = [r for r in rows if (not filters.city or r["city"] == filters.city)
                   and (not sid or r["station_id"] == sid)]
        if not matches:
            return absent()
        if len(matches) != 1:
            return clarify("city")
        sid, station_name = matches[0]["station_id"], matches[0]["station_name"]
        ids["station_id"] = sid

    types = query_types(goal, conditions)
    relevant = [c for c in chunks if c.policy_type in types and c.program_id in (None, pid)
                and c.effective_from <= now < c.effective_to]
    if not sid and (goal in REFUND_GOALS or goal == I.RESCHEDULE_RULE or session or has_time
                    or pid and any(c.station_id for c in relevant)):
        return clarify("city")
    if fields.get("refund_conflict") and goal in REFUND_GOALS:
        return clarify("refund_scope")
    if goal == I.REFUND_FEE_RULE and not conditions.refund_scope:
        fee_scopes = {c.conditions.refund_scope for c in relevant
                      if c.station_id in (None, sid) and c.policy_type == "refund_fee"}
        if len(fee_scopes) > 1:
            return clarify("refund_scope")

    check_time = conditions.evaluation_mode == "session_condition"
    special = any(c.applicable_session_ids and c.station_id == sid for c in relevant)
    require_session = check_time or special or has_time
    start = None
    if require_session:
        if not sid:
            return clarify("city")
        rows = access.rows("list_sessions", station_id=sid, on_date=day)
        today = now.astimezone(_EAST).date()
        matches = []
        for row in rows:
            local = datetime.fromisoformat(row["start_at"]).astimezone(_EAST)
            if (row["program_id"] != pid or row["name"] != program_name
                    or row["station_name"] != station_name):
                raise ToolError("invalid_output")
            if (session and session != row["session_id"] or not _matches_time(local, filters, today)
                    or filters.venue_name and filters.venue_name != row["venue_name"]):
                continue
            matches.append((row["session_id"], local))
        if not matches:
            return absent()
        if filters.month_day and len({time.year for _, time in matches}) > 1:
            return clarify("date")
        if len(matches) > 1:
            return clarify("selection", tuple(key for key, _ in matches))
        session, start = matches[0]
    else:
        session = None
    scope = KnowledgeScope(scope_level="station" if sid else "program" if pid else "platform",
                           program_id=pid, station_id=sid, session_id=session, session_start_at=start, as_of=now)
    query = build_query(goal, conditions, scope, program_name=program_name, station_name=station_name)
    return ScopeResolution(goal=goal, status="ready", query=query, **ids)


def resolve_scope(access, goal, conditions, fields, now, chunks):
    filters = Filters(**{k: v for k, v in fields.items() if k in Filters.model_fields and k != "price_fen"})
    try:
        return _resolve(access, goal, conditions, filters, fields, now, chunks)
    except ToolError as exc:
        return ScopeResolution(goal=goal, status="failed", error_code=exc.code, retryable=exc.retryable)
