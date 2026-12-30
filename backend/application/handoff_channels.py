"""Select only from an injected, local, owner-approved registry."""
from dataclasses import asdict, dataclass
from math import isfinite
import re


@dataclass(frozen=True)
class Channel:
    source: str
    revision: str
    scope: str
    since: float
    until: float
    text: str
    approved: bool
    demo: bool


def select(source, now, station=None):
    rows = source()
    if type(rows) not in (list, tuple):
        return None
    active = []
    for item in rows:
        if (type(item) is not Channel or item.source != "owner"
                or type(item.approved) is not bool or type(item.demo) is not bool
                or not all(type(t) in (float, int) and isfinite(t) for t in (item.since, item.until))
                or item.since >= item.until
                or not all(type(s) is str for s in (item.text, item.revision, item.scope))
                or not re.fullmatch(r"[\w.-]{1,64}", item.revision)
                or not re.fullmatch(r"\*|ST[0-9]+", item.scope)
                or not re.fullmatch(r"[\u4e00-\u9fff]{1,32}(?:客服|服务入口)", item.text)):
            return None
        if item.approved and item.since <= now < item.until and item.scope in ("*", station):
            active.append(item)
    return asdict(active[0]) if len(active) == 1 else None


def choose(receipt, source, now, station):
    if not receipt.get("handoff_trigger") and not any(
            receipt.get("goal_status", {}).get(g) == "completed" for g in ("human_handoff", "complaint")):
        return
    try:
        channel = select(source, now, station)
    except Exception:
        channel = None
    if channel:
        receipt["channel"] = channel
        if station:
            receipt["channel_station"] = station


def recheck(receipt, source, now):
    from application.private_receipt import Stop
    try:
        current = select(source, now, receipt.get("channel_station"))
    except Exception:
        raise Stop(503, "verification_unavailable") from None
    if current != receipt["channel"]:
        raise Stop(409, "answer_unavailable")
