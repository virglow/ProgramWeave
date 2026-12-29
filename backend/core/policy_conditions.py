"""只保留当前公开政策问题的语义。用户原话、数量和证据都不进入持久状态。"""
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from core.intent_schema import TicketIntent as I
from core.intent_rules import policy_question

REFUND_GOALS = {I.REFUND_RULE, I.REFUND_FEE_RULE}


class PolicyConditions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    refund_scope: Literal["full", "partial"] | None = None
    subject: Literal["general", "passport", "purchase_limit", "child_ticket", "entry_document",
                     "entry_time", "postponement", "entry_time_change", "advance_time",
                     "cancellation", "identity_document", "ticket_collection", "order_cancellation"] = "general"
    evaluation_mode: Literal["rule", "session_condition"] = "rule"


_SUBJECTS = {
    I.REAL_NAME_RULE: (("护照", "passport"), ("证件", "identity_document")),
    I.PURCHASE_RULE: (("儿童|小朋友|孩子", "child_ticket"), ("取消|撤销", "order_cancellation"),
                      ("限购|几张|多少张", "purchase_limit")),
    I.ENTRY_RULE: (("护照", "passport"), ("几点|时间|迟到|开场后|停止检票", "entry_time"),
                   ("证件|身份证", "entry_document")),
    I.TICKET_CREDENTIAL: (("取票|二维码|入场码", "ticket_collection"),),
    I.EVENT_CHANGE: (("检票.{0,8}(调整|变更)", "entry_time_change"),
                     ("延期|推迟|改期", "postponement"), ("取消|停演", "cancellation")),
    I.REFUND_RULE: (("提前|小时|时间要求", "advance_time"),),
}


def policy_conditions(goal, entities, message, *, previous_goal=None, previous=None):
    message = policy_question(goal, message)
    same = previous and previous_goal == goal
    scope = None
    if goal in REFUND_GOALS:
        if len(entities.get("refund_scope", ())) == 1:
            scope = entities["refund_scope"][0]
        elif (previous and previous_goal in REFUND_GOALS and not entities.get("refund_conflict")
              and not re.search("一般退票|所有退票|通用退票", message)):
            scope = previous.refund_scope
    subject = next((value for pattern, value in _SUBJECTS.get(goal, ()) if re.search(pattern, message)), None)
    if not subject and same and not re.search("一般|通用|规定|规则|整单退|部分退|实名|入场|检票|限购", message):
        subject = previous.subject
    mode = "rule"
    if goal in REFUND_GOALS:
        if re.search("规定|规则|要求提前|需要提前|提前多久|怎么收|怎么算|费率", message):
            mode = "rule"
        elif (re.search("现在|还能|还够|满足|这场|那场", message)
              or any(entities.get(k) for k in ("date", "month_day", "relative_date", "candidate_index"))):
            mode = "session_condition"
        elif same:
            mode = previous.evaluation_mode
    return PolicyConditions(refund_scope=scope, subject=subject or "general", evaluation_mode=mode)
