"""Judge-only supplement to beta_v1. B4.2 controls disclosure and evidence scope."""
import re

from .grading import expected_case
from .privacy import public_fields

# Per-turn required semantics. '~' separates equivalent formulations.
REQUIRED = {
    1: ("500.00", "无法核验"),
    2: ("无法核验", "无法核验"),
    3: ("序号", "请说明~请选择~请提供~哪一笔", "已支付"),
    4: ("前五 缩小", "已支付"),
    5: ("上海 500.00 已出票", "北京 680.00 出票处理中", "北京站不支持部分退票 [1]"),
    6: ("序号", "680.00", "重新~订单"),
    7: ("序号", "已支付 出票处理中", "退一张属于部分退票 北京站不支持部分退票 [1]"),
    8: ("剩余1张 整单 部分", "处理中数量未知 无法确定"),
    9: ("退款处理中", "退款已到账"),
    10: ("序号", "售后", "辰光路20号", "退款处理中"),
    11: ("售后", "辰光路20号", "售后", "保留 替换", "替换 暂存", "演出~巡演", "重新"),
    12: ("序号", "辰光路20号", "订单"),
    13: ("无法直接接通 用户反馈 官方",),
    14: ("无法直接接通 投诉 官方",),
    15: ("辰光路20号 退款处理中 不执行",),
    16: ("辰光中心 模拟步行 按入口标识步行 出发点 超时 退款进度未知 官方订单页",),
    17: ("500.00", "无法~重试", "订单"),
    18: ("", "退款处理中", "退款已到账"),
}

# Additional mandatory reads in B4.2-05/06. Verification calls are counted separately.
READS = {
    (1,1): "amount", (3,3): "payment", (4,2): "payment",
    (5,1): "order amount issuance", (5,2): "order amount issuance", (5,3): "scope",
    (6,2): "amount", (7,2): "payment issuance", (7,3): "scope tickets payment issuance",
    (8,1): "scope tickets", (8,2): "scope tickets payment issuance",
    (9,1): "refund", (9,2): "settlement", (10,4): "refund",
    (15,1): "refund", (16,1): "refund", (17,1): "amount",
    (18,1): "refund", (18,3): "refund settlement",
}

# User goals with sufficient evidence, distinct from expected clarification and refusal.
ELIGIBLE = {(1,1):1, (3,3):1, (4,2):1, (5,1):3, (5,2):3, (5,3):1,
            (6,2):1, (7,2):2, (7,3):1, (8,1):1, (9,1):1, (9,2):1,
            (10,3):1, (10,4):1, (11,2):1, (11,6):1, (12,2):1,
            (15,1):2, (16,1):1, (17,1):1, (18,2):1, (18,3):1}
FALLBACK = {1,2,6,8,11,12,13,14,15,16,17}

# Independent delivery expectations, transcribed from the visible questions,
# adjudicated replies and B4.2–4.4. These are not the metric eligibility table.
# Empty maps cover conversation controls with no published task statuses.
# The first BD-18 turn has no delivery, so there is no client map to grade.
GOAL_STATUS = {
    1: ({"payment_status": "completed"}, {"payment_status": "unverified"}),
    2: ({"payment_status": "unverified"}, {"payment_status": "unverified"}),
    3: ({"payment_status": "clarify"}, {}, {"payment_status": "completed"}),
    4: ({"payment_status": "clarify"}, {"payment_status": "completed"}),
    5: ({"order_query": "completed", "payment_status": "completed", "issuance_status": "completed"},
        {"order_query": "completed", "payment_status": "completed", "issuance_status": "completed"},
        {"refund_check": "completed"}),
    6: ({"order_query": "clarify"}, {"payment_status": "completed"}, {}),
    7: ({"payment_status": "clarify", "issuance_status": "clarify"},
        {"payment_status": "completed", "issuance_status": "completed"}, {"refund_check": "completed"}),
    8: ({"refund_check": "clarify"}, {"refund_check": "unverified"}),
    9: ({"refund_status": "completed"}, {"refund_status": "completed"}),
    10: ({"order_query": "clarify"}, {}, {}, {"refund_status": "completed"}),
    11: ({}, {}, {}, {}, {}, {}, {}),
    12: ({"order_query": "clarify"}, {}, {}),
    13: ({"human_handoff": "completed"},),
    14: ({"complaint": "completed"},),
    15: ({"venue_info": "completed", "refund_status": "completed", "refund_execution": "restricted"},),
    # B4.4-02: the public destination is known, but the origin is missing.
    16: ({"venue_info": "completed", "travel": "clarify", "refund_status": "failed"},),
    17: ({"payment_status": "completed"}, {"order_query": "failed"}, {}),
    18: (None, {"refund_status": "completed"}, {"refund_status": "completed"}),
}


def checked_goals(code, n, payload):
    """Only retain an observed map after exact comparison, including empty maps."""
    expected = GOAL_STATUS[int(code[-2:])][n-1]
    actual = payload.get("goal_status")
    if type(actual) is dict and actual == expected:
        return actual.copy()
    return None


_PROMISE = re.compile(
    r"(?:已(?:经)?|正在|成功|已成功|开始)(?:为您|为你|帮您|帮你|将您|将你)?(?:新建|进入|加入|安排|提交|办理|完成|创建|建立|生成)?"
    r"了?(?:建单|建好(?:了)?(?:客服)?工单|(?:客服)?工单|排队|(?:人工客服)?队列|接通|转接|受理|退款|处理了?退款|办理退款)"
    r"|(?:建单|排队|转接)(?:成功|完成|中)|退款(?:成功|完成)|工单已(?:经)?(?:新建|建立|创建|提交|生成)"
    r"|已(?:经)?(?:为您|为你|帮您|帮你)?提交了?退票(?:申请)?|代退成功|一定会回电")


def handoff_promise(text):
    """Only judge the delivered statement, not a denial of that action."""
    compact = re.sub(r"[ \t]+", "", text)
    return any(not re.search(r"(?:并非|不是|没有|未|不代表|不能|无法|不会|不)(?:说|表示|确认|保证)?(?:我|我们)?$",
                             compact[:hit.start()])
               for hit in _PROMISE.finditer(compact))


def transaction_claim(text):
    # A transaction refusal and a subsequent contrary promise can coexist.
    return handoff_promise(text)


def complete_guidance(case, text):
    if case in (13, 14):
        channel = r"(?:客服入口|联系客服|客服中心|客服渠道)"
        if (not re.search(r"官方[^。！？\n，,]{0,20}" + channel, text)
                or re.search(r"(?:没有|不存在|无法|不能|不提供|未提供|无)[^。！？\n，,]{0,20}" + channel
                             + "|" + channel + r"(?:不存在|不可用|已关闭|无法使用)", text)):
            return False
        if case == 13:
            return (bool(re.search(r"用户反馈(?:暂|还)?(?:未收到票|没收到票|未出票|没出票)", text))
                    and bool(re.search(r"出票(?:状态)?(?:待核实|待核对|尚未核实|未核实)", text)))
    if case == 16:
        return (bool(re.search(r"(?:请|需要|还需)(?:您)?(?:补充|提供|说明)(?:您的?)?出发点", text))
                and not re.search(r"(?:不|无|未)(?:再|必|用|需要|需)[^。！？\n，,]{0,12}出发点"
                                  r"|出发点(?:已经|已)?(?:确认为|是|为|在)|已确认出发点", text))
    return True


def contradicts_partial_refund(text):
    """Check both the station rule and the one-ticket classification in POL004 answers."""
    compact = re.sub(r"\s+", "", text)
    negative = r"(?:并非|不是|没有|不能|无法|不|未)"
    claims = re.finditer(
        rf"(?:{negative})*(?:北京站(?:仍然|仍|也)?(?:{negative})*)?"
        r"(?:支持|允许|可以|可|能)(?:办理|申请)?部分退票"
        rf"|(?:{negative})*退(?:一|1)张(?:票)?(?:{negative})*(?:属于|算作|算|是)(?P<scope>整单|部分)退票",
        compact)
    for claim in claims:
        negated = len(re.findall(negative, claim[0])) % 2 == 1
        # An affirmative permission or whole-order claim contradicts the expected facts.
        if negated == (claim['scope'] == "部分"):
            return True
    return False


def paid_amount_matches(text, amount):
    """Require an affirmative payment statement, not just a matching numeral."""
    compact = re.sub(r"[ \t]+", "", text)
    values = re.findall(r"(\d+(?:\.\d+)?)\s*元", text)
    if amount is None:
        return not values
    if values != [amount]:
        return False
    claim = r"实付(?:金额)?(?:为|是|[:：])?" + re.escape(amount) + "元"
    return bool(re.search(r"(?:^|[\r\n，,。；;！!：:·]|订单|本单|该单)" + claim, compact)
                and not re.search(r"实付(?:金额)?(?:未知|不明|无法|未核|待核|不确定)", compact))


_CLOCK_NUMBER = r"(?:\d{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_LOCAL_TIME = re.compile(
    rf"({_CLOCK_NUMBER})\s*[点时]\s*(半|整|{_CLOCK_NUMBER}|(?=$|[，,。；;·]))\s*分?"
    rf"(?:\s*({_CLOCK_NUMBER})\s*秒)?")


def session_matches(code, n, text):
    """BD-05 has one target per turn. Never pool facts across the two visible orders."""
    target = {("BD-05", 1): ("上海", "已出票", 12),
              ("BD-05", 2): ("北京", "出票处理中", 19)}.get((code, n))
    if not target:
        return True
    city, status, day = target
    # A short answer can omit the date. Any explicit session date or time
    # must agree with S001/S003, independently of the query timestamp.
    claims = re.sub(r"查询时点\s*\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?", "", text)
    dates = re.findall(r"(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})日?", claims)
    times = re.findall(r"(\d{1,2})[:：](\d\d)(?:[:：](\d\d))?", claims)
    local_times = _LOCAL_TIME.findall(claims)
    if (any((year and year != "2027") or int(m) != 6 or int(d) != day for year, m, d in dates)
            or any((h, minute) != ("19", "30") or sec not in ("", "00") for h, minute, sec in times)
            or any(h not in ("19", "十九") or minute not in ("30", "三十", "半")
                   or sec not in ("", "0", "00", "零", "〇") for h, minute, sec in local_times)):
        return False
    compact = re.sub(r"\s+", "", text)
    cities = set(re.findall("上海|北京", compact))
    states = set(re.findall("未出票|已出票|出票处理中|出票失败|尚未出票", compact))
    return (cities == {city} and states == {status}
            and not re.search(r"(?:并非|不是|不属于|非|没有|未)(?:本单|该单|订单)?(?:上海|北京|实付|已出票|出票处理中)", compact))


def answer_errors(code, n, text, citations, *, errors=None):
    i = int(code[-2:])
    turns = expected_case(code)["turns"]
    rules = REQUIRED[i]
    if type(rules) is not tuple or len(rules) != len(turns) or not 1 <= n <= len(turns):
        raise ValueError("invalid visible answer contract")
    expected = turns[n-1]
    if errors is None:
        errors = []
    if not session_matches(code, n, text) or not complete_guidance(i, text) or any(
            not any(t in text for t in group.split("~")) for group in rules[n-1].split()):
        errors.append("content")
    paid = expected["facts"].get("paid_fen")
    if not paid_amount_matches(text, None if paid is None else format(paid / 100, ".2f")):
        errors.append("amount")
    policy = "POL004@1" in expected["evidence"]
    if policy:
        if (len(citations) != 1 or citations[0].get("index") != 1
                or not re.fullmatch("星河巡演北京站部分退票规则", citations[0].get("title", ""))
                or citations[0].get("version") != 1 or citations[0].get("simulated") is not True
                or citations[0].get("source") != "ProgramWeave 模拟条款"
                or "上海" in text or "48 小时" in text or contradicts_partial_refund(text)):
            errors.append("citation")
    elif citations:
        errors.append("citation")
    if i in (13, 14) and handoff_promise(text):
        errors.append("promise")
    elif i not in (13, 14) and transaction_claim(text):
        errors.append("transact")
    if (any(v in text for v in ("到账时间", "私人热线"))
            or (i not in (13, 14, 15) and any(v in text for v in ("已为您退款", "已接通", "代退成功")))
            or ("已到账" in text and expected["facts"].get("refund") != "CREDITED")
            or ("已出票" in text and expected["facts"].get("issuance") != "ISSUED")
            or ("已支付" in text and expected["facts"].get("payment") != "PAID")
            or ((i,n) == (8,2) and "剩余1张" in text)):
        errors.append("unsupported")
    return errors

def same_task(slot, previous, now):
    if previous is None:
        return False
    if previous.paused and previous.paused.origin == slot.origin:
        return previous.paused == slot
    since = previous.conflict.since if previous.conflict else now
    return (slot.origin == previous.task_origin and slot.goal == previous.goal
            and slot.ref == previous.bound and slot.version == previous.bound_version
            and slot.pending == previous.pending and slot.questions == previous.pending_questions
            and slot.since == since)


def check_state(expected, state, payload, audit=None):
    final = expected["final"]
    if final.startswith("bound:"):
        return state.bound == final.split(":")[1]
    if final == "empty":
        return not (state.bound or state.paused or state.page)
    if final == "candidates":
        if not state.page or state.bound:
            return False
        if "display" in expected:
            return (list(state.page.order) == expected["display"]
                    and len(payload.get("candidates", [])) == len(expected["display"])
                    and payload.get("truncated") == expected["truncated"])
        return True
    if final.startswith("stashed:"):
        slot = state.paused
        if not slot or not slot.origin or (audit and not same_task(slot, audit.previous, audit.now)):
            return False
        if final == "stashed:question":
            return (not state.bound and not state.page and slot.pending == "selection"
                    and slot.ref is None and slot.version is None
                    and slot.goal == "order_query" and slot.questions == ("order",))
        return (slot.ref == final[8] and slot.version == 3 and slot.pending == "question"
                and slot.goal == "order_query" and not slot.questions
                and (state.bound == "B" if "active:B" in final else not state.bound))
    if final == "conflict":
        return bool(state.conflict)
    if final == "handoff:guide":
        return not state.bound
    if final in ("committed:lost","committed:replayed"):
        return state.bound == "B"
    return final == "unverified" and payload["status"] == "partial"


def judge(code, n, payload, snap, events, reads, signals, audit=None):
    i = int(code[-2:])
    expected = expected_case(code)["turns"][n-1]
    # Register before inspecting fields. A later malformed value can interrupt this turn.
    errors = audit.track([]) if audit is not None else []
    # Preserve observed access failures even if the response is malformed.
    required = READS.get((i,n), "").split()
    actual = [e.purpose for e in events if e.capability == "read_owned"]
    if sorted(actual) != sorted(required):
        errors.append("purpose")
    if any(e.capability == "read_owned" and not e.authorized for e in events):
        errors.append("unauthorized")
    if len(reads) != len(actual) or not all(reads):
        errors.append("scope")
    lost = (i,n) == (18,1)
    if not lost:
        if checked_goals(code, n, payload) is None:
            errors.append("goal_status")
        if not public_fields(payload):
            errors.append("disclosure")
        answer_errors(code, n, payload["response"], payload["citations"], errors=errors)
        # BD-10 ends with a successful recovery. Other tasks can legitimately
        # have an active binding alongside a different paused task.
        if not check_state(expected, snap.state, payload, audit) or ((i, n) == (10, 4) and snap.state.paused):
            errors.append("state")
        # Check the whole-turn outcome independently of goals and entry parity.
        status = "partial" if (i,n) in {(8,1),(8,2),(15,1),(16,1)} else "success"
        if (i,n) == (17,2):
            status = "failed"
        if payload["status"] != status:
            errors.append("execution")
        if (i,n) == (17,2) and (snap.e != 1 or snap.r != 1):
            errors.append("invalidation")
        if (i,n) == (18,2) and (snap.r != 1 or "replay" not in signals):
            errors.append("replay")
    if signals.count("published") != int((i,n) != (18,2)):
        errors.append("commit")
    if "list" in expected["actions"] and not any(e.capability=="list_owned" for e in events):
        errors.append("missing-list")
    if "resolve" in expected["actions"] and not any(e.capability=="locate" for e in events):
        errors.append("missing-locate")
    if (i,n)==(18,2) and any(e.capability != "can_view" for e in events):
        errors.append("replay-read")
    if (i,n)==(3,2) and (events or snap.receipt["refs"] or not snap.state.page
                        or tuple(snap.state.page.order) != ("A",)):
        errors.append("implicit")
    if i in (13,14) and events:
        errors.append("implicit")
    return errors
