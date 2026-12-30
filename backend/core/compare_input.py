"""Locally scoped choices for two public alternatives. No chat text leaves this parser."""
import re
from datetime import date, timedelta

from pydantic import BaseModel, ConfigDict, Field

from core.entity_extractor import _lexicon, _number


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    program: str = ""
    city: str = ""
    session_id: str = ""
    tier_id: str = ""
    day: str = ""
    price_fen: int | None = None
    quantity: int | None = Field(default=None, gt=0)
    budget_fen: int | None = Field(default=None, ge=0)
    invalid_budget: bool = False
    needs_quantity: bool = False
    entry: bool = False
    price_requested: bool = True


class Comparison(BaseModel):
    """Public criteria only. Re-read the catalog and rules on every edit."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    choices: tuple[Choice, Choice]
    shown_at: float

    def edit(self, message):
        text = re.sub(r"\s+", "", message).rstrip("。？?")
        budget = re.fullmatch(r"(?:预算)?(?:换成|改为|改成|改到|改)([0-9]{1,10}(?:\.[0-9]{1,2})?)元", text)
        if budget and ("预算" in text or all(c.budget_fen is not None for c in self.choices)):
            return tuple(c.model_copy(update=dict(budget_fen=money(budget[1]), invalid_budget=False))
                         for c in self.choices)
        change = re.fullmatch(r"(?:把)?(.+?)(?:换成|换到|改为|改成|改到|改问|改)(.+)", text)
        if not change:
            change = re.fullmatch(r"(两侧|两边|两场|两个方案)(?:都|均)?(.+元档)", text)
        if not change:
            return None
        label, value = change[1].removesuffix("站"), change[2]
        if label in {"两侧", "两边", "两场", "两个方案"}:
            indices = (0, 1)
        elif label in {"第一场", "前者", "方案一", "左侧", "第一种"}:
            indices = (0,)
        elif label in {"第二场", "后者", "方案二", "右侧", "第二种"}:
            indices = (1,)
        else:
            indices = tuple(i for i, c in enumerate(self.choices) if label in (c.city, c.program))
            if len(indices) != 1:
                return None
        choices = list(self.choices)
        for i in indices:
            c = choices[i]
            if tier := _PRICE.fullmatch(value):
                patch = dict(price_fen=money(tier[1]), tier_id="", price_requested=True)
            elif value in {"次日", "第二天", "后一天"} or _DATE.fullmatch(value):
                if match := _DATE.fullmatch(value):
                    day = day_text(match)
                else:
                    if len(c.day) != 10:
                        return None
                    try:
                        day = (date.fromisoformat(c.day) + timedelta(days=1)).isoformat()
                    except (ValueError, OverflowError):
                        return None
                patch = dict(day=day, session_id="", tier_id="")
            elif value.removesuffix("站") in _lexicon()["city"]:
                patch = dict(city=value.removesuffix("站"), session_id="", tier_id="", price_fen=None, day="")
            else:
                return None
            choices[i] = c.model_copy(update=patch)
        return tuple(choices)


_DATE = re.compile(r"(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})[日号]?")
_PRICE = re.compile(r"(?<![\d.+-])([0-9]{1,8}(?:\.[0-9]{1,2})?)元档")
_BUDGET = re.compile(r"预算(?:是|为|共|按|改成|改为|[:：])?([0-9]{1,10}(?:\.[0-9]{1,2})?)元")
_COUNT = re.compile(r"(?<![\d.+负零一二三四五六七八九十两-])(各(?:按|买|算)?|每场(?:按|买)?)?"
                    r"([一二三四五六七八九两]|[一二三四五六七八九]?十[一二三四五六七八九]?|[1-9][0-9]{0,3})张")


def money(value):
    yuan, _, fen = value.partition(".")
    return int(yuan) * 100 + int(fen.ljust(2, "0"))


def day_text(match):
    return (match[1] + "-" if match[1] else "") + f"{int(match[2]):02}-{int(match[3]):02}"


def terms(text, key):
    names = _lexicon()[key]
    pattern = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    # Keep an unmatched constraint without storing arbitrary user text in state.
    found = []
    for match in re.finditer(r"《([^《》]*)》|" + pattern, text):
        if match[1] is None:
            found.append((match.start(), names[match[0]]))
        elif key == "program_name":
            found.append((match.start(), names.get(match[1], "目录外项目")))
    if key == "city":
        for station in re.finditer(r"([\u4e00-\u9fff]{2})站(?!点)", text):
            if station[1] not in names and station[1] not in {"城市", "其他", "哪个", "一个", "第一", "第二"}:
                found.append((station.start(), "目录外站点"))
        # A city immediately qualifying a date may omit the station suffix.
        masked = text
        for title in sorted(_lexicon()["program_name"], key=len, reverse=True):
            masked = masked.replace(title, " " * len(title))
        for day in _DATE.finditer(masked):
            prefix = re.split(r"比较|对比|[和与，,、 ]", masked[:day.start()].rstrip("，,"))[-1]
            if (re.fullmatch(r"[\u4e00-\u9fff]{2,6}", prefix) and not prefix.endswith("站")
                    and prefix not in {"场次", "日期", "时间", "分别", "第一场", "第二场"}
                    and not any(city in prefix for city in names)):
                found.append((day.start() - len(prefix), "目录外站点"))
    return sorted(found)


def common_budget(text, anchors):
    match = _BUDGET.search(text)
    if not match or text.count("预算") != 1:
        return None
    if anchors[0][0] < match.start() < anchors[1][0]:
        return None
    clause = re.split(r"[，,。；;！!？?]", text[:match.start()])[-1]
    # 分别 may qualify ticket counts, not the budget that follows them.
    ownership = r"每张|人均|各自|分别|单张|第一|第二|左侧|右侧|前者|后者|方案[一二12]|单独|仅限"
    for context in (clause, text[match.end():]):
        if re.search(ownership, re.sub(r"分别(?=(?:按|买|算)?[一二两三四五六七八九十0-9]+张)", "", context)):
            return None
    if any(re.match("站?的?预算", text[i + len(city):]) for i, city in terms(text, "city")):
        return None
    if re.match(r"(?:或|到|至|[-~]|、|和)\d", text[match.end():]):
        return None
    return money(match[1])


def pair(text):
    text = re.sub(r"([SsTt][0-9]+)\s+(?=\d)", r"\1，", text)
    text = re.sub(r"\s+", "", text)
    if not re.search(r"比较|对比|元档|预算|入场条件", text):
        return None
    names = terms(text, "program_name")
    text = re.sub(r"《[^《》]*》", lambda m: " " * len(m[0]), text)
    cities = [(i, city) for i, city in terms(text, "city") if not re.match("站?的?预算", text[i + len(city):])]
    dates = [(m.start(), day_text(m)) for m in _DATE.finditer(text)]
    prices = [(m.start(), money(m[1])) for m in _PRICE.finditer(text)]
    counts = list(_COUNT.finditer(text))
    sessions = [(m.start(), m[0].upper()) for m in re.finditer(r"S[0-9]{3,8}(?![0-9])", text, re.I)]
    tiers = [(m.start(), m[0].upper()) for m in re.finditer(r"T[0-9]{3,8}(?![0-9])", text, re.I)]
    anchors = next((group for group in (sessions, names, cities, dates) if len(group) == 2), None)
    if not anchors or max(map(len, (names, cities, dates, prices, sessions, tiers))) > 2:
        # An explicit comparison with the wrong arity should never fall
        # through to an unrelated single-price lookup.
        if re.search(r"比较|对比", text) and (names or sessions or re.search(r"票价|票档|方案|入场", text)):
            return ()
        return None

    def value(group, side, default, *, shared=False):
        if len(group) == 2:
            return group[side][1]
        if group and (shared or int(group[0][0] >= anchors[1][0]) == side):
            return group[0][1]
        return default

    numbers = (None, None)
    if len(counts) == text.count("张"):
        if len(counts) == 1 and counts[0][1]:
            numbers = (_number(counts[0][2]),) * 2
        elif len(counts) == 2 and (counts[0].start() < anchors[1][0] < counts[1].start()
                                   or "分别" in text[:counts[0].start()]):
            numbers = tuple(_number(m[2]) for m in counts)
    entry = bool(re.search("入场|进场", text))
    price_requested = not entry or bool(prices or tiers or re.search("票价|价格|票档|张|预算", text))
    shared_price = len(prices) == 1 and not anchors[0][0] < prices[0][0] < anchors[1][0]
    budget = common_budget(text, anchors)
    return tuple(Choice(program=value(names, side, "", shared=True), city=value(cities, side, ""),
                        entry=entry, price_requested=price_requested,
                        quantity=numbers[side], budget_fen=budget,
                        invalid_budget="预算" in text and budget is None,
                        needs_quantity="张" in text and numbers[side] is None,
                        day=value(dates, side, ""), session_id=value(sessions, side, ""),
                        tier_id=value(tiers, side, ""), price_fen=value(prices, side, None, shared=shared_price))
                 for side in (0, 1))
