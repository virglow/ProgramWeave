"""模板和支付安全规则由代码持有。文件只能选择已批准的步骤。"""
import re
from time import perf_counter

from core.technical import SCENES, SYMPTOMS, TechnicalClue

from .contracts import Advice, ELIGIBLE_GOALS, Skill, Snapshot
from .matcher import match

_PAYMENT = ("check_payment_record", "avoid_duplicate_payment")
_TEXT = {
    "check_payment_record": "请先核对支付渠道的交易记录。",
    "avoid_duplicate_payment": "在确认结果前请勿再次付款，避免重复支付。",
    "check_network": "请检查网络连接是否稳定。",
    "refresh_page": "可刷新页面，或关闭后重新打开。",
    "check_login_status": "请检查登录状态，必要时从官方入口重新登录。",
    "check_sms_delivery": "请检查手机信号、短信拦截设置，等待倒计时结束后再获取验证码。",
    "contact_official_support": "如问题持续，请联系购票平台官方客服。",
    "list_services": "可以查询演出场次、票档、开售时间和场馆信息，也可以咨询公开票务规则或页面问题。",
    "explain_limits": "目前无法核验实时余票、个人订单和支付结果，也无法代购或办理退款。",
}


def _clue(goal, clues):
    relevant = [c for c in clues if c.goal == goal]
    # 同一目标只能执行一次。多个故障并存时优先保护支付场景。
    chosen = next((c for c in relevant if c.scene == "支付页面"), None)
    if not chosen:
        chosen = next(iter(relevant), TechnicalClue(goal, "", "", ()))
    return TechnicalClue(goal, chosen.scene if chosen.scene in SCENES else "",
                         chosen.code if re.fullmatch("[45][0-9]{2}", chosen.code) else "",
                         tuple(s for s in SYMPTOMS if any(s in c.symptoms for c in relevant)))


def _describe(clue):
    subject = "登录" if clue.goal == "technical_login" else clue.scene or "页面"
    code = f"（HTTP {clue.code}）" if clue.code else ""
    return f"{subject}出现异常{code}。"


def render(skill: Skill, clue: TechnicalClue, limit: int):
    steps = list(_PAYMENT) if clue.scene == "支付页面" else []
    matched = set(clue.symptoms).intersection(skill.symptoms)
    for step in skill.steps:
        if step == "check_sms_delivery" and "收不到验证码" not in matched:
            continue
        if step in {"refresh_page", "check_network"} and clue.symptoms and not matched:
            continue
        if step not in steps:
            steps.append(step)
    steps = steps[:limit]
    text = "".join(_describe(clue) if s == "describe_error" else _TEXT[s] for s in steps)
    return text, steps


def fallback(clue):
    if clue.goal == "service_guide":
        return _TEXT["list_services"] + _TEXT["explain_limits"]
    if clue.scene == "支付页面":
        return "".join(_TEXT[s] for s in _PAYMENT) + _describe(clue) + _TEXT["contact_official_support"]
    check = "check_login_status" if clue.goal == "technical_login" else "check_network"
    return _describe(clue) + _TEXT[check] + _TEXT["contact_official_support"]


class SkillTurn:
    def __init__(self, snapshot: Snapshot, request_id: str):
        self.snapshot = snapshot
        self.request_id = request_id
        self.events = []

    def advise(self, role, goals, clues):
        if role != "general":
            return ()
        return tuple(self._guide(role, _clue(goal, clues)) for goal in dict.fromkeys(goals)
                     if goal in ELIGIBLE_GOALS)

    def _guide(self, role, clue):
        started = perf_counter()
        skill, steps, reason = None, [], ""
        try:
            skill = match(self.snapshot, role, clue)
            if not skill:
                reason = "no_match" if self.snapshot.enabled else "disabled"
            elif clue.scene == "支付页面" and skill.skill_id != "payment_troubleshooting":
                # 支付指引缺失时不能降级到普通页面的刷新建议。
                skill, reason = None, "payment_skill_unavailable"
            else:
                limit = min(self.snapshot.max_steps, skill.max_steps)
                if clue.scene == "支付页面" and limit < len(_PAYMENT):
                    reason = "step_limit"
                else:
                    text, steps = render(skill, clue, limit)
                    if not text or steps == ["describe_error"]:
                        reason = "no_applicable_steps"
        except Exception:
            reason = "execution_error"
        if reason:
            text, steps = fallback(clue), []
        if clue.goal == "technical_login":
            text += "请勿透露密码或验证码。"
        self.events.append({
            "request_id": self.request_id, "role": role, "goal": str(clue.goal),
            "skill_id": skill.skill_id if skill else "", "skill_version": skill.version if skill else "",
            "matched_scene": clue.scene, "executed_steps": steps,
            "status": "fallback" if reason else "success", "fallback_reason": reason,
            "latency_ms": round((perf_counter() - started) * 1000, 4),
        })
        return Advice(str(clue.goal), text)
