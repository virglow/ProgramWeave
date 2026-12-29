"""只提取本轮用户给出的线索。目录中的名字和别名不能证明项目或场次唯一。"""
import json
import re
from datetime import date
from decimal import Decimal
from functools import lru_cache

from core.technical import error_codes, technical_clues
from ticketing.seed import SEEDS


@lru_cache(maxsize=1)
def _lexicon():
    def read(name):
        return json.loads((SEEDS / f"{name}.json").read_text(encoding="utf-8"))

    programs = read("programs")
    return {
        "program_name": {alias: p["name"] for p in programs for alias in [p["name"], *p["aliases"]]},
        "artist": {p["artist"]: p["artist"] for p in programs},
        "program_type": {p["program_type"]: p["program_type"] for p in programs},
        "city": {s["city"]: s["city"] for s in read("stations")},
        "venue_name": {s["venue_name"]: s["venue_name"] for s in read("sessions")},
    }


_MONEY = re.compile(r"(?<![\d.])([￥¥]\s*)?(\d{1,16}(?:\.\d{1,2})?)(?![\d.])\s*(元|块|rmb|cny)?\s*(票?档)?", re.I)
_DATE = re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?!\d)日?")
_NUMBER = r"(?:\d{1,4}|[一二两三四五六七八九]?十[一二三四五六七八九]?|[零一二两三四五六七八九])"
_ORDER = re.compile(r"(?:订单号?|order(?:_id)?|#)\s*(?:是|为)?\s*[:：#]?\s*([A-Za-z0-9_-]{4,32})(?![A-Za-z0-9_-])", re.I)


def _number(value):
    if "十" in value:
        tens, units = value.split("十")
        return _number(tens or "一") * 10 + _number(units or "零")
    return int(value) if value.isdigit() else "零一二三四五六七八九十".index(value.replace("两", "二"))


def extract_entities(message: str) -> dict:
    entities = {}

    def add(key, value):
        values = entities.setdefault(key, [])
        if value not in values:
            values.append(value)

    # 书名号内的名称按完整标题核验，防止把《星河巡演外传》当作《星河巡演》。
    titles = list(re.finditer(r"《([^《》]{1,80})》", message))
    for key, names in _lexicon().items():
        for name in sorted(names, key=lambda n: message.find(n)):
            for occurrence in re.finditer(re.escape(name), message):
                if any(t.start() < occurrence.start() < t.end() for t in titles):
                    continue
                prefix = message[:occurrence.start()].rstrip()
                if prefix.endswith(("不是", "不要", "不看", "改成", "换成")):
                    add("corrected_fields", key)
                    entities.pop(key, None)
                    if not prefix.endswith(("改成", "换成")):
                        continue
                add(key, names[name])

    # 目录外的显式站点也必须保留，避免悄悄沿用上一站。
    for station in re.findall(r"([\u4e00-\u9fff]{2})站(?!点)", message):
        if station not in _lexicon()["city"] and station not in {"城市", "其他", "哪个", "一个", "第一", "第二"}:
            add("city", station)
    names = _lexicon()["program_name"]
    for title in titles:
        if message[:title.start()].rstrip().endswith(("不是", "不要", "不看")):
            add("corrected_fields", "program_name")
            continue
        add("program_name", names.get(title[1], title[1]))
    if "program_name" not in entities and "program_name" not in entities.get("corrected_fields", ()):
        for prefix in sorted({name[:2] for name in names if len(name) > 2}):
            if prefix in message and len({v for k, v in names.items() if k.startswith(prefix)}) > 1:
                add("program_name", prefix)
    for match in _ORDER.finditer(message):
        add("order_id", match[1])
    for match in re.finditer(rf"({_NUMBER})\s*张", message):
        if re.search(r"退(?:掉|了|其中|出)?\s*$", message[:match.start()]):
            add("refund_quantity", _number(match[1]))
        else:
            add("quantity", _number(match[1]))
    scopes = set()
    for hit in re.finditer(r"(?:整单|全部|部分)(?:还?能|能否|能不能|是否可以|可以|支持|允许)?退|全退|都退|只退|退其中|单独退", message):
        prefix = message[:hit.start()].rstrip()
        if re.search(r"(?:不是|不要|不问|不是问|不是要)$", prefix):
            add("corrected_fields", "refund_scope")
            continue
        if prefix.endswith(("改成", "换成", "更正为")):
            scopes.clear()
        scopes.add("full" if hit[0].startswith(("整单", "全部", "全退", "都退")) else "partial")
    short = re.fullmatch(r"(?:那|改成|换成|是)?(整单|全部|部分)(?:呢|的)?[。！？!?]*", message.strip())
    if short:
        scopes.add("partial" if short[1] == "部分" else "full")
    total, count = entities.get("quantity", []), entities.get("refund_quantity", [])
    if len(total) == len(count) == 1 and 0 < count[0] <= total[0]:
        scopes.add("partial" if count[0] < total[0] else "full")
    if (len(scopes) > 1 or len(count) > 1 or len(total) > 1 or 0 in total + count
            or (not scopes and "refund_scope" in entities.get("corrected_fields", ()))
            or (count and total and count[0] > total[0])):
        add("refund_conflict", True)
    elif scopes:
        add("refund_scope", scopes.pop())

    for match in _DATE.finditer(message):
        prefix = message[:match.start()].rstrip()
        if prefix.endswith(("不是", "不要", "改成", "换成")):
            add("corrected_fields", "date")
            entities.pop("date", None)
            if prefix.endswith(("不是", "不要")):
                continue
        try:
            add("date", date(*map(int, match.groups())).isoformat())
        except ValueError:
            add("invalid_date", match[0])
    for match in re.finditer(r"(?<![\d年])(\d{1,2})月(\d{1,2})(?:日|号)?(?!\d)", message):
        try:
            day = date(2000, *map(int, match.groups())).strftime("%m-%d")
        except ValueError:
            add("invalid_date", match[0])
            continue
        if message[:match.start()].rstrip().endswith(("不是", "不要")):
            add("corrected_fields", "month_day")
        else:
            add("month_day", day)
    for token in re.findall(r"今天|明天|后天|昨天|(?:本|下|这)?周[一二三四五六日天末]|[本下这]周", message):
        add("relative_date", token)
    for period in re.findall(r"早场|午场|晚场|上午|下午|晚上", message):
        add("time_period", period)
    for match in re.finditer(rf"第\s*({_NUMBER})\s*(场|个|笔|项|站|档)", message):
        kind = {"场": "session", "笔": "order", "站": "station", "档": "tier"}.get(match[2], "candidate")
        if message[:match.start()].rstrip().endswith(("不是", "不要", "不看")):
            add("corrected_fields", "candidate_index")
            add("rejected_type", kind)
            continue
        add("candidate_index", _number(match[1]))
        add("reference_type", kind)
    for match in re.finditer(r"([上下])一场", message):
        add("candidate_offset", -1 if match[1] == "上" else 1)
        add("reference_type", "session")
    if re.search(r"(?<!是否)(?<!有没有)(?:(?:已经|已|被)扣(?:了)?款|扣款成功|扣款了)(?!了?[吗么？?])", message):
        add("reported_payment", "charged")
    if re.search(r"(?:没|没有|未)出票", message):
        add("reported_issuance", "not_issued")

    for match in _MONEY.finditer(message):
        symbol, amount, unit, tier = match.groups()
        prefix = message[max(0, match.start() - 10):match.start()].rstrip()
        if re.search(r"预算(?:是|为|共|不超过)?$", prefix):
            key = "budget_fen"
        elif tier or re.search(r"(?:票价|票面价|每张|单价)(?:是|为)?$", prefix):
            key = "price_fen"
        elif symbol or unit or prefix.endswith(("支付", "付款", "金额", "扣款")):
            key = "amount_fen"
        else:
            continue
        if prefix.endswith(("不是", "不要", "改成", "换成")):
            add("corrected_fields", key)
            entities.pop(key, None)
            entities.pop("tier_name", None)
            if prefix.endswith(("不是", "不要")):
                continue
        add(key, int(Decimal(amount) * 100))
        if tier:
            add("tier_name", f"{amount}元档")
    for code in error_codes(message):
        add("error_code", code)
    for clue in technical_clues(message):
        if clue.scene:
            add("error_scene", clue.scene)
    return entities


def add_grounded_entities(entities, message, suggestions):
    """模型补充未入词典的原文片段。金额、ID、状态等结构化值不从模型复制。"""
    for key in ("program_name", "artist", "program_type", "city", "venue_name", "time_period"):
        if key in entities or key in entities.get("corrected_fields", []):
            continue
        values = suggestions.get(key)
        if not isinstance(values, list):
            continue
        for value in values[:5]:
            if not isinstance(value, str) or not 1 < len(value) <= 60 or value not in message:
                continue
            if re.search(r"(?:不要|不是|不查|不看)\s*$", message[:message.index(value)]):
                continue
            if value not in entities.setdefault(key, []):
                entities[key].append(value)
