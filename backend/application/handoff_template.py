"""Formal handoff projection. The same allowlisted text is displayed and copied."""
from hashlib import sha256

from agents.ticket.escalation import FIELDS, OFFICIAL, valid
from application.private_receipt import Stop, encode


VERSION = "v1"
REASONS = {
    "requested": "用户主动要求人工协助",
    "complaint": "用户提出投诉",
    "conflict": "用户反馈与平台记录存在差异",
    "manual_review": "平台记录需要人工核验",
    "timeout": "本次查询超时，部分信息尚未核实",
}


def bind(receipt):
    """Pin after channel selection, before the single atomic publication."""
    receipt["template_version"] = VERSION
    receipt["summary_digest"] = sha256(encode(_project(receipt)).encode()).hexdigest()


def render(receipt):
    summary = _project(receipt)
    if (receipt.get("template_version") != VERSION or
            receipt.get("summary_digest") != sha256(encode(summary).encode()).hexdigest()):
        raise Stop(409, "answer_unavailable")
    return summary


def _project(receipt):
    trigger = receipt["handoff_trigger"]
    pairs = receipt.get("summary", [])
    if trigger not in REASONS or not valid([{k: v} for k, v in pairs] or [{}]):
        raise Stop(409, "answer_unavailable")

    def labels(field):
        return [FIELDS[k][v] for k, v in pairs if k == field]

    channel = receipt.get("channel")
    path = OFFICIAL if not channel else ("【演示】" if channel["demo"] else "") + channel["text"] + "。"
    goals = receipt.get("goal_status", {})
    purpose = ("投诉处理" if goals.get("complaint") == "completed" else
               "人工协助" if goals.get("human_handoff") == "completed" else "核验订单异常")
    reason = REASONS[trigger]
    step = "请通过官方订单页联系平台客服，补充具体诉求并核对相关记录。"
    gaps = {value for field, value in pairs if field == "gap"}
    if trigger == "conflict" and "payment_issuance" in gaps:
        reason = "平台支付与出票状态不一致"
    elif gaps and trigger in {"requested", "complaint"}:
        reason += "，相关状态尚未核实"
    if "issuance" in gaps:
        step = "请通过官方订单页复查出票进度，仍无法确认时联系平台客服核验。"
    elif "payment_issuance" in gaps:
        step = "请通过官方订单页联系平台客服，核对支付与出票记录。"
    elif gaps & {"delivery", "issue_difference"}:
        step = "请通过官方订单页核对出票记录与取票方式，仍有差异时联系平台客服。"
    elif gaps & {"payment", "charge"}:
        step = "请核对官方订单页支付记录，仍有差异时联系平台客服。"
    elif "refund" in gaps:
        step = "请通过官方订单页复查退款进度，仍无法确认时联系平台客服。"
    result = dict(version=VERSION, trigger=trigger, purpose=purpose, reported=labels("reported"),
                  verified=labels("verified"), gaps=labels("gap"), reason=reason, next_step=step,
                  channel=path)
    lines = ["交接摘要（未接通人工，未建单）", "诉求：" + purpose]
    for label, key in (("用户自述", "reported"), ("已核实", "verified"), ("待核实", "gaps")):
        if result[key]:
            lines.append(label + "：" + "，".join(result[key]))
    lines.extend(("原因：" + reason, "建议下一步：" + step, "渠道：" + path))
    return dict(result, copy_text="\n".join(lines))
