"""Additional local questions only for the real Billing adapter."""
from dataclasses import replace
import re

from core.intent_schema import TicketIntent as I
from core.entity_extractor import extract_entities
from core.private_state import RefundRequest


def refund_request(message):
    fields = extract_entities(message)
    if fields.get("refund_conflict"):
        return None
    count = fields.get("refund_quantity", [None])[0]
    scope = fields.get("refund_scope", [None])[0]
    if count or scope:
        return RefundRequest(count=count, scope=scope)


def normalize(message):
    # Keep both clauses. Only a single independent, explicit refund query can
    # use the short form after a public question.
    if re.fullmatch(r"[^0-9订单第？?，,。]+[？?，,。]\s*再查[0-9]{5,64}的?退款(?:进度)?[？?。]?", message):
        message = message.replace("再查", "再查订单", 1)
    message = re.sub(r"^\s*(?:查)?(?:订单)?([0-9]{5,64})(?=还?剩(?:几|多少)张)", r"订单\1的", message)
    return re.sub(r"(订单[0-9]{5,64})(?=买了)", r"\1的", message)


def questions(message, facts, state, number, *, confirm=False):
    # Restricted actions are removed by identify. Only normalize independently
    # recognized read goals, never infer a query from the refusal itself.
    denied = "denial" in facts.acts
    if denied and not (facts.purposes or facts.requested):
        return facts
    if facts.restrictions and not (facts.purposes or facts.requested):
        return facts
    uses = list(facts.purposes)
    continuing = (confirm and message == "确认继续核对" and state.bound
                  and state.pending_questions == ("tickets",))
    if "quantity" in facts.requested or (not denied and "order" in uses and re.search("买了(?:几|多少)张", message)):
        uses.append("quantity")
    remaining = re.search(r"还?剩(?:几|多少)张", message) and "quantity" in uses
    again = re.fullmatch(r"(?:再查(?:一下|一次)[，, ]*)?退一张呢[？?]?", message)
    if again and not (state.bound and "tickets" in state.questions):
        return replace(facts, goals=(), requested=("tickets",), purposes=(),
                       order=replace(facts.order, purposes=(), followup=False))
    if remaining:
        if not re.search(r"买了(?:几|多少)张", message):
            uses.remove("quantity")
        uses.append("remaining")
    if (continuing or remaining and not facts.restrictions and "退一张" in message or "tickets" in facts.requested
            or again and state.bound and "tickets" in state.questions):
        uses = [use for use in uses if use != "scope"] + ["tickets"]
    if remaining or "tickets" in uses:
        goals = [g for g in facts.goals if g not in (I.REFUND_RULE, I.REFUND_CHECK)
                 and (g != I.ORDER_QUERY or "order" in uses or "quantity" in uses)]
        facts = replace(facts, goals=(*goals, I.REFUND_CHECK))
    if "application" in facts.requested:
        uses.append("application")
    if "settlement" in uses:
        amount = re.search("到账(?:了)?(?:金额|多少)", message)
        timing = re.search("到账(?:金额和)?时间|何时到账|什么时候到账", message)
        if amount or timing:
            uses[uses.index("settlement")] = ("credit_detail" if amount and timing else
                                              "credit_amount" if amount else "credit_time")
    if "order" in uses and not re.search("详情|信息", message):
        session = "场次" in message
        status = bool(re.search(r"订单(?:号?[A-Za-z0-9_-]+)?的?状态", message))
        if session != status:
            uses[uses.index("order")] = "session" if session else "order_status"
    if uses == list(facts.purposes):
        return facts
    order = facts.order
    if "tickets" in uses:
        if continuing:
            order = replace(order, refund_request=state.refund_request)
        elif not facts.restrictions and not denied:
            order = replace(order, refund_request=refund_request(message))
    selected = replace(order.selection, purpose=uses[0])
    follow = not (selected.blocked or selected.positions or selected.only or number or order.switch
                  or selected.programs or selected.cities or selected.date_filter)
    order = replace(order, purposes=tuple(uses), selection=selected, followup=follow)
    return replace(facts, order=order, purposes=order.purposes)
