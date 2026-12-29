"""Pure per-goal decisions. No service, lookup, conversation or free-form input."""
from dataclasses import dataclass
from datetime import datetime

from core.private_context import read_purpose
from ticketing.private.owned import LOCAL


@dataclass(frozen=True)
class Finding:
    purpose: str
    status: str
    text: str


GUIDE = "请到购票平台官方订单页核对相应记录，或联系官方客服。"
LABELS = {"session": "场次", "order_status": "订单状态", "remaining": "剩余张数",
          "quantity": "购买张数", "order": "订单状态", "amount": "实付金额",
          "payment": "支付状态", "issuance": "出票进度", "refund": "退款进度",
          "application": "申请金额", "settlement": "到账情况", "scope": "退票规则", "tickets": "剩余张数"}


def unknown(purpose):
    return f"{LABELS[read_purpose(purpose)]}未知，本次暂时无法核验。" + GUIDE


def money(fen):
    return f"{fen // 100}.{fen % 100:02d} 元"


def decide(goal, purposes, views):
    answers = []
    for purpose in purposes:
        source = read_purpose(purpose)
        rows = [row for row in views if row["purpose"] == source]
        if purpose == "amount" and rows and rows[0].get("state") == "UNPAID":
            answers.append(Finding(purpose, "completed", "平台记录显示未支付。"))
        elif (purpose == "amount" and rows and rows[0].get("state") == "PAID"
              and "paid_fen" in rows[0]):
            answers.append(Finding(purpose, "completed", "实付" + money(rows[0]["paid_fen"]) + "。"))
        elif purpose == "payment" and rows:
            text = {"PAID": "已支付。", "UNPAID": "未支付，请核对支付渠道或官方订单页。"}[rows[0]["state"]]
            answers.append(Finding(purpose, "completed", "平台记录显示" + text))
        elif purpose == "issuance" and rows:
            text = {"ISSUED": "已出票", "PROCESSING": "出票处理中", "FAILED": "出票失败"}[rows[0]["state"]]
            answers.append(Finding(purpose, "completed", text + "。"))
        elif source in {"refund", "application", "settlement"} and rows:
            answers.append(refund(purpose, rows, views))
        elif purpose == "scope" and rows:
            answers.append(Finding(purpose, "policy", ""))
        elif purpose in {"tickets", "remaining"}:
            answers.append(ticket_check(purpose, views))
        elif purpose == "quantity" and rows:
            total = sum(row["quantity"] for row in rows)
            answers.append(Finding(purpose, "completed", f"共购买{total}张。"))
        elif purpose == "session" and rows:
            answers.append(Finding(purpose, "completed", ""))
        elif purpose in {"order", "order_status"} and rows:
            state = {"OPEN": "有效", "CANCELLED": "已取消"}[rows[0]["order_state"]]
            answers.append(Finding(purpose, "completed", f"订单状态为{state}。"))
        else:
            answers.append(Finding(purpose, "unverified", unknown(purpose)))
    return tuple(answers)


class Billing:
    role = "billing"

    async def receive(self, goal, views):
        # Legacy dispatch expects an acknowledgement, never an answer.
        return None

    async def answer(self, goal, purposes, views):
        return decide(goal, purposes, views)


def refund(purpose, rows, views):
    if len(rows) > 1:
        return Finding(purpose, "clarify", "有多笔退款，具体记录未知，请在官方订单页确认要核对哪一笔。")
    row, = rows
    if purpose == "application":
        if "requested_fen" in row:
            return Finding(purpose, "completed", "退款申请金额" + money(row["requested_fen"]) + "。")
        return Finding(purpose, "unverified", unknown(purpose))
    state = row.get("state")
    if state in {"APPLIED", "PROCESSING", "FAILED"}:
        text = {"APPLIED": "已申请退款", "PROCESSING": "退款处理中", "FAILED": "退款失败"}[state]
        return Finding(purpose, "completed", text + "，尚未核实到账。" if read_purpose(purpose) == "settlement" else text + "。")
    settlement = [v for v in views if v["purpose"] == "settlement"]
    if state == "CREDITED" and len(settlement) == 1:
        proof, = settlement
        if (proof.get("state") == state and proof.get("credit_source") == "mock_settlement"
                and proof.get("credited_at") and "credited_fen" in proof):
            text = "退款已到账"
            if purpose in {"credit_detail", "credit_amount"}:
                text += " " + money(proof["credited_fen"])
            if purpose in {"credit_detail", "credit_time"}:
                at = datetime.fromisoformat(proof["credited_at"]).astimezone(LOCAL)
                text += f"，到账时间 {at:%Y-%m-%d %H:%M:%S}（北京时间）"
            return Finding(purpose, "completed", text + "。")
    return Finding(purpose, "unverified", unknown(purpose))


def ticket_check(purpose, views):
    rows = [v for v in views if v["purpose"] == "tickets"]
    if not rows:
        return Finding(purpose, "clarify", "请确认继续核对这笔订单的退票条件。")
    for field, label in (("ticket_type", "票种"), ("quantity", "购买数量"),
                         ("refunded_qty", "已退数量"), ("pending_refund_qty", "处理中数量")):
        if any(field not in row for row in rows):
            return Finding(purpose, "unverified", label + "未知，无法确定剩余张数。" + GUIDE)
    if len({r["ticket_type"] for r in rows}) != 1:
        return Finding(purpose, "clarify", "有多种票，请先确认要核对的票种。" + GUIDE)
    count = sum(r["quantity"] - r["refunded_qty"] - r["pending_refund_qty"] for r in rows)
    if purpose == "remaining":
        return Finding(purpose, "completed", f"扣除已退及处理中的票后，剩余{count}张。")
    if count < 1:
        return Finding(purpose, "unverified", "没有剩余票数。" + GUIDE)
    return Finding(purpose, "check_scope", "")


def refund_terms(requested, views):
    """Apply the normalized request only to complete, single-type ticket rows."""
    rows = [v for v in views if v["purpose"] == "tickets"]
    total = sum(r["quantity"] for r in rows)
    count = total - sum(r["refunded_qty"] + r["pending_refund_qty"] for r in rows)
    ask = Finding("tickets", "clarify", "请确认退票张数，以及要核对整单退票还是部分退票。")
    if not requested:
        return ask, None
    qty = requested.count
    if qty and qty > count:
        return Finding("tickets", "clarify", f"退票张数超过剩余{count}张，请重新确认。"), None
    if requested.scope == "full" and count != total:
        return ask, None
    if qty is None and requested.scope != "full":
        return ask, None
    if count == 1 and requested.scope != "full":
        return ask, None
    scope = "full" if qty is None or qty == total else "partial"
    if requested.scope and requested.scope != scope or qty == count < total:
        return ask, None
    if not all(any(v["purpose"] == part for v in views) for part in ("scope", "payment", "issuance")):
        return Finding("tickets", "unverified", "退票条件尚未核实。" + GUIDE), None
    if scope == "full":
        text = f"核对整单退票，共{total}张。"
    else:
        text = "退一张属于部分退票。" if qty == 1 else f"退{qty}张属于部分退票。"
    return Finding("tickets", "policy", text), scope
