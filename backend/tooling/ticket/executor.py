"""注册表归执行环境所有。每轮创建独立上下文，角色只能使用已分配的查询。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import date
from threading import Lock
from time import perf_counter

from pydantic import ValidationError

from ticketing.models import Status
from tooling.ticket.catalog import validate_result
from tooling.ticket.contracts import ToolError
from tooling.ticket.registry import TicketToolRegistry, catalog_specs
from tooling.ticket.trace import ToolCall, ToolStats, ToolTrace

# 调用方在 asyncio 的工作线程内运行。独立、限宽的只读查询池避免等待同一线程池。
_READS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ticket-read")


class TicketToolExecutor:
    def __init__(self, programs, *, timeout_seconds=3):
        self.registry = TicketToolRegistry(catalog_specs(timeout_seconds))
        self._programs = programs
        self.stats = ToolStats()

    def get_stats(self):
        return self.stats.snapshot()

    def start(self, request_id):
        return ToolTurn(self, request_id)


class ToolTurn:
    def __init__(self, executor, request_id):
        self._executor = executor
        self.request_id = request_id
        self._trace = ToolTrace(request_id, executor.stats)
        self._lock = Lock()
        self._closed = False
        self._pending = {}

    def close(self, access=None):
        """停止本轮或单个授权范围。已进入 SQLite 的读取可结束，但不得再提交结果或发起下一次读取。"""
        with self._lock:
            if access is None:
                self._closed = True
            else:
                access._closed = True
            for owner, (future, call, started) in list(self._pending.items()):
                if access is None or owner is access:
                    future.cancel()
                    self._trace.record(replace(call, status="FAILED", error_code="cancelled"), started)
                    del self._pending[owner]

    def _read(self, access, spec, args, call, started):
        with self._lock:
            if self._closed or access._closed:
                raise ToolError("cancelled")
            call.executed = True
            future = _READS.submit(getattr(self._executor._programs, spec.name), **args)
            self._pending[access] = (future, call, started)
        try:
            return future.result(timeout=spec.timeout_seconds)
        except TimeoutError:
            future.cancel()
            raise ToolError("tool_timeout") from None
        except Exception:
            raise ToolError("tool_error") from None

    def _finish(self, access, call, started):
        with self._lock:
            self._pending.pop(access, None)
            if not self._closed and not access._closed:
                self._trace.record(call, started)

    def trace(self):
        return self._trace.snapshot()

    def for_role(self, assignment, context, goal):
        if assignment.role != context.role or goal not in assignment.goals or goal not in context.goals:
            raise ToolError("forbidden")
        return CatalogAccess(self, assignment.role, goal, "role", context.fields)

    def business_time(self):
        return self._executor._programs.clock()

    def policy_scope(self, context, goal=None):
        if context.role != "policy":
            raise ToolError("forbidden")
        if goal is not None and goal not in context.goals:
            raise ToolError("forbidden")
        return CatalogAccess(self, "system", goal or context.intent, "policy_scope", context.fields)

    def verify(self, draft, purpose, kind):
        state = draft.state
        if purpose == "selection":
            page = state.candidates
            if not page or page.kind != kind:
                raise ToolError("forbidden")
            fields = page.filters.values_set() | page.scope.values_set()
        elif purpose == "presentation":
            fields = state.filters.values_set() | state.resolved.values_set()
        else:
            raise ToolError("forbidden")
        return CatalogAccess(self, "system", draft.intent, purpose, fields, kind)


class CatalogAccess:
    def __init__(self, turn, role, goal, purpose, fields, kind=None):
        self._turn = turn
        self._role = role
        self._goal = goal
        self._purpose = purpose
        self._kind = kind
        self._fields = dict(fields)
        self._cache = {}
        self._programs = set()
        self._sessions = set()
        self._verified_station = None
        self._closed = False

    async def run(self, fn, *args):
        try:
            return await asyncio.to_thread(fn, self, *args)
        finally:
            self._turn.close(self)

    def clock(self):
        return self._turn._executor._programs.clock()

    def rows(self, name, /, **params):
        result = self.call(name, **params)
        if result.status == Status.MISSING_INFO:
            raise ToolError("missing_info")
        return result.data

    def _scope(self, name, args):
        fields = self._fields
        program = fields.get("program_id")
        if self._purpose == "policy_scope":
            if name == "get_program":
                return args["program_id"] == program
            if name == "list_stations" and program:
                return args["program_id"] == program
        if name in {"get_program", "list_stations"}:
            return args["program_id"] == program or args["program_id"] in self._programs
        if name == "list_ticket_tiers":
            return args["session_id"] in self._sessions
        day = date.fromisoformat(fields["date"]) if fields.get("date") else None
        if name == "list_sessions":
            station = self._verified_station if self._purpose == "policy_scope" else fields.get("station_id")
            return (args["station_id"] == station and args.get("on_date") == day
                    and fields.get("price_fen") is None)
        if args.get("name") != fields.get("program_name"):
            return False
        if name == "search_programs":
            return all(args.get(k) == fields.get(k) for k in ("artist", "program_type"))
        return (name == "resolve_program_context" and args.get("on_date") == day
                and (args.get("program_id") == program or args.get("program_id") in self._programs)
                and all(args.get(k) == fields.get(k) for k in ("city", "station_id", "price_fen")))

    def call(self, name, /, **params):
        started = perf_counter()
        spec = self._turn._executor.registry.get(name)
        call = ToolCall(self._role, self._goal, self._purpose, name if spec else "unknown",
                        spec.retry_safe if spec else False)
        try:
            if not self._turn._executor.registry.allows(spec, self._role, self._goal, self._purpose, self._kind):
                raise ToolError("forbidden")
            result = self._run(spec, params, call, started)
            call.status = result.status.value
            call.result_count = len(result.data)
            return result
        except ToolError as exc:
            call.error_code = exc.code
            raise
        finally:
            self._turn._finish(self, call, started)

    def _run(self, spec, params, call, started):
        if self._closed or self._turn._closed:
            raise ToolError("cancelled")
        name = spec.name
        try:
            args = spec.input_schema.model_validate(params).model_dump(exclude_none=True)
        except ValidationError:
            raise ToolError("invalid_input") from None
        if not self._scope(name, args):
            raise ToolError("forbidden")
        call.authorized = True
        key = (name, tuple(args.items()))
        if key in self._cache:
            call.reused = True
            return deepcopy(self._cache[key])
        result = self._turn._read(self, spec, args, call, started)
        result = validate_result(spec, args, result, self._fields)
        self._cache[key] = deepcopy(result)
        if result.status in {Status.SUCCESS, Status.AMBIGUOUS}:
            if name == "search_programs":
                if self._purpose != "policy_scope" or len(result.data) == 1:
                    self._programs.update(r["program_id"] for r in result.data)
            if name == "list_stations" and self._purpose == "policy_scope":
                station, city = self._fields.get("station_id"), self._fields.get("city")
                matches = [r for r in result.data if (city or station) and (not city or r["city"] == city)
                           and (not station or r["station_id"] == station)]
                self._verified_station = matches[0]["station_id"] if len(matches) == 1 else None
            if name in {"list_sessions", "resolve_program_context"}:
                selected = self._fields.get("session_id")
                self._sessions.update(r["session_id"] for r in result.data
                                      if not selected or selected == r["session_id"])
        return result
