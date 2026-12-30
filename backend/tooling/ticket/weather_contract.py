"""The sole approved MCP declaration shared by the local server and ticket client."""
from core.weather_input import CITIES

SERVER = "programweave-weather"
TOOL = "city_daily_weather"
PROVIDER = "Open-Meteo"


def declaration():
    inputs = {"city_code": {"type": "string", "enum": list(CITIES.values())},
              "date": {"type": "string", "format": "date", "maxLength": 10}}
    outputs = {**inputs, "source": {"const": PROVIDER}, "unit": {"const": "°C"},
               "minimum": {"type": "number"}, "maximum": {"type": "number"}}

    def schema(fields):
        return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)

    return dict(name=TOOL, description="Read public daily temperatures for an allowed city.",
                inputSchema=schema(inputs), outputSchema=schema(outputs),
                annotations=dict(readOnlyHint=True, destructiveHint=False,
                                 idempotentHint=True, openWorldHint=True))


def temperatures(data, args, source):
    """Only admit one matching day. Reject extra fields, non-finite numbers and inverted ranges."""
    if type(data) is not dict:
        raise ValueError("missing weather")
    low, high = data["minimum"], data["maximum"]
    if (data != dict(args, source=source, unit="°C", minimum=low, maximum=high)
            or type(low) not in (int, float) or type(high) not in (int, float)
            or not -90 <= low <= high <= 65 or low != round(low, 1) or high != round(high, 1)):
        raise ValueError("invalid weather")
    return low, high
