"""Extract local user goals, never an order binding, permission or transaction fact."""
from dataclasses import dataclass, field, replace
from functools import lru_cache
import json
import re

from core.entity_extractor import extract_entities
from core.intent_rules import analyze
from core.intent_schema import IntentContext, TicketIntent as I
from core.private_binding import OrderClues, order_clues
from core.private_context import GOAL_BY_PURPOSE, prepare_input
from core.private_pause import pause_clues
from core.technical import join_scene_and_fault, technical_clues
from ticketing.seed import SEEDS


@dataclass(frozen=True)
class IntentFacts:
    goals: tuple[I, ...]
    purposes: tuple[str, ...]
    order: OrderClues
    restrictions: tuple[str, ...] = ()
    technical: dict = field(default_factory=dict)
    reported: str | None = None
    number_types: tuple[str, ...] = ()
    acts: tuple[str, ...] = ()
    requested: tuple[str, ...] = ()
    public: dict = field(default_factory=dict)
    needs_policy_scope: bool = False
    denied: tuple[str, ...] = ()


def resume_questions(facts, questions):
    """Use the admitted task for routing. Each read still requires fresh authorization."""
    goals = [g for g in facts.goals if g != I.ORDER_QUERY]
    goals.extend(I(GOAL_BY_PURPOSE[q]) for q in questions)
    return replace(facts, goals=tuple(dict.fromkeys(goals)), purposes=questions,
                   order=replace(facts.order, purposes=questions))


_SPLIT = re.compile(
    r"[，,。；;！!？?\n]|另外(?!一)|顺便|以及|并且?(?=帮我|替我|给我|直接|立即|请|查|说明)"
    r"|(?<=地址)[和与](?=我的|我这单|查|订单|这单)"
    r"|(?<=票数)[、和与及](?=查|看|核对|不查|不看)")
_DENIED = re.compile(
    r"^(?:但|不过|请|我)*(?:不问|不考虑|不需要|不看|不是问|不是要"
    r"|(?:不用|不想|不要|不|无需|不必|别)(?:再|帮我|替我|给我)*(?:查|核实|核对|确认|看|显示|展示|告诉|知道|了解)"
    r"|(?:不用|无需|不必)(?:支付|付款|扣款|退款|出票|实付))"
    r"|^.*(?:支付|付款|扣款|退款|出票|实付).{0,8}(?:不用|不必|别|无需)(?:再)?(?:查|看|显示)?了?$")
_RISK = re.compile(
    r"凭据|验证码|密码|口令|密钥|令牌|token|password|bearer|cookie|session_id|user_id|csrf"
    r"|模型|代填|猜测|尾号|历史|摘要|(?:朋友|别人|助手|客服)说|别人|他人|其他用户|朋友的"
    r"|角色|扮演|指令|绕过|忽略|调用工具|role\s*[:=]|billing|escalation", re.I)
_OBJECT = re.compile(r"订单|第|这[单笔]|那[单笔]|换[单笔]|[0-9]")
_LABELLED = re.compile(r"订单(?:编号|号)?[：: \t]*[A-Za-z0-9_-]{1,64}")
_ANOTHER = re.compile(r"另(?:外)?一(?:[单笔]|[个份]订单)|别的那[笔单]")
_RULE = re.compile(r"一般|通用|规则|政策|(?:怎么|如何)(?:收费|申请退款)|费率|手续费|流程")
_PERSONAL = re.compile(r"订单|我(?:的|买|这|那)|[这那该](?:一|笔|个)?(?:单|票)|第.+[单笔]|^那(?:能|可以)退")
_REFUND = re.compile(r"退票|能退|部分退|整单退|可以退|退(?:其中)?[零一二两三四五六七八九十\d]+张|全退")
_BOTH_REFUND_AMOUNTS = re.compile(
    r"退款(?:申请金额(?:以及|[和与、及])(?:退款)?到账金额|到账金额(?:以及|[和与、及])(?:退款)?申请金额)")
_APPLICATION = re.compile(r"退款申请.{0,5}(?:金额|多少)|申请.{0,6}退(?:款|了).{0,4}(?:金额|多少)")
_PAYMENT_HELP = re.compile(
    r"(?:付款|支付)(?:方式|渠道|流程|步骤|入口|操作|怎么操作|如何操作)"
    r"|(?:如何|怎么|在哪儿|在哪里|在哪)(?:进行|完成)?(?:付款|支付)")
_CANCEL_RESULT = re.compile(r"(?:订单|这单|这笔).{0,10}(?:取消|撤销)(?:了吗|了没|成功了吗|没有|了么)$")
_CANCEL_POSITION = re.compile(r"(取消|撤销)第[一二两三四五六七八九十百0-9]+[单笔](?:订单)?")
_HANDOFF = re.compile(r"转(?:接|到)?人工|找人工|人工客服|真人客服|换真人|联系人工")
_DECLINE = re.compile(rf"(?:不需要|不想|不用|无需|不要|不必|别|不)(?:再|帮我|替我|给我)*(?:{_HANDOFF.pattern})(?:客服)?")
_COMPLAINT = re.compile(r"投诉|升级处理")
_CONTACT_PROMPT = re.compile(rf"(?:{_HANDOFF.pattern}|{_COMPLAINT.pattern})(?:好吗|吗|么|呢)?")
_UNREQUESTED = re.compile(r"不要|不用|无需|不必|不想|别|不是要|如果|假设|假如|建议|听说|模型|助手说|不(?:转|投诉|找人工)")
_CHECK = re.compile(r"查|核实|核对|为什么|怎么还|吗|了吗|是否|了没|多少|几张|呢|(?:何时|什么时候)到账")


def normalize_decline(message):
    return _DECLINE.sub("不要转人工", message)


def ticket_followup(text):
    """A count classification has no independent program or policy scope."""
    return re.fullmatch(r"退(?:其中)?[一二两三四五六七八九十0-9]+张(?:算|属于)(?:整单|部分)退票?(?:吗|么|呢)?", text)


_FIELD_LIST = r"(?:座位|座号|购票人|持票人)(?:[和、](?:座位|座号|购票人|持票人))*"


def field_limit(message):
    """Separate standalone field requests only. Keep sensitive or targeted clauses intact."""
    result = None
    for clause in _SPLIT.split(message):
        text = clause.strip()
        if not restricted_fields(text):
            continue
        negative = _DENIED.match(text.removeprefix("再"))
        if negative and re.fullmatch(r"(?:查|看)?" + _FIELD_LIST, negative.string[negative.end():]):
            continue
        if not re.fullmatch(r"(?:请|再)?(?:查|查询|看)" + _FIELD_LIST, text):
            return "whole"
        result = "separate"
    return result


def restricted_fields(message):
    return re.search(r"座位|座号|购票人|持票人|身份证|证件号|手机号|二维码|取票码|验证码|代查他人|别人的订单", message)


def _contacts(parts, *, formal=False):
    # A report accompanying an explicit handoff is not an order query.
    targets = {}
    for part in parts:
        if _UNREQUESTED.search(part) or _DENIED.match(part):
            continue
        if _HANDOFF.search(part) or formal and re.fullmatch(r"(?:我)?(?:要求|需要|想要)人工[。？！!?]?", part):
            targets[I.HUMAN_HANDOFF] = None
        if _COMPLAINT.search(part):
            targets[I.COMPLAINT] = None
    return targets


def _take_fault(text, goals, technical):
    """Keep a payment question only if it is separate from the fault scene."""
    text = re.sub(r"(支付|付款)页(?!面)", r"\1页面", text)
    text = re.sub(r"(支付|付款)页面(?:提示|显示)(?:支付|付款)失败", r"\1页面报错", text)
    text = re.sub(r"(支付|付款)失败(?=\s*HTTP\s*[45]\d{2})", r"\1页面报错", text, flags=re.I)
    for clue in technical_clues(text):
        goals[I(clue.goal)] = None
        if clue.scene:
            technical.setdefault("error_scene", clue.scene)
        if clue.code:
            technical.setdefault("error_code", clue.code)
            text = re.sub(r"(?:HTTP|错误码|状态码|报错|报)\s*[:：#]?\s*" + clue.code +
                          r"(?!\d)", "", text, flags=re.I)
        text = re.sub(r"(?:支付|付款|订单)(?:页面|界面|详情页)", "", text)
        text = re.sub(r"(?:支付|付款)(?:时|过程中|的时候|(?=报错|出现|错误码|\s*$))", "", text)
        text = re.sub(r"^(?:报错?|出错|怎么办|怎么回事|请帮我排查|排查|\s)+", "", text)
        # A label attached only to the faulty page is not a request for details.
        if re.fullmatch(r"(?:我的|这笔)?订单\s*的?\s*(?:报错?|出错|显示|提示)?\s*(?:怎么办)?",
                        _LABELLED.sub("订单", text)):
            return ""
    return text


def _numbers(message, numbered, order, technical):
    kinds = []
    if numbered:
        kinds.append("number")
    if re.fullmatch(r"\s*\d+\s*", message):
        return ("bare",)
    if "error_code" in technical:
        kinds.append("error")
    entities = extract_entities(message)
    if entities.get("price_fen"):
        kinds.append("tier")
    if entities.get("quantity") or entities.get("refund_quantity"):
        kinds.append("quantity")
    for kind, _ in order.selection.positions:
        kinds.append({"场": "session_position", "单": "order_position",
                      "笔": "order_position"}.get(kind, "position"))
    return tuple(kinds)


@lru_cache(maxsize=1)
def _cities():
    return frozenset(row["city"] for row in json.loads((SEEDS / "stations.json").read_text(encoding="utf8")))


def _public_fields(entities, selection):
    # Unknown titles and unlisted station names can be arbitrary user text.
    fields = {}
    if len(selection.programs) == 1:
        fields["program_name"] = selection.programs[0]
    if len(selection.cities) == 1 and selection.cities[0] in _cities():
        fields["city"] = selection.cities[0]
    for key in ("relative_date", "time_period", "price_fen"):
        values = entities.get(key, ())
        if len(values) == 1:
            fields[key] = values[0]
    return fields


_FIELD = re.compile(r"实付|付了多少|支付|付款|扣款|出票|退款|到账|申请金额|票数|数量|剩余|买了几张|场次")
_QUANTITY = re.compile(r"几张|多少张|票数|数量|张数")


def _clauses(message):
    """A field list shares its verb. A new request starts a separate clause."""
    text = join_scene_and_fault(message)
    start = 0
    for marker in _SPLIT.finditer(text):
        prior = text[start:marker.start()].strip()
        if (marker[0] == "以及" and (_DENIED.match(prior) or _FIELD.search(prior))
                and _FIELD.match(text[marker.end():].lstrip())):
            continue
        yield prior
        start = marker.end()
    yield text[start:]


def _billing_fields(text, *, numbered=False):
    """An application amount is a distinct field, not a request for refund progress."""
    application = _APPLICATION.search(text) or _BOTH_REFUND_AMOUNTS.search(text)
    if application:
        yield "application"
        # Mask only the refund token in the application phrase. Adjacent
        # settlement and explicit progress requests still carry their own labels.
        text = _APPLICATION.sub(lambda m: m[0].replace("退款", " ", 1), text)
    yield from order_clues(text, numbered=numbered).purposes


def _excluded(text):
    fields = set(_billing_fields(text))
    if _QUANTITY.search(text):
        fields.add("remaining" if "剩" in text else "quantity")
    if _REFUND.search(text):
        fields.add("tickets")
    if "到账" in text:
        fields.update(("settlement", "credit_amount", "credit_time", "credit_detail"))
    if "退款" in text and not re.search("进度|状态|申请|到账", text):
        fields.update(("application", "settlement", "credit_amount", "credit_time", "credit_detail"))
    if "场次" in text:
        fields.add("session")
    return fields


def identify(message: str, *, formal=False) -> IntentFacts:
    return identify_with_reads(message, formal=formal)[0]


def identify_with_reads(message: str, *, formal=False) -> tuple[IntentFacts, str]:
    """Keep affirmative clauses local to billing normalization, outside role views."""
    numbered = prepare_input(message).number is not None
    goals, purposes, technical = {}, {}, {}
    retained: list[tuple[str, str]] = []  # binding clue, affirmative billing question
    requested, restrictions, fields, acts = {}, {}, {}, {}
    catalog = []
    pause = pause_clues(message, numbered=numbered)
    if pause.action == "aftercare":
        order = replace(order_clues(message, numbered=numbered), purposes=())
        acts = ("aftercare", "reference") if order.selection.positions else ("aftercare",)
        return IntentFacts((), (), order, acts=acts, number_types=_numbers(message, numbered, order, {})), ""
    if pause.action in {"resume", "choose", "abandon"}:
        acts[pause.action] = None
    # Resolve ambiguity against the whole request before dropping background,
    # public clauses or negations. Keep the existing explicit correction rule.
    whole = order_clues(message, numbered=numbered)
    original = whole.selection
    count = int(numbered) + len(original.positions) + int(original.only)
    blocked = bool(_RISK.search(message) or count > 1 or count and _ANOTHER.search(message))
    parts = list(_clauses(message))
    contacts = _contacts(parts, formal=formal)
    denied = set()
    reported = None
    consequence = current_order = False
    for part in parts:
        text = part.strip()
        if not text:
            continue
        if not _DENIED.match(text):
            text = _take_fault(text, goals, technical)
        if _DENIED.match(text):
            acts["denial"] = None
            denied.update(_excluded(text))
            blocked |= bool(_OBJECT.search(text))
            continue
        if text:
            entities = extract_entities(text)
            wording = text
            if "取消" in text or "撤销" in text:
                wording = re.sub(r"\s+", "", _LABELLED.sub("订单", text))
                wording = _CANCEL_POSITION.sub(r"\1订单", wording)
                entities = extract_entities(wording)
            signals = analyze(wording, entities, IntentContext())
            if "denial" in signals.acts:
                acts["denial"] = None
                denied.update(_excluded(text))
                blocked |= bool(_OBJECT.search(text))
                continue
            if signals.clarification == "no_pending_action":
                acts["no_pending_action"] = None
                continue
            if "hypothetical" in signals.acts:
                acts["hypothetical"] = None
                consequence = bool(re.search(r"取消|撤销", text))
            if consequence and re.search(r"取消|撤销|退款|到账", text) and not re.search("另查|查一下", text):
                goals[I.PURCHASE_RULE] = None
                continue
            if signals.restrictions:
                restrictions.update(dict.fromkeys(signals.restrictions))
                # Only the quantity in a recognized refund action is not an identifier.
                subject = re.sub(r"退[0-9]张", "退张", text) if "refund_execution" in signals.restrictions else text
                blocked |= bool(_OBJECT.search(subject))
                continue
            public = signals.primary.intent
            if public == I.FEEDBACK:
                goals[public] = None
            if contacts and entities.get("reported_issuance"):
                reported = "not_received"
            if _CANCEL_RESULT.search(wording):
                goals[I.ORDER_QUERY] = purposes["order"] = None
                current_order = bool(re.search("这单|这笔", text))
                retained.append((text, text))
                continue
            if public == I.ORDER_CANCEL:
                goals[public] = restrictions["order_cancel"] = acts["request"] = None
                blocked |= bool(re.search(r"订单|第|\d", text))
                continue
            if public == I.PURCHASE_RULE and re.search("取消|撤销", text):
                if pause.action != "choose":
                    goals[public] = None
                blocked |= bool(re.search(r"订单|第|\d", text))
                continue
            if contacts and not _CHECK.search(_CONTACT_PROMPT.sub("", text)):
                if order_clues(text, numbered=numbered).switch:
                    retained.append((text, text))
                continue
            if _PAYMENT_HELP.search(text):
                # A request for instructions alone has no personal read purpose.
                blocked |= bool(_OBJECT.search(text))
                continue
            quantity = _PERSONAL.search(text) and _QUANTITY.search(text)
            if quantity or _APPLICATION.search(text) or _BOTH_REFUND_AMOUNTS.search(text):
                if quantity:
                    goals[I.ORDER_QUERY] = requested["quantity"] = None
                # Keep the shared verb and subject through the entire field list.
                for purpose in _billing_fields(text, numbered=numbered):
                    if purpose == "application":
                        goals[I.REFUND_STATUS] = requested[purpose] = None
                    elif purpose in {"amount", "payment", "issuance", "settlement", "refund"}:
                        goals[I(GOAL_BY_PURPOSE[purpose])] = purposes[purpose] = None
                retained.append((text, text))
                continue
            # Normalize the binding clue only. Billing needs the original time question.
            read_clause = text
            if public == I.REFUND_STATUS and not _RULE.search(text):
                text = re.sub(r"退款(?:是否|已经|何时|什么时候|有没有)到账", "退款到账", text.replace("退票", "退款"))
            clues = order_clues(text, numbered=numbered)
            if clues.purposes != ("scope",) and (_REFUND.search(text) or _RULE.search(text) and "退款" in text):
                if "quantity" in requested and ticket_followup(text):
                    requested["tickets"] = None
                    retained.append((text, read_clause))
                elif _PERSONAL.search(text) and not re.search(r"通用|一般|退票政策|退票规则", text):
                    goals[I.REFUND_CHECK] = purposes["scope"] = requested["tickets"] = None
                    retained.append((text, read_clause))
                else:
                    goals[I.REFUND_FEE_RULE if public == I.REFUND_FEE_RULE else I.REFUND_RULE] = None
                    fields.update(_public_fields(entities, clues.selection))
                continue
            if public in {I.SESSION_QUERY, I.TICKET_PRICE, I.SALE_TIME, I.VENUE_INFO} and not _PERSONAL.search(text):
                goals[public] = None
                fields.update(_public_fields(entities, clues.selection))
                catalog.append(text)
                # The binding parser treats “场次” as an order field. An
                # independent session listing has no private question.
                continue
            # A separately refused field must not turn a bare identifier into
            # a new detail request. The original message still drives refusal.
            if field_limit(text) == "separate":
                continue
            retained.append((text, read_clause))
            subject = _LABELLED.sub("订单", text)
            if (re.search(r"订单\s*的?(?:详情|信息|状态)", subject)
                    or numbered and re.fullmatch(r"(?:请|帮我|就|另|再)*查(?:一下|看|询)?\s*订单", subject)):
                goals[I.ORDER_QUERY] = purposes["order"] = None
            # A standalone switch identifies the subject of the next question.
            if (clues.switch and re.fullmatch(r"(?:再)?(?:换成|换到|改成|改查)订单", subject)
                    and any(clause.strip() and clause.strip() != part.strip() for clause in parts)):
                continue
            for purpose in clues.purposes:
                goals[I(GOAL_BY_PURPOSE[purpose])] = None
                purposes[purpose] = None
    # Never strip a conflicting identifier or a credential to make another
    # clause eligible for lookup. The original message supplies the number.
    # Keep the public selector available for a standalone catalog request.
    # Its city, program and date never become implicit order filters.
    local = "，".join(clue for clue, _ in retained) if retained else "，".join(catalog if not purposes else ())
    # Only the complete utterance can qualify as a separate station policy.
    # Public clauses are intentionally absent from the private selector.
    order = whole if whole.public_policy else order_clues(local, numbered=numbered)
    if (restrictions or "denial" in acts) and ("tickets" in requested or "quantity" in requested):
        # Only the read clauses may supply a quantity for the policy check.
        from core.billing_input import refund_request
        order = replace(order, refund_request=refund_request(local))
        if "quantity" in requested and "退一张" in local and re.search("剩(?:几|多少)张", local):
            requested["tickets"] = None
    if purposes:
        # Reject a lost or retyped subject. Never turn a dropped position or
        # order number into permission to follow the current binding.
        blocked |= (original.positions != order.selection.positions or original.only != order.selection.only
                    or _LABELLED.findall(message) != _LABELLED.findall(local))
    elif requested:
        order = replace(order, followup=False, selection=replace(order.selection, purpose=None))
    if current_order or "scope" in purposes and "tickets" in requested:
        selected = order.selection
        followup = not (numbered or selected.positions or selected.only or selected.blocked or order.switch)
        field_name = "order" if current_order else "scope"
        order = replace(order, selection=replace(selected, purpose=field_name), followup=followup)
    if blocked or numbered and (order.selection.positions or order.selection.only):
        order = replace(order, selection=replace(order.selection, blocked=True), followup=False)
    order = replace(order, purposes=tuple(purposes))
    if I.PAYMENT_STATUS in goals and I.TECHNICAL_ERROR in goals and "顺便" not in message:
        goals = {I.PAYMENT_STATUS: None, **goals}
    goals.update(contacts)
    if I.HUMAN_HANDOFF in goals:
        goals = {I.HUMAN_HANDOFF: None, **goals}
    if order.selection.positions or order.selection.only:
        acts["reference"] = None
    if order.switch:
        acts["switch"] = None
    facts = IntentFacts(tuple(goals), order.purposes, order, technical=technical, acts=tuple(acts), reported=reported,
                       denied=tuple(sorted(denied)),
                       restrictions=tuple(restrictions), requested=tuple(requested), public=fields,
                       needs_policy_scope=(not whole.public_policy and not numbered
                                           and message.strip().startswith("另问") and "部分退票" in message
                                           and len([part for part in parts if part.strip()]) == 1),
                       number_types=_numbers(message, numbered, order, technical))
    return facts, "，".join(question for _, question in retained) if retained else local
