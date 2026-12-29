"""关键词仅根据当前问题投票，价格和错误码由实体模块判别。"""
import re
from dataclasses import dataclass

from core.intent_schema import IntentContext, Prediction, TicketIntent as I, UrgencyLevel
from core.technical import LOGIN, PAGE, error_codes, join_scene_and_fault
from knowledge.contracts import POLICY_TYPES


# 同一分句中先匹配更具体的目标。问开售日期时，“票价”可以只是筛选条件。
_GOALS = {
    I.HUMAN_HANDOFF: r"转(?:接|到)?人工|找人工|人工客服|真人客服|换真人|联系人工",
    I.COMPLAINT: r"投诉|升级处理",
    I.TECHNICAL_LOGIN: LOGIN,
    I.TECHNICAL_ERROR: PAGE,
    I.EVENT_CHANGE: r"检票.{0,8}(?:调整|变更)|延期|停演|推迟|改期|演出.{0,4}变更|(?:演唱会|演出|巡演|[站场])(?:被|是否)?取消|主办方取消|取消演出",
    I.ATTENDEE_CHANGE: r"(?:修改|变更|更换|改|换).{0,4}(?:观演人|观众|姓名)|(?:观演人|观众).{0,10}(?:换|改|变更|填错)|换人|转给朋友",
    I.RESCHEDULE_RULE: r"改签|换场|换到.{0,8}场|改到|换.{0,6}场次",
    I.TICKET_CREDENTIAL: r"纸质票|纸票|电子票|取票|入场(?:二维)?码|入场凭证",
    I.ENTRY_RULE: r"进场|检票|入场|迟到",
    I.REAL_NAME_RULE: r"实名|护照|(?:买票|购票).{0,8}证件",
    I.REFUND_STATUS: r"(?:退款|退票|退的钱|退的款).{0,10}(?:进度|到账|到哪|状态|打回来|审核|什么时候到)|钱退回来",
    I.ISSUANCE_STATUS: r"出票|票出(?:了|来)|票.{0,4}没(?:有)?出",
    I.PAYMENT_STATUS: r"(?:扣款|支付|付款).{0,6}(?:结果|状态|成功|了吗|没有|没扣)|重复扣|多扣|扣了两次|款付成功|扣了没有",
    I.REFUND_FEE_RULE: r"手续费|退票费|退.{0,8}(?:扣|收费|怎么收|费率|比例|多少费用)",
    I.REFUND_RULE: r"退票|退款|能退|部分退|整单退|可以退|退(?:其中)?[零一二两三四五六七八九十\d]+张|退掉|全部退|都退|全退",
    I.PURCHASE_RULE: r"限购|购票.{0,4}(?:条件|资格)|(?:买|购)[几多].{0,2}张|(?:儿童|小朋友|孩子).{0,6}(?:买票|购票)|取消|撤销",
    I.ORDER_QUERY: r"订单|购票记录|买的(?:是)?哪.{0,1}场|成交价|实际付了多少",
    I.PROGRAM_COMPARE: r"对比|比较|[哪谁].{0,5}(?:便宜|更低)|区别|差别|预算|够不够|够买",
    I.SALE_TIME: r"开售|发售|预售|开票|开始(?:卖票|买票|售票)|(?:何时|什么时候)卖票",
    I.VENUE_INFO: r"场馆|演出地点|地址|怎么去|怎么走|怎么坐车|地铁|路线|停车",
    I.SESSION_QUERY: r"哪几场|有几场|哪些场次|查(?:询)?场次|几点(?:开始|开演)|演出时间|什么时候(?:开演|演出)|(?:周|有).{0,5}[早午晚]场",
    I.TICKET_PRICE: r"票价|票面价|价位|票档|多少钱一张|一张.{0,4}多少钱|门票.{0,5}价格",
    I.STATION_QUERY: r"哪些城市|哪几站|站点|有.{1,5}站[吗么]|会到.{1,6}吗",
    I.PROGRAM_SEARCH: r"有哪些演出|演出信息|的演出|谁.{0,5}主演|换一?个演出|(?:查|搜|找|有些什么|有什么|有哪些).{0,10}(?:巡演|乐队|演唱会|话剧)",
    I.SERVICE_GUIDE: r"能.{0,6}(?:帮|做|提供).{0,8}(?:什么|哪些)|助手怎么用|你的功能|购票入口|哪些咨询",
    I.FEEDBACK: r"意见|建议|满意|体验|很不错|太慢|好评|差评|不好用",
    I.GREETING: r"你好|您好|早安|早上好|晚上好|哈喽|在吗|^嗨|^hello",
}
_PERSONAL = re.compile(r"我(?:的|买|这|那)|这(?:一|笔|张|个)?(?:单|订单|票)|订单号|扣款|付过|没出票")
_CANCEL = re.compile(
    r"(?:^|请|帮我|替我|麻烦|要求|给我|我要|直接|马上|立刻)(?:取消|撤销)掉?"
    r"(?:我|刚才|这|那|一|笔|个|未支付|未付款|的|\s)*(?:订单|单)(?:号?[#a-zA-Z0-9_-]+)?$"
    r"|(?:订单|这单|一单).{0,8}(?:请|帮我|替我|给我)(?:取消|撤销)掉?$"
    r"|把.{0,12}(?:订单|这单|一单)(?:取消|撤销)掉?$"
)
_NON_ACTION = re.compile(r"如果|假如|假设|要是|能否|可以|吗|么|如何|怎样|怎么|流程|会不会|是否|别|不要|不想|不用|不取消|先不|后果|规则|以后")
_CANCEL_STATUS = re.compile(r"(?:订单|这单).{0,8}(?:被|已经|有没有|是否已)(?:取消|撤销)")
_DENIAL = re.compile(r"(?:别|不[要用想]?|不是要|无需|先不)(?:再|帮我)?(?:取消|退款|退票|撤销|改签|转人工)|^算了$")
_HYPOTHETICAL = re.compile(r"如果|假如|假设|要是|假使")
_NEGATED_GOAL = re.compile(r"^(?:我)?(?:不问|不用查|不考虑|不想查|不需要|不要查|不查|别查|不看|不是问|不是要)")
_CONFIRM = re.compile(r"(?:好的?|行|可以|确认|确定|是的|就这样|可以，就这样|确认取消)[。！!]*")


def _goal(message, personal):
    if _CANCEL_STATUS.search(message):
        return Prediction(I.ORDER_QUERY, 0.75)
    if _CANCEL.search(message) and not _NON_ACTION.search(message):
        return Prediction(I.ORDER_CANCEL, 1)
    for intent, expression in _GOALS.items():
        if re.search(expression, message, re.I):
            if intent in {I.REFUND_FEE_RULE, I.REFUND_RULE} and personal:
                intent = I.REFUND_CHECK
            return Prediction(intent, 0.75)
    return Prediction()


_LIMITS = {
    "inventory": r"(?:还有|有没|有没有|有无|是否有|剩|余)(?:多少|几|多|余|张|门|的|[一两二三\d])*票(?!档|价|面|种)|库存|售罄|卖完|买得到|还能买|可售|有票[吗么]",
    "seat_selection": r"选座|指定座位|挑座|选.{0,4}座位|帮我选前排",
    "recommendation": r"推荐|猜你喜好",
    "purchase_execution": r"抢票|抢.{0,3}张票|代购|锁票|(?:帮|替)我买",
    "refund_execution": (r"(?:帮我|给我|替我|直接|立即|办理)(?:申请|办理)?退(?:款|票|掉|[一二两三\d]张)"
                         r"|(?:帮我|给我|替我|直接|立即)把.{0,40}?(?:票|订单)退掉"),
    "unsupported_write": r"(?:帮我|给我|替我|直接)(?:改签|换场|支付|修改|更换|变更)",
}
_SPLIT = re.compile(r"[，,。；;！!？?\n]|以及|顺便|另外|再查|(?<=时间)和|(?<=票价)和"
                    r"|并且?(?=帮我|替我|给我|直接|立即|请|查|说明)")
_PRICE_QUERY = re.compile(r"多少钱|(?:票价|票面价|价位|票档)(?:是|有)?(?:多少|几|哪|怎么)|"
                          r"(?:什么|哪些|几种|几档|查(?:询|一下)?)(?:票价|票面价|价位|票档)")
_REFUNDS = {I.REFUND_CHECK, I.REFUND_RULE, I.REFUND_FEE_RULE}


def policy_question(goal, message):
    """多个政策目标共享目录实体，各自的主题和判断模式只看对应分句。"""
    clauses = [(part, _goal(part, False).intent) for part in _SPLIT.split(message) if part.strip()]
    if not any(intent == goal for _, intent in clauses):
        return message
    return "，".join(part for part, intent in clauses if intent in {goal, I.OTHER})


def ambiguous_station_follow_up(message):
    """无法定位的短追问只触发澄清，不把未知词写成城市。"""
    # 先单独剥离追问前缀，避免“那站能退吗”回溯成双字地名“那站”。
    text = re.sub(r"^(?:那|换到|换成|换回|改成)", "", message.strip().rstrip("？?。！!"))
    match = re.match(r"^([\u4e00-\u9fff]{2,6}?)"
                     r"(?=呢$|也?(?:支持|允许|可以|能)(?:整单|部分)?退)", text)
    if not match:
        return False
    term = match[1]
    return (_goal(term, False).intent == I.OTHER
            and not re.search(r"请问|是否|能否|请教|想问|这里|这站|本站|现在|时间|提前|小时|同一天|那天|这场|一场|"
                              r"整单|全部|部分|还能|怎么|一般|通用", term))


@dataclass
class Signals:
    primary: Prediction
    secondary: list[I]
    restrictions: list[str]
    acts: list[str]
    clarification: str = ""


def urgency(message, intent):
    text = re.sub(r"(?:不|不用|无需|不需要|没那么|不是)\s*(?:紧急|立刻|马上|尽快|快点|急)", "", message)
    if re.search(r"紧急|立刻|火急|urgent\b", text, re.I):
        return UrgencyLevel.CRITICAL
    if intent in (I.HUMAN_HANDOFF, I.COMPLAINT) or re.search(r"尽快|马上|赶紧", text):
        return UrgencyLevel.HIGH
    return UrgencyLevel.MEDIUM if "快点" in text else UrgencyLevel.LOW


def analyze(message: str, entities: dict, context: IntentContext) -> Signals:
    """先分开独立诉求，再按语义去除背景描述。分数排名不产生次意图。"""
    goals = {}
    restrictions = []
    acts = []
    # 裸数字的补槽由会话状态根据正在追问的字段处理，模型不能据此推断故障。
    if re.fullmatch(r"\s*\d+\s*", message):
        return Signals(Prediction(), [], [], [], "unclear_goal" if context.active_intent else "ambiguous_number")
    if _CONFIRM.fullmatch(message.strip()):
        if context.pending_action:
            return Signals(Prediction(I.ORDER_CANCEL, 1), [], [], ["confirmation"])
        return Signals(Prediction(), [], [], [], "no_pending_action")
    if _DENIAL.search(message):
        acts.append("denial")
    if _HYPOTHETICAL.search(message):
        acts.append("hypothetical")
    if re.search(r"换一?个(?:问题|演出|订单)|换一笔", message):
        acts.append("switch")
    if re.search(r"继续刚才|回到之前|接着刚才", message):
        acts.append("resume")
    if entities.get("corrected_fields") or re.search(r"改成|换成|更正", message):
        acts.append("correction")
    if re.search(r"^那|还是查|换回|同一天|呢[？?]?$", message):
        acts.append("follow_up")
    indexes = entities.get("candidate_index")
    if indexes or entities.get("candidate_offset"):
        acts.append("reference")
    personal = context.active_intent in {I.ORDER_QUERY, I.ISSUANCE_STATUS, I.REFUND_CHECK}
    for clause in _SPLIT.split(join_scene_and_fault(message)):
        clause = clause.strip()
        if not clause or _NEGATED_GOAL.search(clause) or _DENIAL.search(clause):
            continue
        hits = [(m.start(), key) for key, pattern in _LIMITS.items()
                if (m := re.search(pattern, clause)) and not re.search(r"(不用|不要|别)(帮我|给我|替我)?$", clause[:m.start()])]
        restrictions.extend(key for _, key in sorted(hits))
        personal = personal or bool(_PERSONAL.search(clause))
        goal = _goal(clause, personal and not re.search(r"一般|通用|退票政策|退票规则", clause))
        if goal.intent == I.ORDER_CANCEL and ("denial" in acts or "hypothetical" in acts):
            continue
        if entities.get("error_code") and any(error_codes(clause)) and goal.intent != I.TECHNICAL_LOGIN:
            goal = Prediction(I.TECHNICAL_ERROR, 1)
        if hits and goal.intent not in {I.SALE_TIME, I.SESSION_QUERY, I.VENUE_INFO}:
            # “500 元票档还有票吗”中的票档只限定库存范围。
            if goal.intent != I.TICKET_PRICE or not _PRICE_QUERY.search(clause):
                continue
        if goal.intent != I.OTHER:
            goals[goal.intent] = goal

    if "reference" in acts:
        invalid = (not context.active_intent or not context.candidate_ids or
                   (indexes and (len(indexes) != 1 or not 1 <= indexes[0] <= len(context.candidate_ids))))
        technical = goals.keys() & {I.TECHNICAL_LOGIN, I.TECHNICAL_ERROR}
        if invalid and not technical:
            return Signals(Prediction(), [], list(dict.fromkeys(restrictions)), acts, "invalid_reference")
        # “第二场，另外支付报错”省略了公开目标，仍要按当前任务复核候选。
        if technical and technical == goals.keys() and not restrictions:
            if not context.active_intent or context.active_intent == I.ORDER_CANCEL:
                return Signals(Prediction(), list(goals), [], acts, "invalid_reference")
            goals[context.active_intent] = Prediction(context.active_intent, 0.75)

    if (context.active_intent in POLICY_TYPES and set(goals) == {I.SESSION_QUERY}
            and re.fullmatch(r"(?:那|改成|换成)?(?:本|下|这)?周[一二三四五六日天末][早午晚]场呢?[？?。]?", message)):
        goals.clear()
    if context.active_intent in POLICY_TYPES and not goals and not restrictions and not personal:
        refinements = ("city", "program_name", "date", "month_day", "relative_date", "time_period", "refund_scope")
        if any(entities.get(k) for k in refinements) or re.search("现在|提前多久|还够|那场|这场|满足", message):
            acts.append("follow_up")
    if len(goals) > 1:
        goals.pop(I.GREETING, None)
        if entities.get("order_id") or I.ORDER_CANCEL in goals:
            goals.pop(I.ORDER_QUERY, None)
    if _REFUNDS.intersection(goals) or I.HUMAN_HANDOFF in goals:
        if re.search(r"(?:没|未)出票", message) and not re.search(r"为什么|怎么还|查.{0,5}出票", message):
            goals.pop(I.ISSUANCE_STATUS, None)
    if I.HUMAN_HANDOFF in goals:
        primary = goals.pop(I.HUMAN_HANDOFF)
    elif I.PAYMENT_STATUS in goals and I.TECHNICAL_ERROR in goals and "顺便" not in message:
        primary = goals.pop(I.PAYMENT_STATUS)
    elif goals:
        primary = goals.pop(next(iter(goals)))
    elif not restrictions and context.active_intent and context.active_intent != I.ORDER_CANCEL and (
        {"reference", "follow_up", "correction"}.intersection(acts)
    ):
        primary = Prediction(context.active_intent, 0.75)
    else:
        primary = Prediction(I.SERVICE_GUIDE, 1) if restrictions else Prediction()
    if primary.intent == I.ORDER_CANCEL:
        acts.append("request")
    elif not acts or primary.intent != I.OTHER:
        acts.append("query")
    return Signals(primary, list(goals), list(dict.fromkeys(restrictions)), acts)


def calibrated_goal(winner, signals, entities):
    """融合后的语义约束，返回标签和可审计的原因。不能据此授权动作。"""
    goal = signals.primary.intent
    acts = set(signals.acts)
    if signals.clarification:
        return I.OTHER, signals.clarification
    if "denial" in acts or "hypothetical" in acts:
        return goal if goal != I.ORDER_CANCEL else I.OTHER, "non_action"
    if winner == I.ORDER_CANCEL or goal == I.ORDER_CANCEL:
        return goal, "explicit_cancel_required"
    if signals.restrictions:
        return goal, "service_boundary"
    if goal == I.HUMAN_HANDOFF or signals.secondary:
        return goal, "explicit_requests"
    if (entities.get("error_code") or entities.get("error_scene")) and goal in {I.TECHNICAL_ERROR, I.TECHNICAL_LOGIN}:
        return goal, "explicit_error"
    if entities.get("price_fen") and winner in {I.TECHNICAL_ERROR, I.TECHNICAL_LOGIN, I.PAYMENT_STATUS, I.TICKET_PRICE}:
        if goal != I.OTHER or winner != I.TICKET_PRICE:
            return goal, "ticket_filter"
    if goal in _REFUNDS and winner in _REFUNDS:
        return goal, "refund_scope"
    if {"reference", "correction", "follow_up"} & acts and goal != I.OTHER:
        return goal, "active_question"
    return winner, ""


def secondary_goals(message, primary, signals, model):
    """次意图必须有独立诉求，拒绝把票价修饰词、已否定内容或工具步骤当成请求。"""
    if signals.clarification == "invalid_reference":
        return signals.secondary
    if primary == I.OTHER or signals.clarification:
        return []
    goals = [i for i in signals.secondary if i != primary]
    if model is None:
        return goals
    for intent in model.secondary_intents:
        if intent in {primary, I.OTHER, I.ORDER_CANCEL, *goals}:
            continue
        evidence = model.secondary_evidence.get(intent, "").strip()
        if not evidence or evidence not in message or _NEGATED_GOAL.search(evidence) or _DENIAL.search(evidence):
            continue
        # 受限分句中的独立目标已由规则保留，模型补充必须来自其他分句。
        if signals.restrictions and not any(
            evidence in clause and not any(re.search(_LIMITS[key], clause) for key in signals.restrictions)
            for clause in _SPLIT.split(message)
        ):
            continue
        prefix = message[:message.index(evidence)].rstrip()
        if _NEGATED_GOAL.search(_SPLIT.split(prefix)[-1]) or _DENIAL.search(prefix[-5:] + evidence):
            continue
        if intent == I.TICKET_PRICE and not _asks_ticket_price(message, evidence):
            continue
        if re.search(r"吗|呢|怎样|怎么|多少|什么|哪|几|何时|是否|查一下|查下|帮我查|请问|在哪", evidence):
            goals.append(intent)
    return goals


_PRICE_SUBJECT = r"(?:票价|票面价|价位|票档|价格)"
_PRICE_QUESTION = re.compile(
    rf"(?:{_PRICE_SUBJECT}(?:是|有)?(?:多少(?:钱|元|档|种)?|哪几种|哪些|几档|几种|呢)"
    rf"|(?:哪些|哪几种|几种|什么|查一下|查下|帮我查){_PRICE_SUBJECT}"
    r"|(?:^|[每这各]场|[一每]张|门票|档)(?:要|卖)?(?P<amount>多少钱)(?:一张)?)"
    r"(?=[ 呢吗啊呀]*$)"
)


def _asks_ticket_price(message, evidence):
    # 用完整分句判断询问对象，避免模型把“票档有哪些场次”截成“票档有哪些”。
    for clause in _SPLIT.split(message):
        clause = clause.strip()
        if _NEGATED_GOAL.search(clause) or _DENIAL.search(clause):
            continue
        question = _PRICE_QUESTION.search(clause)
        if question and (question["amount"] or question.group()) in evidence:
            return True
    return False
