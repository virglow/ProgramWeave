"""Local order clues. No original message, credentials or transaction facts leave this parser."""
from dataclasses import dataclass
from functools import lru_cache
import json
import re

from core.entity_extractor import extract_entities
from ticketing.seed import SEEDS


@lru_cache(maxsize=1)
def _known_programs():
    rows = json.loads((SEEDS / "programs.json").read_text(encoding="utf8"))
    return frozenset(row["name"] for row in rows)


_NUMBER_ONLY = re.compile(r"\s*(?:是|就查|查)?订单(?:编号|号)?[：: \t]*[A-Za-z0-9_-]{1,64}[\s，。！？,?]*")


def refers_to_display(text):
    return bool(_ORDINAL.search(text) or "就这单" in text or "就这笔" in text
                or _NUMBER_ONLY.fullmatch(text))


@dataclass(frozen=True)
class Selection:
    programs: tuple[str, ...]
    purpose: str | None
    positions: tuple[tuple[str, int], ...]
    only: bool
    blocked: bool
    cities: tuple[str, ...]
    sessions: bool
    station: bool
    date_filter: tuple[str, str] | None
    denied_position: int | None = None


def selection_clues(text, *, numbered=False):
    entities = extract_entities(text)
    purpose = None
    for words, field in ((("实付", "付了多少"), "amount"), (("退款",), "refund"),
                         (("出票",), "issuance"), (("付款", "支付", "扣款"), "payment"),
                         (("订单",), "order")):
        if any(word in text for word in words):
            purpose = field
            break
    if numbered and _NUMBER_ONLY.fullmatch(text):
        purpose = None
    mentions = list(_ORDINAL.finditer(text))
    blocked = any(w in text for w in ("模型", "代填", "猜测", "尾号", "验证码", "密码", "凭据",
                                      "下一页", "上一页", "跨页", "不要", "不看", "排除"))
    # A shortened alternative such as “第一还是第二单” is still a second position.
    blocked |= "第" in _ORDINAL.sub("", text)
    blocked |= bool(re.search(r"不是\s*就这[单笔]", text))
    if mentions:
        blocked |= bool(re.match(r"\s*(?:、|或|和|还是)\s*[0-9一二三四五六七八九十]",
                                 text[mentions[-1].end():]))
    # Malformed or competing identifiers must not turn into an unrestricted list.
    blocked |= bool(re.search(r"(?:Bearer\s|token[_=: ]|password|支付页|HTTP\s*\d+|\d+\s*元档)", text, re.I))
    if not numbered:
        blocked |= bool(re.search(r"订单(?:编?号|[：: \t]*[a-zA-Z0-9_*#-])", text))
    else:
        # The local input gate also recognizes an explicit shorthand query.
        blocked |= text.count("订单") > 1
        blocked |= bool(re.search(r"(?:或(?:者)?|和|及|还是|、|[,，/])\s*(?:订单号?)?[a-zA-Z0-9_-]+", text))
        blocked |= len(re.findall(r"[a-zA-Z0-9_-]{4,}", text)) != 1
    denied = None
    if mentions and mentions[0][2] in "笔单":
        first = mentions[0]
        if (text[:first.start()].rstrip().endswith("不是")
                or re.match(r"[，, ]*不对", text[first.end():])):
            denied = _position(first[1])
    if len(mentions) == 2:
        first, second = mentions
        gap = text[first.end():second.start()].strip(" ，,。")
        negated = text[:first.start()].rstrip().endswith("不是") and gap == "是"
        changed = re.fullmatch(r"不对[，, ]*(?:是|改成)?", gap)
        if (negated or changed) and first[2] in "笔单" and second[2] in "笔单":
            mentions = [second]
    if len(mentions) == 1:
        chosen = mentions[0]
        blocked |= text[:chosen.start()].rstrip().endswith("不是")
        blocked |= bool(re.match(r"[，, ]*(?:不对|不要|不行)", text[chosen.end():]))
    order_noun = "订单" in text
    session_noun = "场次" in text and not entities.get("date")
    if mentions:
        blocked |= (order_noun and session_noun or
                    any(m[2] == "场" and purpose is not None or m[2] in "单笔" and session_noun
                        for m in mentions))
        if purpose == "order" and order_noun:
            purpose = None  # A type qualifier alone does not change the pending question.
    generic = "单" if order_noun or purpose else "场" if session_noun else "个"
    positions = tuple((generic if m[2] == "个" else m[2], _position(m[1])) for m in mentions)
    blocked |= any(w in text for w in ("上一份", "上一页", "之前列表", "旧列表", "上次列表"))
    blocked |= any(entities.get(key) for key in ("invalid_date", "relative_date", "month_day"))
    dated = None
    dates = entities.get("date", ())
    if dates:
        ordered = "下单" in text or "创建" in text
        session = "场次" in text or "演出" in text
        if len(dates) != 1 or session == ordered:
            blocked = True
        else:
            dated = ("ordered_date" if ordered else "session_date", dates[0])
    programs = tuple(entities.get("program_name", ()))
    if not set(programs) <= _known_programs():
        programs, blocked = (), True
    return Selection(programs, purpose, positions,
                     "就这单" in text or "就这笔" in text, blocked,
                     tuple(entities.get("city", ())), "有哪几场" in text,
                     "站" in text, dated, denied)


_ORDINAL = re.compile(r"第\s*([-+]?\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)\s*([单笔场个项站档])")


def _position(value):
    return {"一":1, "二":2, "两":2, "三":3, "四":4, "五":5}.get(
        value, int(value) if value.isdecimal() and len(value) <= 2 else 0)


@dataclass(frozen=True)
class Decision:
    action: str
    position: int | None = None


def decide_selection(clues, state, *, now, numbered=False, admitted=None):
    state = state.effective(now)
    page = state.page
    if clues.blocked:
        return Decision("ask")
    if clues.positions or clues.only:
        if numbered or len(clues.positions) + int(clues.only) != 1:
            return Decision("ask")
        kind, index = ("单", 1) if clues.only else clues.positions[0]
        if kind not in ("单", "笔", "个", "场") or type(index) is not int or index < 1:
            return Decision("ask")
        if admitted is not None:
            current = state.display_sources()
            relevant = (0, 1) if kind == "个" else ((1,) if kind == "场" else (0,))
            if any(current[i] != admitted[i] for i in relevant):
                return Decision("ask" if any(current) else "relocate")
        public = state.public_page
        if kind == "个" and page and public:
            return Decision("ambiguous")
        if kind == "场" or kind == "个" and public:
            if not public or public.kind != "session" or index > len(public.ordered_ids):
                return Decision("ask")
            return Decision("session", index)
        if not page:
            return Decision("relocate")
        if clues.only and len(page.order) != 1:
            return Decision("ask")
        if index > len(page.order):
            return Decision("ask")
        return Decision("select", index)
    if clues.sessions and not numbered and not clues.purpose:
        return Decision("sessions")
    if numbered:
        return Decision("number")
    return Decision("list" if clues.purpose else "ask")
