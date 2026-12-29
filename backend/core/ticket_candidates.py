"""按目录复查显示对象和指代，不从自然语言答案中解析编号。"""
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone

from core.ticket_state import CandidateKind, CandidateSet, Resolved, Source, TicketConversationState, TurnDraft
from tooling.ticket.executor import TicketToolExecutor, ToolTurn


@dataclass(frozen=True)
class Presentation:
    state: TicketConversationState
    lines: tuple[str, ...] = ()


class InvalidPresentation(ValueError):
    """已无可信结果，不能发送原回答或写入新编号。"""


def _verification(programs, draft, purpose, kind):
    # 独立状态测试可传入本地服务，仍经过同一个受控执行器。
    tools = programs if isinstance(programs, ToolTurn) else TicketToolExecutor(programs).start(draft.request_id)
    return tools.verify(draft, purpose, kind)


_PARENTS = {
    "program": (),
    "station": ("program_id",),
    "session": ("program_id", "station_id"),
    "tier": ("program_id", "station_id", "session_id"),
}


def candidate_label(kind, row):
    if kind == "session":
        return f"{row['name']} {row['city']} {row['start_at'][:16].replace('T', ' ')}"
    return row[{"program": "name", "station": "station_name", "tier": "tier_name"}[kind]]


def _matches_time(start, filters, today):
    if filters.month_day and start.strftime("%m-%d") != filters.month_day:
        return False
    period = filters.time_period
    if period:
        periods = ("早场", "上午") if start.hour < 12 else ("午场", "下午") if start.hour < 18 else ("晚场", "晚上")
        if period not in periods:
            return False
    token = filters.relative_date
    if not token:
        return True
    days = {"今天": 0, "明天": 1, "后天": 2, "昨天": -1}
    if token in days:
        return start.date() == today + timedelta(days=days[token])
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=int(token.startswith("下")))
    day = (start.date() - monday).days
    if token.endswith("周"):
        return 0 <= day <= 6
    if token.endswith("周末"):
        return day in (5, 6)
    return 0 <= day <= 6 and token.replace("天", "日").endswith("一二三四五六日"[day])


def _sessions(programs, filters, scope, *, by_station=False):
    day = date.fromisoformat(filters.date) if filters.date else None
    if by_station and scope.station_id and filters.price_fen is None:
        result = programs.rows("list_sessions", station_id=scope.station_id, on_date=day)
    else:
        result = programs.rows("resolve_program_context", name=filters.program_name, program_id=scope.program_id,
                               station_id=scope.station_id, city=filters.city, on_date=day, price_fen=filters.price_fen)
    today = programs.clock().astimezone(timezone(timedelta(hours=8))).date()
    return {r["session_id"]: r for r in result
            if _matches_time(datetime.fromisoformat(r["start_at"]), filters, today)
            and all(not getattr(filters, k) or getattr(filters, k) == r[k]
                    for k in ("artist", "program_type", "venue_name"))}


def catalog_rows(programs, filters, scope, kind):
    constrained = filters.values_set().keys() - {"program_name", "artist", "program_type"}
    if kind == "program":
        if scope.program_id:
            found = programs.rows("get_program", program_id=scope.program_id)
        else:
            found = programs.rows("search_programs", name=filters.program_name, artist=filters.artist,
                                  program_type=filters.program_type)
        projects = {}
        for row in found:
            match = scope if scope.program_id else Resolved(program_id=row["program_id"])
            if not constrained or _sessions(programs, filters, match):
                projects[row["program_id"]] = row
        return projects
    if kind == "station":
        if constrained or not scope.program_id:
            return {r["station_id"]: r for r in _sessions(programs, filters, scope).values()}
        found = programs.rows("list_stations", program_id=scope.program_id)
        return {r["station_id"]: r for r in found}
    sessions = _sessions(programs, filters, scope, by_station=True)
    if kind == "session":
        return sessions
    if scope.session_id not in sessions:
        return {}
    tiers = programs.rows("list_ticket_tiers", session_id=scope.session_id)
    return {r["tier_id"]: {**scope.values_set(), **r} for r in tiers
            if filters.price_fen is None or r["price_fen"] == filters.price_fen}


def _bind(state, resolved, request_id, origin):
    sources = {k: v for k, v in state.sources.items() if k in state.filters.values_set()}
    for key in resolved.values_set():
        sources[key] = Source(origin=origin, request_id=request_id)
    return state.model_copy(update=dict(resolved=resolved, sources=sources, awaiting_fields=()))


def present(draft: TurnDraft, programs, kind: CandidateKind, shown_ids, *, now, ttl=600) -> Presentation:
    """None 表示要求唯一结果。显式列表允许截取或重排，但不得添加目录以外的对象。"""
    state = draft.state
    if kind not in _PARENTS or ttl <= 0 or draft.clarification or not state.active_intent:
        raise InvalidPresentation("当前不能绑定候选")
    access = _verification(programs, draft, "presentation", kind)
    rows = catalog_rows(access, state.filters, state.resolved, kind)
    if shown_ids is None:
        key = getattr(state.resolved, kind + "_id")
        if not key and len(rows) == 1:
            key = next(iter(rows))
        if not key or key not in rows:
            raise InvalidPresentation("对象已失效或无法唯一确定")
        resolved = Resolved(**{k: rows[key][k] for k in (*_PARENTS[kind], kind + "_id")})
        bound = _bind(state, resolved, draft.request_id, "catalog")
        return Presentation(current_state(bound, now))
    if not shown_ids or len(set(shown_ids)) != len(shown_ids) or not set(shown_ids) <= rows.keys():
        raise InvalidPresentation("展示列表无效")
    shown = [rows[key] for key in shown_ids]
    scope = Resolved(**{k: shown[0][k] for k in _PARENTS[kind]
                        if all(r[k] == shown[0][k] for r in shown)})
    candidates = CandidateSet(kind=kind, ordered_ids=shown_ids, filters=state.filters, scope=scope,
                              source_request_id=draft.request_id, shown_at=now, expires_at=now + ttl)
    state = _bind(state, scope, draft.request_id, "catalog")
    state = state.model_copy(update=dict(candidates=candidates, awaiting_fields=("selection",)))
    lines = tuple(f"{i}. {candidate_label(kind, r)}" for i, r in enumerate(shown, 1))
    return Presentation(state, lines)


def without_page(state):
    waiting = tuple(k for k in state.awaiting_fields if k != "selection")
    return state.model_copy(update=dict(candidates=None, awaiting_fields=waiting))


def current_state(state, now):
    page = state.candidates
    if page and (not page.shown_at <= now < page.expires_at or page.filters != state.filters
                 or not page.scope.values_set().items() <= state.resolved.values_set().items()):
        return without_page(state)
    return state


def reject_selection(state, entities):
    page = state.candidates
    rejected = entities.get("rejected_type", [])
    if page and (not rejected or rejected[0] in ("candidate", page.kind)):
        scope = page.scope
    else:
        # 即使展示已过期，明确否定的场次也不能继续传给角色。
        parents = _PARENTS.get(rejected[0], ()) if rejected else ()
        scope = Resolved(**{k: getattr(state.resolved, k) for k in parents})
        state = without_page(state)
    retained = state.filters.values_set() | scope.values_set()
    sources = {k: v for k, v in state.sources.items() if k in retained}
    return state.model_copy(update=dict(resolved=scope, sources=sources))


def select_candidate(draft, programs, entities, now):
    state = draft.state
    page = state.candidates
    indexes = entities.get("candidate_index", [])
    offsets = entities.get("candidate_offset", [])
    if offsets:
        if (indexes or len(offsets) != 1 or not page or page.kind != "session"
                or state.resolved.session_id not in page.ordered_ids):
            return replace(draft, clarification="invalid_reference")
        indexes = [page.ordered_ids.index(state.resolved.session_id) + 1 + offsets[0]]
    if (not page or len(indexes) != 1 or type(indexes[0]) is not int
            or not 1 <= indexes[0] <= len(page.ordered_ids)):
        return replace(draft, clarification="invalid_reference")
    types = entities.get("reference_type", [])
    if len(types) != 1 or types[0] not in ("candidate", page.kind):
        return replace(draft, clarification="reference_kind")
    index = indexes[0]
    key = page.ordered_ids[index - 1]
    # 查询故障交给整轮处理，只有成功复核后确认不存在才清除候选。
    access = _verification(programs, draft, "selection", page.kind)
    row = catalog_rows(access, page.filters, page.scope, page.kind).get(key) if programs else None
    if not row:
        return replace(draft, state=without_page(state), clarification="invalid_reference")
    resolved = Resolved(**{k: row[k] for k in (*_PARENTS[page.kind], page.kind + "_id")})
    return replace(draft, state=_bind(state, resolved, draft.request_id, "selection"))
