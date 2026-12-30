"""Loopback-only entry point for the v0.1.0 native ticket runtime."""
import os
import time
from datetime import datetime
from pathlib import Path

from api.beta import assemble_local
from api.beta_h11 import BetaH11
from core.ticket_profile import V010


def business_clock(config):
    """Only simulated business events may use a scenario time. Never shift login or Redis."""
    if "PW_V010_SIMULATION_AT" not in config:
        return time.time
    start = datetime.fromisoformat(config["PW_V010_SIMULATION_AT"])
    if start.utcoffset() is None:
        raise ValueError("scenario time requires an explicit UTC offset")
    offset = start.timestamp() - time.monotonic()
    return lambda: time.monotonic() + offset


def local_app(config, *, clock=None):
    if (config.get("PW_RUNTIME_PROFILE") != "v010" or config.get("PW_ROUTING_MODE") != "ticket"
            or config.get("PW_BETA_ENABLED") == "1"):
        raise ValueError("v010 ticket mode required")
    if config.get("MCP_EXTERNAL_ENABLED", "false").lower() != "false":
        raise ValueError("external tools unavailable in this build")
    if config.get("PW_POLICY_RETRIEVAL", "off") not in {"off", "active"}:
        raise ValueError("unknown policy mode")
    if config.get("PW_POLICY_RETRIEVAL") == "active":
        for name in ("PW_POLICY_INDEX_PATH", "PW_POLICY_MODEL_DIR"):
            if not config.get(name) or config[name] != os.getenv(name):
                raise ValueError("explicit local policy resources required")
    for name in ("PW_ACCOUNT_DB", "PW_CATALOG_DB", "PW_PRIVATE_DATA"):
        if not config.get(name) or not Path(config[name]).is_file():
            raise ValueError(f"missing {name}")
    if not config.get("PW_PRIVATE_DIR"):
        raise ValueError("missing PW_PRIVATE_DIR")
    port = int(config.get("PW_V010_REDIS_PORT", "0"))
    if not 1 <= port <= 65535 or port == int(config.get("PW_BETA_REDIS_PORT", "0")):
        raise ValueError("dedicated v010 Redis port required")
    key = bytes.fromhex(config.get("PW_V010_KEY", ""))
    if len(key) < 32:
        raise ValueError("v010 key required")
    if clock is not None and "PW_V010_SIMULATION_AT" in config:
        raise ValueError("choose one business clock")
    from application.weather import Weather
    return assemble_local(config, V010, key, port, weather=Weather.configured(config),
                          clock=business_clock(config) if clock is None else clock)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(local_app(os.environ), host="127.0.0.1", port=int(os.getenv("PW_V010_HTTP_PORT", "18100")),
                workers=1, access_log=False, http=BetaH11, ws="none")
