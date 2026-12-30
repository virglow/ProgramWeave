"""Closed grammar for a public weather clause. No order, session or prior city."""
from datetime import date, timedelta
import re


CITIES = {"北京": "110000", "上海": "310000"}
_DAY = r"今天|明天|后天|昨天|[0-9]{4}-[0-9]{2}-[0-9]{2}|(?:[0-9]{4}年)?[0-9]{1,2}月[0-9]{1,2}[日号]"
_CITY = r"(?:北京|上海)市?"
_PROMPT = re.compile(r"(?:请问|请|帮我|我想|再|顺便|另外)*(?:查(?:询|一下)?|看(?:看|一下)?)?")


def fields_for_weather(clause):
    text = _PROMPT.sub("", re.sub(r"\s+", "", clause), count=1)
    if not re.search(r"天气|气温", text) or re.search(r"别|不要|不查|不用|无需|不看|如果|假设|听说", text):
        return None
    match = re.fullmatch(r"(.*?)(?:的)?(?:天气(?:预报)?|气温)(?:怎么样|如何|是多少|多少度|呢|吗)?", text)
    if not match:
        return None
    subject = match[1]
    pair = re.fullmatch(rf"({_CITY})({_DAY})", subject)
    if pair:
        city, day = pair.groups()
    elif pair := re.fullmatch(rf"({_DAY})({_CITY})", subject):
        day, city = pair.groups()
    elif re.search(r"退款|支付|出票|实付|投诉|转人工|场馆|场次|取消", subject):
        return None
    else:
        # A missing, unsupported or implicit location never borrows order context.
        return ()
    return (("city", city.removesuffix("市")), ("day", day))


def forecast_day(text, today):
    if text in ("今天", "明天", "后天"):
        return today + timedelta(days=("今天", "明天", "后天").index(text))
    try:
        if "-" in text:
            value = date.fromisoformat(text)
        else:
            parts = list(map(int, re.findall("[0-9]+", text)))
            year, month, day = parts if len(parts) == 3 else [today.year, *parts]
            value = date(year, month, day)
            if len(parts) == 2 and month == 1 and today.month == 12:
                value = value.replace(year=year + 1)
    except ValueError:
        return None
    return value if 0 <= (value - today).days < 7 else None
