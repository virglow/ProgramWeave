"""Local Beta input gate. Only reconstructible public text can leave the process."""
from dataclasses import dataclass, field
import re

from core.entity_extractor import extract_entities
from core.intent_rules import analyze
from core.intent_schema import IntentContext, TicketIntent as I, TicketIntentResult


# Each question owns its explicit read purposes. Tool grants may be broader
# (e.g. checking payment as a prerequisite), but cannot create new questions.
PURPOSES_BY_GOAL = {
    I.ORDER_QUERY: ("order",),
    I.PAYMENT_STATUS: ("payment", "amount"),
    I.ISSUANCE_STATUS: ("issuance",),
    I.REFUND_STATUS: ("refund", "settlement"),
    I.REFUND_CHECK: ("scope",),
}
BILLING_PURPOSES = {**PURPOSES_BY_GOAL, I.ORDER_QUERY: ("order", "quantity", "session", "order_status"),
                    I.REFUND_CHECK: ("scope", "remaining", "tickets"),
                    I.REFUND_STATUS: ("refund", "application", "settlement",
                                      "credit_amount", "credit_time", "credit_detail")}
READ_PURPOSE = {"session": "order", "order_status": "order", "credit_amount": "settlement",
                "credit_time": "settlement", "credit_detail": "settlement"}


def read_purpose(question):
    return READ_PURPOSE.get(question, question)


GOAL_BY_PURPOSE = {purpose: goal.value for goal, uses in BILLING_PURPOSES.items() for purpose in uses}


@dataclass(frozen=True)
class Prepared:
    clue: str
    number: str | None = field(default=None, repr=False)

    public: bool = False

    async def identify(self, recognizer, *, scope, emit, candidates=()):
        if self.public and scope and recognizer:
            emit("public")
            context = IntentContext(user_id=scope, conv_id=scope, state_version="beta.1:" + scope,
                                    candidate_ids=tuple(candidates))
            return await recognizer.recognize(self.clue, context=context)
        emit("local")
        entities = extract_entities(self.clue)
        pred = analyze(self.clue, entities, IntentContext()).primary
        return TicketIntentResult(pred.intent, "local", pred.score, pred.score, entities,
                                  {"pattern": pred.score}, {"pattern": pred.intent}, "offline")


_NUMBER = re.compile(r"订单(?:编号|号)?[：: \t]*([A-Za-z0-9_-]{1,64})(?=$|[\s，。！？,?]|的|扣款|退款|出票|支付|实付|付款)")
AFTERCARE_NUMBER = re.compile(
    r"\s*(?:订单(?:编号|号)?[：: \t]*)?([0-9]{5,64})\s*(?:需要|也要)售后[。！!]?\s*"
)
# A short form needs an explicit query purpose or an order switch. Longer
# identifiers and non-numeric keys still work via the labelled form above.
_SHORT = re.compile(
    r"^\s*(?:(?:帮我|再)?查(?:一下)?|(?P<switch>换(?:成|到)?))\s*"
    r"(?P<number>[0-9]{5,64})\s*"
    r"(?=(?:的)?(?:最新)?(?:实付|付款|支付|扣款|退款|出票|场次|到账)"
    r"|(?(switch)(?:[，。！？,?]|$)|(?!)))"
)
_CLUES = ("订单", "支付页", "HTTP 500", "扣款", "支付", "退款", "出票", "实付", "转人工",
          "第二单", "出了没", "换一笔", "回到刚才", "500元档")


# Deliberately narrow grammar. Free text and all untrusted history stay offline.
_PUBLIC = re.compile(r"(?:请问)?(?:星河巡演)?(?:上海|北京|广州|深圳)?站?(?:[1-9]\d{1,3} *元档)?"
                     r"(?:有哪几场|什么时候开售|场馆在哪|怎么去场馆|退票规则是什么|支付页面报HTTP 500)[？?]?")


def prepare_input(message, *, protected=False, history=(), summary="", state=None):
    if not (protected or history or summary or state) and _PUBLIC.fullmatch(message.strip()):
        return Prepared(message.strip(), public=True)
    if aftercare := AFTERCARE_NUMBER.fullmatch(message):
        return Prepared("订单", aftercare[1])
    numbers = _NUMBER.findall(message)
    number = numbers[0] if len(numbers) == 1 and message.count("订单") == 1 else None
    clean = _NUMBER.sub("订单", message)
    if not numbers and "订单" not in message and (short := _SHORT.match(message)):
        number = short["number"]
        clean = "订单" + message[short.end():]
    clue = " ".join(word for word in _CLUES if word in clean)
    return Prepared(clue or "请澄清", number)


_VIEWS = {
    "program": {"program_id", "city", "session_id", "venue_name", "date"},
    "policy": {"program_id", "station_id", "session_id", "ticket_type", "quantity", "refund_scope"},
    "general": {"error_code", "error_scene", "reason_code"},
    "escalation": {"reported", "verified", "gap", "reason_code"},
}

# Only these public questions accept additional catalog filters. A private
# purpose or an anonymous order scope never broadens the legacy projection.
_PUBLIC_FILTERS = {
    "program": (I.SESSION_QUERY, I.VENUE_INFO, I.SALE_TIME, I.TICKET_PRICE, I.PROGRAM_SEARCH),
    "policy": (I.REFUND_RULE, I.REFUND_FEE_RULE, I.PURCHASE_RULE),
}


def view_for(role, *, facts, goal=None, purpose=None):
    """Only accept server-projected facts from the current authorized goal."""
    from tooling.ticket.private.policy import FIELDS, GOALS

    view = {}
    if role == "billing":
        if purpose not in GOALS.get(goal, ()):
            raise PermissionError
        keys = {key.split(".")[1] for key in FIELDS[purpose][1]}
        view.update(goal=goal, purpose=purpose)
    elif role in _VIEWS:
        keys = _VIEWS[role]
        if purpose is None and goal in _PUBLIC_FILTERS.get(role, ()):
            keys = keys | {"program_name", "city", "time_period", "relative_date"}
            if role == "program":
                keys = keys | {"price_fen"}
    else:
        raise PermissionError
    for key in keys.intersection(facts):
        value = facts[key]
        if type(value) not in (int, str):
            raise PermissionError
        view[key] = value
    return view


def deliver(recipients, role, **context):
    if role not in recipients:
        raise PermissionError
    return recipients[role](view_for(role, **context))
