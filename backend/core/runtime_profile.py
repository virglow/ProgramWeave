"""显式启用的本地 Alpha 环境。其他环境保持原配置。"""
import os
from urllib.parse import urlsplit

ALPHA = "alpha_offline"
REQUIRED = {
    "PW_ROUTING_MODE": "ticket",
    "PW_POLICY_RETRIEVAL": "active",
    "PW_POLICY_RANKING": "baseline",
    "INTENT_EMBEDDING_PROVIDER": "local",
    "INTENT_EMBEDDING_ENABLED": "true",
    "MCP_EXTERNAL_ENABLED": "false",
    "ANONYMIZED_TELEMETRY": "false",
    "PROMETHEUS_PORT": "0",
    "ECHOMIND_ENV": "development",
}
FORBIDDEN = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
             "SILICONFLOW_API_KEY", "ALERT_WEBHOOK_URL", "PW_POLICY_INDEX_PATH")


def alpha_offline():
    profile = os.getenv("PW_RUNTIME_PROFILE", "default")
    if profile not in ("default", ALPHA):
        raise ValueError("未知 PW_RUNTIME_PROFILE")
    return profile == ALPHA


def validate_runtime():
    if not alpha_offline():
        return
    bad = [key for key, value in REQUIRED.items() if os.getenv(key) != value]
    bad.extend(key for key in FORBIDDEN if os.getenv(key))
    redis = urlsplit(os.getenv("REDIS_URL", ""))
    if (not redis.password or redis.query or redis.fragment or
            (redis.scheme, redis.hostname, redis.port, redis.path) != ("redis", "redis", 6379, "/0")):
        bad.append("REDIS_URL")
    for key, value in {"CHROMA_HOST": "chromadb", "CHROMA_PORT": "8000",
                       "PW_ACCOUNT_DB": "/accounts/users.sqlite3",
                       "PW_CATALOG_DB": "/catalog/alpha.sqlite3"}.items():
        if os.getenv(key) != value:
            bad.append(key)
    if bad:
        raise ValueError("Alpha 离线配置冲突 " + ", ".join(bad))
