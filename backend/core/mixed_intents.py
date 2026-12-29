"""Local scope checks before dispatch. No model-supplied order references."""
from dataclasses import dataclass
import re

from core.entity_extractor import _lexicon, extract_entities
from core.intent_schema import TicketIntent as I
from core.private_binding import switches_order
from core.private_intents import _LABELLED, _RISK, identify, restricted_fields, ticket_followup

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
    goal: I
    fields: tuple
    index: int
    travel: bool = False


@dataclass(frozen=True)
class Plan:
    public: tuple[Question, ...]
    private: str
    position: int
    blocked: bool


def split(message):
    parts = re.split(r"[，,。；;！!？?\n]|(?<=出票)[和与](?=[\u4e00-\u9fff]+站)|(?<=地址)[和与](?=我的|我这单|查|订单|这单)", message)
    if len(parts) < 2 or re.search(r"先放|先不查|稍后再查", message):
        return None
    public, private = {}, []
    whole = identify(message)
    for i, part in enumerate(parts):
        part = part.strip()
        if not part:
            continue
        facts = identify(part)
        if "quantity" in whole.requested and ticket_followup(part):
            private.append((i, part))
            continue
        if (facts.goals in {(I.VENUE_INFO,), (I.REFUND_RULE,), (I.SESSION_QUERY,)} and not facts.restrictions
                and not re.search(r"订单|第|这单|那单|[0-9]", part) and not _RISK.search(part)):
            entities = extract_entities(part)
            fields = tuple((key, entities[key][0]) for key in ("city", "venue_name", "program_name")
                           if len(entities.get(key, ())) == 1)
            goal = facts.goals[0]
            if any(len(entities.get(k, ())) > 1 for k in ("city", "venue_name", "program_name")):
                fields = ()
            if any(value not in _lexicon()[key].values() for key, value in fields):
                fields = ()
            key = goal, fields
            prior = public.get(key)
            travel = bool(re.search("怎么走|怎么去|路线|交通", part))
            public[key] = Question(goal, fields, prior.index if prior else i, travel or bool(prior and prior.travel))
        else:
            private.append((i, part))
    if not public or not private:
        return None
    local = "，".join(text for _, text in private)
    if not _RISK.search(message) and not conflict(message, whole.order) and "订单" not in message:
        local = re.sub(r"(^|，)((?:再)?查)?([0-9]{5,64})(?=的?(?:退款|出票|实付|支付))",
                       r"\1\2订单\3", local)
    facts = identify(local)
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
    return Plan(tuple(public.values()), normalize_condition(local), private[0][0],
                bool(conflict(message, whole.order) or _RISK.search(message)))


def normalize_condition(message):
    if not _RISK.search(message) and re.fullmatch(
            r"(?:查|换成|改查)?订单[0-9]{5,64}(?:可以|能)(?:(?:整单|全部|全)?退|退[零一二两三四五六七八九十\d]+张)吗[？?。]?", message):
        return re.sub(r"(订单[0-9]+)", r"\1的", message)
    return message
