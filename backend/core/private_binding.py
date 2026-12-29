"""Local order decisions. No account, raw number, permission or fact is inferred."""
from dataclasses import dataclass, replace
import re

from core.private_candidates import Selection, selection_clues, decide_selection
from core.private_state import RefundRequest


@dataclass(frozen=True)
class OrderClues:
    selection: Selection
    purposes: tuple[str, ...]
    switch: bool = False
    continue_previous: bool = False
    followup: bool = False
    public_program: str | None = None
    short_switch: bool = False
    question_count: int | None = None
    correction: bool = False
    public_policy: bool = False
    refund_request: RefundRequest | None = None
    denied: tuple[str, ...] = ()

    def inherited(self, questions):
        return tuple(q for q in questions if q not in self.denied)

    @property
    def depends_on_binding(self):
        return self.followup or self.continue_previous or self.short_switch or self.correction


@dataclass(frozen=True)
class OrderDecision:
    action: str
    position: int | None = None
    switch: bool = False
    purposes: tuple[str, ...] = ()


_QUESTIONS = re.compile(
    r"(?P<amount>实付|付了多少)|(?P<issuance>出票|出了没|票出了)"
    r"|(?P<settlement>(?:退款)?到账)|(?P<refund>退款)"
    r"|(?P<payment>付款|支付|扣款)|(?P<order>场次)"
)
_SITE = re.compile(r"(?:这|该|那)(?:个)?站(?:点)?(?:允许|可以|支持|能)?部分退票")
_RULE = re.compile(r"(?:允许|可以|支持|能)?部分退票(?:吗|么)?[？?。]?")
_SWITCH = re.compile(
    r"(?:换(?:成|到)?|改查|改成)\s*(?:[一另这那]?[笔单]|另一[笔单]|订单|"
    r"第\s*[一二三四五六七八九十两0-9]+[单笔]|\d|[\u4e00-\u9fff]{2}(?:站|的?订单|单))"
    r"|不是这(?:笔|单|个订单)|换一?个订?单|另(?:外)?一(?:笔|单|[个份]订?单)|别的那(?:笔|单)")
_HYPOTHETICAL = re.compile(r"(?:假如|如果|假设|能不能|能否|可否|可以|别|不(?:要|用|想|必)?)\s*(?:换|改查|改成)")
_CONTINUE = re.compile(r"(?:还是查|继续查|照旧查|同样查)(?:刚才|原来|上次|之前)?的?[这那]?([一两二三四五六七\d])?(?:项|个问题|几项|问题|内容)")
_TIME = re.compile(r"上午|中午|下午|傍晚|晚上|凌晨|\d{1,2}[:：]\d{2}|[一二三四五六七八九十零两0-9]+点")
_UNTRUSTED = re.compile(
    r"历史|摘要|(?:朋友|别人|助手|客服)说|不是\s*订单|(?:上次|之前|原来|前一|上一)(?:那|这)?(?:笔|单)"
    r"|[上下前后](?:一(?:笔|单)|一?[个份]订?单)"
    r"|(?:别|不|不用|无需|不必)\s*(?:查|问|看|核对)"
)


def _questions(text, selection):
    if _SITE.search(text):
        return ("scope",)
    fields = tuple(dict.fromkeys(match.lastgroup for match in _QUESTIONS.finditer(text)
                                if match.lastgroup != "order" or not selection.date_filter))
    return fields or ((selection.purpose,) if selection.purpose else ())


def switches_order(message):
    return bool(_SWITCH.search(message) and not _HYPOTHETICAL.search(message))


def order_clues(message, *, numbered):
    public_program = None
    parts = re.split(r"[，,]\s*另问", message, maxsplit=1)
    if len(parts) == 2:
        public = selection_clues(parts[1])
        if (not public.blocked and len(public.programs) == 1
                and parts[1].strip(" ？?。") == public.programs[0] + "有哪几场"):
            message, public_program = parts[0], public.programs[0]
    short = numbered and "订单" not in message
    selection = selection_clues(message, numbered=numbered)
    if (not numbered and not selection.blocked and len(selection.programs) == 1
            and len(selection.cities) == 1):
        prefix = "另问" + selection.programs[0] + selection.cities[0] + "站"
        text = message.strip()
        if text.startswith(prefix) and _RULE.fullmatch(text[len(prefix):]):
            return OrderClues(selection, (), public_policy=True)
    hypothetical = bool(_HYPOTHETICAL.search(message))
    correction = bool(selection.positions and ("不是" in message or "不对" in message))
    switch = switches_order(message)
    # Never interpret a malformed short number as a request to list all orders.
    if (hypothetical or _TIME.search(message) or _UNTRUSTED.search(message)
            or not numbered and not selection.date_filter and re.search(r"[0-9]{3,}", message)
            or numbered and re.search(r"查\s*[0-9]{5,}.*订单", message)):
        selection = replace(selection, blocked=True)
    questions = _questions(message, selection)
    continuation = _CONTINUE.search(message)
    count = None
    if continuation and continuation[1]:
        value = continuation[1].replace("两", "二")
        count = int(value) if value.isdecimal() else "零一二三四五六七".index(value)
    if switch and questions == ("order",) and (continuation or not numbered):
        questions = ()
    followup = bool(not switch and questions and questions != ("order",) and not (
        numbered or selection.positions or selection.only or selection.blocked or selection.cities
        or selection.programs or selection.date_filter or selection.sessions
        or re.search(r"列出|列表|其他|所有|全部|我的订单", message)))
    return OrderClues(selection, questions, switch=switch, followup=followup,
                      continue_previous=bool(continuation), question_count=count,
                      public_program=public_program, correction=correction,
                      short_switch=short and message.lstrip().startswith("换"))


def decide_order(clues, state, *, now, numbered, admitted=None, invalidated=False):
    state = state.effective(now, invalidated=invalidated)
    if clues.public_policy:
        return OrderDecision("public_policy")
    if clues.followup:
        if invalidated or state.needs_target:
            return OrderDecision("pending", purposes=clues.purposes)
        if state.bound:
            if not (state.bound_version and state.bound_origin):
                return OrderDecision("relocate")
            return OrderDecision("bound", purposes=clues.purposes)
        if state.paused and not state.pending:
            return OrderDecision("ask")
    if clues.purposes == ("scope",) and not (numbered or clues.selection.positions):
        return OrderDecision("ask", switch=clues.switch)
    if clues.short_switch and not (state.bound or state.page or state.needs_target or invalidated):
        return OrderDecision("ask")
    choice = decide_selection(clues.selection, state, now=now, numbered=numbered,
                              admitted=admitted)
    selection = clues.selection
    fields = clues.purposes
    switched = clues.switch or bool(choice.action == "number" and state.bound)
    denied = selection.denied_position
    if (denied and choice.action == "ask" and state.bound and state.page
            and (admitted is None or admitted[0] == state.page.origin)
            and denied <= len(state.page.order) and state.page.order[denied - 1] == state.bound):
        return OrderDecision("pending", switch=True, purposes=fields)
    if clues.continue_previous and not fields and choice.action != "relocate":
        fields = state.questions
        if not fields or clues.question_count not in (None, len(fields)):
            return OrderDecision("pending", switch=switched)
    if choice.action == "select":
        page = state.page
        replacing = bool(state.bound and state.bound != page.order[choice.position - 1])
        if clues.correction and state.bound and not fields:
            fields = state.questions
        return OrderDecision("select", choice.position, switched or replacing,
                             fields or page.questions or (page.purpose,))
    if choice.action == "number":
        if not fields and not state.bound:
            if admitted is not None and admitted[0] != state.display_sources()[0]:
                return OrderDecision("ask")
            if state.page:
                fields = state.page.questions or (state.page.purpose,)
            elif state.needs_target:
                fields = state.questions
        return OrderDecision("number", switch=switched, purposes=fields or ("order",))
    if (clues.switch and not numbered and not selection.positions and not selection.only
            and not selection.blocked):
        if selection.programs or selection.cities or selection.date_filter:
            return OrderDecision("list", switch=True, purposes=fields or ("order",))
        return OrderDecision("pending", switch=True, purposes=fields)
    if (choice.action == "list" and fields == ("order",)
            and state.needs_target and state.questions):
        fields = state.questions
    return OrderDecision(choice.action, choice.position, switched, fields)
