"""Formal public weather boundary. No access to private tools or conversation state."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic

from application.mixed_turn import Section
from core.weather_input import CITIES, forecast_day
from tooling.ticket import weather_mcp
from tooling.ticket.weather_contract import TOOL, PROVIDER, temperatures

LOCAL = timezone(timedelta(hours=8))
FIXED = "固定模拟天气"
UNKNOWN = Section("unverified", "天气暂时无法核验。")


class Weather:
    def __init__(self, mode="off", *, limit=0, connect=None, observe=None):
        if mode not in {"off", "fixed", "open-meteo"} or (
                mode == "open-meteo" and (type(limit) is not int or not 1 <= limit <= 3)):
            raise ValueError("invalid weather configuration")
        self.mode = mode
        self.observer = observe
        self.fixture = connect is not None
        self.limit = limit
        self.connect = connect or (lambda: weather_mcp.session(limit))
        self.client = None
        self.disabled = False
        self.busy = False
        self.stop_file = None
        self.intents = self.calls = self.external_calls = self.external_unknown = self.external_valid = 0

    @classmethod
    def fixed(cls, *, observe=None):
        return cls("fixed", observe=observe)

    @classmethod
    def live(cls, *, limit, connect=None, observe=None):
        return cls("open-meteo", limit=limit, connect=connect, observe=observe)

    @classmethod
    def configured(cls, config):
        mode = config.get("PW_V010_WEATHER", "off")
        limit = config.get("PW_V010_WEATHER_LIMIT")
        if mode == "open-meteo" and limit in {"1", "2", "3"}:
            weather = cls.live(limit=int(limit))
            if stop := config.get("PW_V010_WEATHER_STOP_FILE"):
                weather.stop_file = Path(stop)
            return weather
        if mode in {"off", "fixed"} and not limit:
            return cls(mode)
        raise ValueError("invalid weather mode or limit")

    @property
    def ready(self):
        if self.stop_file and self.stop_file.exists():
            self.disable()
        return not self.disabled and (self.mode == "fixed" or self.client is not None)

    def disable(self):
        self.disabled = True

    @asynccontextmanager
    async def started(self):
        async with AsyncExitStack() as stack:
            if self.mode == "open-meteo":
                try:
                    async with asyncio.timeout(6):
                        client = await stack.enter_async_context(self.connect())
                        if await weather_mcp.approved(client):
                            self.client = client
                except Exception:
                    self.client = None
                self.observe("approved" if self.ready else "unavailable", tool=TOOL)
            try:
                yield
            finally:
                self.client = None

    def observe(self, status, **fields):
        if self.observer:
            self.observer(dict(mode="fixture" if self.fixture else self.mode, status=status,
                               intents=self.intents, calls=self.calls, external_calls=self.external_calls,
                               external_unknown=self.external_unknown, external_valid=self.external_valid, **fields))

    async def request(self, args):
        self.calls += 1
        if self.mode == "fixed":
            return dict(args, source=FIXED, unit="°C", minimum=18, maximum=26)
        # A lost MCP reply cannot prove whether the supplier request was dispatched.
        if not self.fixture:
            self.external_unknown += 1
        result = await self.client.call_tool(TOOL, dict(args))
        if not self.fixture:
            meta = result.meta
            if (not meta or set(meta) != {"supplier_get"} or type(meta["supplier_get"]) is not bool
                    or result.model_extra):
                return None
            self.external_unknown -= 1
            self.external_calls += int(meta["supplier_get"])
            if not meta["supplier_get"]:
                return None
        elif result.meta:
            return None
        if result.isError and len(result.content) == 1:
            code = getattr(result.content[0], "text", "")
            if code in {"timeout", "connection", "invalid_forecast", "http_400", "http_403", "http_429",
                        "http_500", "http_502", "http_503", "http_504"}:
                self.observe(code, **args)
        if not result.isError and not result.content and not result.model_extra:
            return result.structuredContent

    async def lookup(self, programs, fields, at, deadline):
        self.intents += 1
        city = fields.get("city")
        if city not in CITIES or not fields.get("day"):
            self.observe("clarify")
            return Section("clarify", "请明确天气查询的城市（北京或上海）和日期。")
        today = datetime.now(LOCAL) if self.mode == "open-meteo" else datetime.fromtimestamp(at, LOCAL)
        day = forecast_day(fields["day"], today.date())
        if day is None:
            self.observe("out_of_range")
            return Section("unverified", "天气日期无效或超出预报范围，请选择今天起七天内的日期。")
        if self.mode == "off":
            self.observe("off")
            return Section("unverified", "天气查询未开启，暂时无法核验。")
        args = dict(city_code=CITIES[city], date=day.isoformat())
        until = min(deadline, monotonic() + 3)
        if not self.ready or until <= monotonic():
            self.observe("disabled" if not self.ready else "expired", **args)
            return UNKNOWN
        try:
            async with asyncio.timeout(until - monotonic()) as timer:
                _, count = await asyncio.to_thread(programs.city_venues, city=city)
                if not count or not self.ready or monotonic() >= until:
                    return UNKNOWN
                if self.mode != "fixed" and (self.calls >= self.limit or self.busy):
                    self.observe("limited", **args)
                    return UNKNOWN
                self.busy = True
                try:
                    data = await self.request(args)
                finally:
                    self.busy = False
            if timer.expired() or monotonic() >= until or not self.ready:
                raise TimeoutError
            source = FIXED if self.mode == "fixed" else PROVIDER
            low, high = temperatures(data, args, source)
            if self.mode == "open-meteo" and not self.fixture:
                self.external_valid += 1
            line = f"{city} {day} 全天气温 {low:g}～{high:g} ℃（来源：{source}）。"
            self.observe("completed", source=source, minimum=low, maximum=high, unit="°C", **args)
            if self.mode == "open-meteo" and not self.fixture:
                self.disable()
            return Section("completed", line, (f"weather:{source}:{day}",))
        except Exception:
            self.observe("unverified", **args)
            return UNKNOWN
