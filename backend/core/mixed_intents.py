"""Local scope checks before dispatch. No model-supplied order references."""
from dataclasses import dataclass, replace
from typing import Literal
import re

from core.entity_extractor import _lexicon, extract_entities
from core.compare_input import Choice, pair
from core.intent_schema import TicketIntent as I
from core.private_binding import switches_order
from core.private_intents import _LABELLED, _RISK, identify, restricted_fields, ticket_followup
from core.technical import join_scene_and_fault, technical_clues
from core.weather_input import fields_for_weather

_CURRENT_ORDER = re.compile(r"(?<!不是)(?:(?:这|那|该)(?:一?[单笔]|[个张]订单)|当前的?订单|本单)")
_CLAUSE = re.compile(r"[，,。；;！!？?\n]|以及|并且|顺便|另外|[和与]")


def _current_reference(message, order):
    for clause in _CLAUSE.split(message):
        # Rejecting the current order before choosing another is not a read of it.
        if (order.switch or order.correction) and re.fullmatch(rf"\s*{_CURRENT_ORDER.pattern}\s*不对\s*", clause):
            continue
        if _CURRENT_ORDER.search(clause):
            return True
    return False


def conflicting_position(message, order, state):
    """An ordinal cannot redirect a second question about the bound order."""
    positions = order.selection.positions
    if not positions or not _current_reference(message, order):
        return False
    if len(positions) != 1:
        return True
    kind, position = positions[0]
    if kind == "场":
        return False
    page = state.page
    return not (page and 1 <= position <= len(page.order)
                and state.bound == page.order[position - 1])


def conflict(message, order):
    numbers = _LABELLED.findall(message)
    short = re.findall(r"(?<![A-Za-z0-9_-])\d{5,}(?![A-Za-z0-9_-])", _LABELLED.sub("", message))
    count = len(numbers) + len(short)
    selection = order.selection
    if count > 1 or len(selection.positions) > 1:
        return True
    if not count:
        return False
    # A reference after an explicit switch can denote the new order. An earlier
    # question about the current order may not be transferred to that number.
    prefix, suffix = re.split(_LABELLED.pattern + r"|(?<![A-Za-z0-9_-])\d{5,}(?![A-Za-z0-9_-])", message, 1)
    switched_to_number = order.switch and not switches_order(suffix)
    return bool(selection.positions or selection.only
                or _current_reference(prefix if switched_to_number else message, order))


@dataclass(frozen=True)
class Question:
    goal: I | Literal["weather"]
    fields: tuple
    index: int
    travel: bool = False
    occurrences: tuple[int, ...] = ()
    text: str = ""
    choice: Choice | None = None

    @property
    def code(self):
        if self.goal == "weather":
            return "weather"
        return dict(self.fields).get("restriction", "inventory") if self.goal == I.SERVICE_GUIDE else self.goal.value


@dataclass(frozen=True)
class Plan:
    public: tuple[Question, ...]
    private: str
    position: int
    blocked: bool
    positions: tuple[tuple[str, int], ...] = ()


def _public_fields(part):
    entities = extract_entities(part)
    fields = []
    for key in ("city", "venue_name", "program_name"):
        values = entities.get(key, ())
        if len(values) > 1 or values and values[0] not in _lexicon()[key].values():
            return ()
        if values:
            fields.append((key, values[0]))
    return tuple(fields)


def _additional(part, previous, index):
    """Reconstruct only catalog names, a bounded tier and fixed help phrases."""
    if _RISK.search(part) or re.search(
            r"订单|这单|那单|第|退|取消|代购|帮我买|出票|实付|扣款|查支付|支付状态|不查|别查|[0-9]{5}", part):
        return ()
    clue = next(technical_clues(part), None)
    if clue and (clue.code or clue.scene or clue.goal == I.TECHNICAL_LOGIN):
        symptom = "".join(clue.symptoms)
        if clue.goal == I.TECHNICAL_LOGIN:
            symptom = symptom or "登录失败"
        code = "HTTP " + clue.code if clue.code else ""
        label = clue.scene + symptom + code
        text = clue.scene + symptom + (("报" + code) if code else "") + "怎么办"
        return (Question(I(clue.goal), (("technical", label),), index, text=text),)
    inventory = re.search("库存|余票|还有票|有票吗|有无票|售罄|能买到", part)
    sale = re.search("开售|开票时间|开始售票", part)
    tier = re.search(r"(?<![0-9.])([1-9][0-9]{0,3})\s*元\s*档", part)
    price = re.search("票价|价格|多少钱|票档", part)
    if not (inventory or sale or tier or price):
        return ()
    fields = _public_fields(part)
    if not fields and re.fullmatch(r"(?:那|请问|还有|和|何时|什么时候|几号|几点|哪天|开售|开票时间|呢|吗|时间|是)+", part):
        fields = previous
    obj = dict(fields)
    prefix = obj.get("program_name", "") + (obj["city"] + "站" if "city" in obj else "")
    targets = []
    if tier:
        fields_tier = (*fields, ("tier", tier[1] + "元档"))
    else:
        fields_tier = fields
    if inventory:
        targets.append((inventory.start(), I.SERVICE_GUIDE, fields_tier, ""))
    if sale:
        targets.append((sale.start(), I.SALE_TIME, fields, prefix + "什么时候开售"))
    if price or tier and not (inventory or sale):
        text = prefix + (tier[1] + "元档" if tier else "") + "票价"
        targets.append(((price or tier).start(), I.TICKET_PRICE, fields_tier, text))
    return tuple(Question(goal, fields, index + j, text=text)
                 for j, (_, goal, fields, text) in enumerate(sorted(targets)))


def _clauses(parts):
    """Split explicit joins, never infer a second order from an untyped ordinal."""
    for part in parts:
        for text in re.split(r"(?<=天气)[和与](?=我的|查|订单|退款|场次|星河)"
                             r"|(?<=进度)[和与](?=(?:北京|上海).{0,14}(?:天气|气温))"
                             r"|(?<=进度)[和与](?=[\u4e00-\u9fff]+站)|(?<=地址)[和与](?=退款|支付|出票|第)"
                             r"|(?<=[场单笔])[和与](?=第)|(?<=地址)[和与](?=[\u4e00-\u9fff]+站)", part):
            pair = re.fullmatch(r"([\u4e00-\u9fff]+站)[和与]([\u4e00-\u9fff]+站)(场馆地址|场馆在哪|地址)", text.strip())
            if pair and all("city" in dict(_public_fields(s)) for s in pair.groups()[:2]):
                yield pair[1] + pair[3]
                yield pair[2] + pair[3]
            else:
                yield text


def comparison_plan(choices, *, order=("compare",), private=""):
    questions = []
    independent = {}
    position = index = 0
    for target in order:
        if target == "compare":
            if not choices:
                questions.append(Question(I.PROGRAM_COMPARE, (), index, occurrences=(index,)))
                index += 1
            for choice in choices:
                questions.append(Question(I.PROGRAM_COMPARE, (), index, occurrences=(index,), choice=choice))
                index += 1
        elif isinstance(target, Question):
            if target in independent:
                slot = independent[target]
                prior = questions[slot]
                questions[slot] = replace(prior, occurrences=(*prior.occurrences, index))
            else:
                independent[target] = len(questions)
                questions.append(replace(target, index=index, occurrences=(index,)))
            index += 1
        elif target == "owned":
            position = index
            index += 1
        else:
            questions.append(Question(I.SERVICE_GUIDE, (("restriction", target),), index, occurrences=(index,)))
            index += 1
    ambiguous = bool(private and (conflict(private, identify(private).order) or _RISK.search(private)))
    return Plan(tuple(questions), normalize_condition(private), position, ambiguous)


_OWNED = re.compile(r"订单|[这那该本][单笔]|第[一二三四五六七八九十0-9]+[单笔]|退款|出票|实付|到账|支付|取消|我的售后|转人工|投诉")
_LIMITS = {
    "recommendation": r"推荐|最好的?|替我选|帮我选|哪[个场种]更好",
    "seat_selection": r"锁座|选座|座位|连坐|坐哪",
    "inventory": r"余票|库存|售罄|还有票|有票吗|是否有票|有无票|能买到",
    "purchase_execution": r"帮我买|替我买|代购|帮我抢|下单|锁票",
}


def _catalog_question(part, facts, index):
    if (facts.goals in {(I.VENUE_INFO,), (I.REFUND_RULE,), (I.SESSION_QUERY,)} and not facts.restrictions
            and not re.search(r"订单|第|这单|那单|[0-9]", part) and not _RISK.search(part)):
        travel = bool(re.search("怎么走|怎么去|路线|交通", part))
        return Question(facts.goals[0], _public_fields(part), index, travel)


def _comparison(message):
    if not re.search(r"比较|对比|元\s*档|预算|入场条件", message):
        return None
    public, private, order = [], [], []
    for part in re.split(r"[，,。；;！!？?\n]|顺便|另外|并且|以及|[和与](?=比较|对比|查|换一单|要求人工|出了没|(?:北京|上海|今天|明天|后天)[^，,和与]{0,12}(?:天气|气温))", message):
        if not part.strip():
            continue
        facts = identify(part.strip(), formal=True)
        if (_OWNED.search(part) or _RISK.search(part) or switches_order(part)
                or any(g in (I.HUMAN_HANDOFF, I.COMPLAINT) for g in facts.goals)
                or facts.purposes and not re.search(r"比较|对比|元\s*档|预算|入场条件", part)):
            private.append(part)
            if "owned" not in order:
                order.append("owned")
            continue
        if (weather := fields_for_weather(part)) is not None and not re.search(r"比较|对比", part):
            order.append(Question("weather", weather, 0))
            continue
        if not re.search(r"比较|对比|元\s*档|预算|入场条件|S[0-9]", part):
            question = _catalog_question(part, facts, 0)
            if question:
                order.append(question)
                continue
        public.append(part)
        # Preserve the location of each action, even inside a single clause.
        hits = [(m.start(), code) for code, pattern in _LIMITS.items() if (m := re.search(pattern, part))]
        if candidate := re.search(r"比较|对比|S[0-9]{3}|元\s*档|\d+\s*月", part):
            hits.append((candidate.start(), "compare"))
        for _, code in sorted(hits):
            if code not in order:
                order.append(code)
    choices = pair("，".join(public))
    if choices is not None:
        if "compare" not in order:
            order.append("compare")
        return comparison_plan(choices, order=order, private="，".join(private))
    return None


def split(message, *, formal=False):
    if formal:
        message = join_scene_and_fault(message)
        if plan := _comparison(message):
            return plan
    parts = re.split(r"[，,。；;！!？?\n]|(?<=出票)[和与](?=[\u4e00-\u9fff]+站)|(?<=地址)[和与](?=我的|我这单|查|订单|这单)", message)
    if (not formal and len(parts) < 2) or re.search(r"先放|先不查|稍后再查", message):
        return None
    public, private = {}, []
    positions = []
    whole = identify(message, formal=formal)
    previous = ()

    def collect(q):
        key = q.goal, q.fields
        prior = public.get(key)
        public[key] = replace(prior or q, travel=q.travel or bool(prior and prior.travel),
                              occurrences=(*(prior.occurrences if prior else ()), q.index))

    i = 0
    for part in _clauses(parts) if formal else parts:
        part = part.strip()
        if not part:
            continue
        if formal and (weather := fields_for_weather(part)) is not None:
            collect(Question("weather", weather, i))
            previous = ()
            i += 1
            continue
        if formal and (added := _additional(part, previous, i)):
            for q in added:
                collect(q)
            previous = tuple(pair for pair in added[-1].fields if pair[0] in {"city", "program_name"})
            i += len(added)
            continue
        previous = ()
        facts = identify(part, formal=formal)
        if formal and re.fullmatch(r"第[零一二两三四五六七八九十0-9]+场", part) and facts.order.selection.positions:
            ordinal = facts.order.selection.positions[0][1]
            collect(Question(I.SESSION_QUERY, (("position", ordinal),), i))
            i += 1
            continue
        if "quantity" in whole.requested and ticket_followup(part):
            private.append((i, part))
            i += 1
            continue
        if question := _catalog_question(part, facts, i):
            collect(question)
            previous = question.fields
        else:
            private.append((i, part))
            if formal:
                positions.extend((str(g), i) for g in (*facts.goals, *facts.restrictions))
        i += 1
    if not public:
        return None
    if not private:
        if not formal:
            return None
        # An explicit switch to a catalog venue may park a pending order.
        from core.private_pause import pause_clues
        if pause_clues(message, numbered=False).action in ("venue", "leave", "browse"):
            return None
        if len(public) > 1 or any(q.text or q.goal in (I.SERVICE_GUIDE, I.VENUE_INFO, "weather")
                                  or len(q.occurrences) > 1 for q in public.values()):
            return Plan(tuple(public.values()), "", i, False)
        return None
    local = "，".join(text for _, text in private)
    if not _RISK.search(message) and not conflict(message, whole.order) and "订单" not in message:
        local = re.sub(r"(^|，)((?:再)?查)?([0-9]{5,64})(?=的?(?:退款|出票|实付|支付))",
                       r"\1\2订单\3", local)
    facts = identify(local, formal=formal)
    # Let the existing pause grammar decide after removing independent public
    # questions. Do not turn an ambiguous pause command into a private read.
    resume = "resume" in facts.acts
    if not resume and re.search(r"暂存|回到|恢复", message):
        return None
    # A scope-free refund follow-up belongs to the ticket count question.
    # Only independent public questions can split a quantity-only read.
    independent_quantity = "quantity" in facts.requested and (I.REFUND_RULE, ()) not in public
    # Every admitted public question is independent of an explicit contact.
    contact = any(g in (I.HUMAN_HANDOFF, I.COMPLAINT) for g in facts.goals)
    if not (resume or facts.purposes or "application" in facts.requested
            or independent_quantity or contact or facts.restrictions
            or restricted_fields(local) or facts.order.selection.positions or _RISK.search(message)):
        return None
    has_session = any("position" in dict(q.fields) for q in public.values())
    ambiguous = conflict(local, facts.order) if has_session else conflict(message, whole.order)
    return Plan(tuple(public.values()), normalize_condition(local), private[0][0],
                bool(ambiguous or _RISK.search(message)), tuple(positions))


def normalize_condition(message):
    if not _RISK.search(message) and re.fullmatch(
            r"(?:查|换成|改查)?订单[0-9]{5,64}(?:可以|能)(?:(?:整单|全部|全)?退|退[零一二两三四五六七八九十\d]+张)吗[？?。]?", message):
        return re.sub(r"(订单[0-9]+)", r"\1的", message)
    return message
