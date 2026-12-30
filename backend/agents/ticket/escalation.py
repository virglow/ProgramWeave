"""A local handoff role with no tools, identifiers or free-form messages."""
OFFICIAL = "请从购票平台官方订单页查找客服入口。"
FIELDS = {
    "reason_code": {"manual_review": "本次记录需要人工核验"},
    "reported": {"not_received": "用户反馈暂未收到票", "charged": "用户反馈已扣款",
                 "not_issued": "用户反馈未出票"},
    "verified": {
        "issued": "平台已出票", "issuing": "平台出票处理中", "issue_failed": "平台出票失败",
        "paid": "平台已支付", "unpaid": "平台未支付", "applied": "已申请退款",
        "refunding": "退款处理中", "refund_failed": "退款失败", "credited": "退款已到账",
    },
    "gap": {"issuance": "出票状态待核实", "payment": "支付状态待核实", "refund": "退款进度待核实",
            "delivery": "仍需核对收票情况及取票方式", "charge": "仍需核对扣款与平台记录的差异",
            "issue_difference": "仍需核对出票记录与反馈的差异",
            "payment_issuance": "支付与出票记录的差异待核实"},
}


def valid(views):
    if not views or any(type(v) is not str or v not in FIELDS.get(k, ())
                        for row in views for k, v in row.items()):
        return False
    values = [value for row in views for value in row.values()]
    unique = set(values)
    if len(unique) != len(values) or (len(views) > 1 and not all(views)):
        return False
    for group in ({"issuance", "issued", "issuing", "issue_failed"},
                  {"payment", "paid", "unpaid"},
                  {"refund", "applied", "refunding", "credited", "refund_failed"}):
        if len(unique & group) > 1:
            return False
    return (("delivery" not in unique or {"not_received", "issued"} <= unique)
            and ("charge" not in unique or {"charged", "unpaid"} <= unique)
            and ("issue_difference" not in unique or {"not_issued", "issued"} <= unique)
            and ("payment_issuance" not in unique or {"paid", "issue_failed"} <= unique
                 or {"unpaid", "issued"} <= unique)
            and ("manual_review" not in unique or any("verified" in row for row in views)))


def summarize(views):
    return tuple(dict.fromkeys((key, row[key]) for key in FIELDS for row in views if key in row))


class Escalation:
    role = "escalation"

    async def receive(self, goal, views):
        return summarize(views) if valid(views) else None


def render(goals, summary, channel):
    purpose = "希望投诉" if goals.get("complaint") == "completed" else "希望人工协助"
    lines = ["我无法直接接通人工客服。"]
    if ["reason_code", "manual_review"] not in summary or goals.get("complaint") == "completed":
        lines.append("用户" + purpose + ("。" if summary else "，具体事项待补充。"))
    for key, value in summary:
        prefix = "本次查询显示" if key == "verified" else ""
        lines.append(prefix + FIELDS[key][value] + "。")
    path = OFFICIAL if not channel else ("【演示】" if channel["demo"] else "") + channel["text"] + "。"
    return "\n".join([*lines, path])


REASONS = {
    "billing_timeout": "本次查询超时，暂时无法核验。",
    "billing_unavailable": "本次查询暂时无法完成。",
    "handoff_unavailable": "暂时无法生成交接摘要，当前无法直接接通人工客服。",
}


class SafeGeneral:
    role = "general"

    async def receive(self, goal, views):
        # The dedicated fallback does not accept ordinary routing assignments.
        return None

    async def guide(self, view):
        if type(view) is dict and set(view) == {"reason_code"}:
            return REASONS.get(view["reason_code"])
        return None
