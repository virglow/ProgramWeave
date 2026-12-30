"""Dedicated stdio MCP service with no dynamic tools or access to ticket storage."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from math import isfinite
import sys

import httpx
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from tooling.ticket.weather_contract import SERVER, TOOL, PROVIDER, declaration, temperatures

server = Server(SERVER, version="1")
CENTRES = {"110000": (39.9042, 116.4074), "310000": (31.2304, 121.4737)}
URL = "https://api.open-meteo.com/v1/forecast"
LOW, HIGH = "temperature_2m_min", "temperature_2m_max"
ZONE = "Asia/Shanghai"


def checked_daily(doc, args, centre):
    allowed = {"latitude", "longitude", "timezone", "utc_offset_seconds", "timezone_abbreviation",
               "elevation", "generationtime_ms", "daily", "daily_units"}
    if type(doc) is not dict or doc.keys() - allowed:
        raise ValueError("unexpected forecast")
    for field, expected in zip(("latitude", "longitude"), centre):
        value = doc.get(field)
        if type(value) not in (int, float) or not isfinite(value) or abs(value - expected) > 0.25:
            raise ValueError("unexpected grid")
    daily = doc.get("daily")
    if (doc.get("timezone") != ZONE or doc.get("utc_offset_seconds") != 28800
            or doc.get("daily_units") != {"time": "iso8601", LOW: "°C", HIGH: "°C"}
            or type(daily) is not dict or set(daily) != {"time", LOW, HIGH}
            or daily["time"] != [args["date"]]
            or any(type(daily[k]) is not list or len(daily[k]) != 1 for k in (LOW, HIGH))):
        raise ValueError("unexpected daily values")
    data = dict(args, source=PROVIDER, unit="°C", minimum=daily[LOW][0], maximum=daily[HIGH][0])
    temperatures(data, args, PROVIDER)
    return data


async def forecast(args, *, transport=None, on_request=None):
    if (type(args) is not dict or set(args) != {"city_code", "date"}
            or type(args["city_code"]) is not str or args["city_code"] not in CENTRES
            or type(args["date"]) is not str):
        raise ValueError("invalid request")
    today = datetime.now(timezone(timedelta(hours=8))).date()
    day = date.fromisoformat(args["date"])
    if day.isoformat() != args["date"] or not 0 <= (day - today).days < 7:
        raise ValueError("invalid day")
    centre = CENTRES[args["city_code"]]
    params = dict(latitude=centre[0], longitude=centre[1], start_date=args["date"], end_date=args["date"],
                  daily=f"{LOW},{HIGH}", timezone=ZONE)
    async with asyncio.timeout(2.8):
        async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                     event_hooks={"request": [on_request]} if on_request else None,
                                     timeout=2.7, headers={"Accept-Encoding": "identity"}) as client:
            async with client.stream("GET", URL, params=params) as response:
                response.raise_for_status()
                body = bytearray()
                async for block in response.aiter_bytes(chunk_size=1024):
                    if len(body) + len(block) > 4096:
                        raise ValueError("oversized forecast")
                    body.extend(block)
    return checked_daily(json.loads(body), args, centre)


@server.list_tools()
async def public_tools():
    return [types.Tool(**declaration())]


async def main(limit):
    @server.call_tool()
    async def read(name, arguments):
        nonlocal limit
        receipt = {"supplier_get": False}

        async def dispatched(request):
            receipt["supplier_get"] = request.method == "GET" and request.url.host == "api.open-meteo.com"

        def failure(code):
            return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=code)],
                                        _meta=receipt)

        if name != TOOL or limit <= 0:
            return failure("unavailable")
        limit -= 1
        try:
            data = await forecast(arguments, on_request=dispatched)
        except httpx.HTTPStatusError as exc:
            return failure("http_" + str(exc.response.status_code))
        except (TimeoutError, httpx.TimeoutException):
            return failure("timeout")
        except httpx.HTTPError:
            return failure("connection")
        except Exception:
            return failure("invalid_forecast")
        limit = 0
        return types.CallToolResult(content=[], structuredContent=data, _meta=receipt)

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"1", "2", "3"}:
        raise SystemExit("explicit request limit required")
    asyncio.run(main(int(sys.argv[1])))
