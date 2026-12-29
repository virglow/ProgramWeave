"""Opaque, purpose-bound storage for the opt-in Beta turn path."""
import hmac
import json


class Stop(Exception):
    """Safe transport decision. Never include rejected data or an underlying exception."""
    def __init__(self, status=409, code="request_conflict"):
        super().__init__(code)
        self.status, self.error_code = status, code
        self.retryable = status == 503


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))


class Keys:
    def __init__(self, active, secrets):
        if not active or active not in secrets or any(type(k) is not bytes or len(k) < 32 for k in secrets.values()):
            raise ValueError("missing private turn key")
        self.active, self._secrets = active, dict(secrets)

    def _tag(self, kid, purpose, value):
        key = self._secrets.get(kid)
        if not key:
            raise Stop()
        return hmac.digest(key, encode([kid, purpose, value]).encode(), "sha256").hex()

    def fingerprint(self, scope, request, message, version, mode):
        parts = (scope, request, message, version, mode)
        return [self.active, self._tag(self.active, "input", parts)]

    def match(self, receipt, *parts):
        try:
            kid, tag = receipt["mark"]
            if hmac.compare_digest(tag, self._tag(kid, "input", parts)):
                return
        except (KeyError, TypeError, ValueError):
            pass
        raise Stop()

    def seal(self, purpose, value):
        return encode(dict(kid=self.active, value=value, mac=self._tag(self.active, purpose, value)))

    def open(self, purpose, raw):
        try:
            doc = json.loads(raw)
            if (set(doc) == {"kid", "value", "mac"} and isinstance(doc["value"], dict)
                    and hmac.compare_digest(doc["mac"], self._tag(doc["kid"], purpose, doc["value"]))):
                return doc["value"]
        except (TypeError, KeyError, ValueError, RecursionError):
            pass
        raise Stop()
