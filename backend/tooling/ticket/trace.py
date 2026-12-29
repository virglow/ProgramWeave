"""只记录有限集合的字段。执行统计按实际发往目录的查询计数。"""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from threading import Lock
from time import perf_counter
from uuid import uuid4


@dataclass
class ToolCall:
    role: str
    goal: str
    purpose: str
    tool_name: str
    retry_safe: bool
    call_id: str = field(default_factory=lambda: uuid4().hex)
    authorized: bool = False
    executed: bool = False
    reused: bool = False
    result_count: int = 0
    status: str = "FAILED"
    error_code: str = ""
    latency_ms: float = 0


class ToolStats:
    def __init__(self):
        self._lock = Lock()
        self._counts = defaultdict(Counter)

    def record(self, call):
        with self._lock:
            counts = self._counts[call.tool_name]
            if call.executed:
                counts["total"] += 1
                counts["latency"] += call.latency_ms
                counts["successful_reads"] += int(not call.error_code)
                counts["consecutive_fails"] = counts["consecutive_fails"] + 1 if call.error_code else 0
                counts[call.status.lower()] += 1
            if call.reused:
                counts["reused"] += 1
            if call.error_code:
                counts[call.error_code] += 1

    def snapshot(self):
        with self._lock:
            return {name: {
                "total": c["total"], "success_rate": c["successful_reads"] / c["total"] if c["total"] else 1.0,
                "avg_latency_ms": round(c["latency"] / max(1, c["total"]), 2),
                "consecutive_fails": c["consecutive_fails"], "circuit_state": "disabled",
                "timeouts": c["tool_timeout"], "denied": c["forbidden"], "invalid_input": c["invalid_input"],
                "not_found": c["not_found"], "ambiguous": c["ambiguous"], "reused": c["reused"],
            } for name, c in self._counts.items()}


class ToolTrace:
    def __init__(self, request_id, stats):
        self._request_id = request_id
        self._stats = stats
        self._lock = Lock()
        self._calls = []

    def record(self, call, started):
        call.latency_ms = round((perf_counter() - started) * 1000, 3)
        with self._lock:
            self._calls.append((started, call))
            self._stats.record(call)

    def snapshot(self):
        with self._lock:
            calls = [c for _, c in sorted(self._calls, key=lambda pair: pair[0])]
        names = dict.fromkeys(c.tool_name for c in calls if c.purpose == "role" and c.executed and not c.error_code)
        return {"request_id": self._request_id, "tools_used": list(names), "tool_calls": [asdict(c) for c in calls]}
