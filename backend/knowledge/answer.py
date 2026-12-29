"""只把本轮已核验的结构化事实转换为带来源的公开回答。"""
from datetime import timedelta, timezone
from decimal import Decimal

from core.intent_schema import TicketIntent
from knowledge.answer_contracts import PolicyAnswer, PolicyCitation, PolicyStatement
from knowledge.contracts import Fee, Permission, PurchaseLimit, Refund, TYPE_NAMES
from knowledge.evidence import EvidenceDecision
from knowledge.query import PolicyQuery

_EAST = timezone(timedelta(hours=8))


def _time(value):
    at = value.astimezone(_EAST)
    return at.strftime("%Y-%m-%d %H:%M:%S" if at.second or at.microsecond else "%Y-%m-%d %H:%M")


def _remaining(seconds):
    if seconds < 0:
        return "已过开演时间"
    if seconds == 0:
        return "已到开演时间"
    hours, rest = divmod(int(seconds), 3600)
    minutes, rest = divmod(rest, 60)
    parts = [f"{v} {unit}" for v, unit in ((hours, "小时"), (minutes, "分"), (rest, "秒")) if v]
    return "距离开演还剩 " + (" ".join(parts) if parts else "不足 1 秒")


def _refund(finding):
    cond = finding.conditions
    label = TYPE_NAMES[finding.policy_type]
    if not cond.allowed:
        return f"不支持{label}。"
    rule = f"支持{label}，要求距离开演不少于 {cond.min_hours} 小时。"
    if finding.eligible is None:
        return rule
    result = "满足" if finding.eligible else "不满足"
    return (f"{rule}该场次于 {_time(finding.session_start_at)} 开演，"
            f"申请截止时间为 {_time(finding.deadline_at)}（北京时间）。"
            f"{_remaining(finding.remaining_seconds)}，当前{result}该时间要求。")


def _text(finding):
    kind, cond, facts = finding.policy_type, finding.conditions, finding.facts
    if isinstance(cond, Refund):
        return _refund(finding)
    if isinstance(cond, Fee):
        label = "整单" if cond.refund_scope == "full" else "部分"
        rate = Decimal(cond.rate_bps) / 100
        return f"符合{label}退票条件时，按可退票款的 {rate}% 收取手续费。"
    if isinstance(cond, PurchaseLimit):
        return f"每个有效身份证件限购 {cond.limit_per_id} 张。"
    if isinstance(cond, Permission):
        verb = "支持" if cond.allowed else "不支持"
        if kind == "attendee_change":
            return f"购票成功后{verb}修改观演人。"
        if kind == "reschedule":
            return f"{verb}改签或更换场次。"
    if facts:
        if kind == "real_name" and facts.real_name_required:
            return "购票需要实名。"
        if kind == "entry" and facts.valid_identity_required:
            return "入场须携带有效身份证件。"
        if kind == "ticket_credential" and facts.credential == "electronic" and facts.paper_exchange_required is False:
            return "使用电子票入场，无需兑换纸票。"
        if kind == "event_change" and facts.entry_start_at:
            return f"该场次的检票开始时间调整至 {_time(facts.entry_start_at)}（北京时间）。"
    raise ValueError("没有对应的已核验模板")


def _citation(index, ref):
    return PolicyCitation(index=index, document_id=ref.document_id, chunk_id=ref.chunk_id,
                          title=ref.title, source=ref.source, version=ref.version, scope_level=ref.scope_level,
                          program_id=ref.program_id, station_id=ref.station_id, evidence_role=ref.evidence_role,
                          simulated=ref.simulated)


def _notice(query, decision):
    if decision.status == "conflict":
        return "当前适用的政策条款存在冲突，建议向购票平台官方客服核实。"
    if decision.status != "unverified":
        return ""
    if query.conditions.subject == "passport":
        return "目前的适用政策不足以确认能否使用护照，请向购票平台核对支持的证件类型。"
    if "missing_prerequisite" in decision.reason_codes:
        return "目前缺少对应的退票条件，暂时无法确认适用的手续费规则。"
    if query.goal == TicketIntent.REFUND_FEE_RULE:
        return "没有足够的适用政策证据，暂时无法确认退票手续费规则。"
    return "没有足够的适用政策证据，暂时无法确认具体规则。"


class PolicyAnswerBuilder:
    @staticmethod
    def build(query: PolicyQuery, decision: EvidenceDecision) -> PolicyAnswer:
        if (decision.goal != query.goal or decision.conditions != query.conditions
                or decision.scope != query.scope or decision.as_of != query.scope.as_of):
            raise ValueError("判断与当前查询不一致")
        status = {"supported": "completed", "conflict": "unverified"}.get(decision.status, decision.status)
        common = dict(goal=query.goal, status=status, missing_fields=decision.missing_fields,
                      reason_codes=decision.reason_codes, retryable=decision.retryable, degraded=decision.degraded)
        if status != "completed":
            return PolicyAnswer(**common, notice=_notice(query, decision))

        refs = {r.chunk_id: r for r in decision.evidence if r.evidence_role != "overridden"}
        statements, citations = [], {}
        for finding in decision.findings:
            ids = finding.citations
            if not ids or len(set(ids)) != len(ids) or not set(ids) <= refs.keys():
                raise ValueError("缺少有效引用")
            main = refs[ids[0]]
            if main.policy_type != finding.policy_type or main.conditions != finding.conditions:
                raise ValueError("结论与依据不匹配")
            if isinstance(finding.conditions, Fee):
                prerequisites = [s for s in statements if s.policy_type == finding.conditions.refund_scope + "_refund"]
                if len(prerequisites) != 1 or not set(prerequisites[0].citation_ids) <= set(ids):
                    raise ValueError("费率缺少已引用的退票前提")
            for key in ids:
                ref = refs[key]
                scope = query.scope
                if (ref.program_id and scope.program_id != ref.program_id
                        or ref.station_id and scope.station_id != ref.station_id
                        or ref.applicable_session_ids and scope.session_id not in ref.applicable_session_ids
                        or not ref.effective_from <= scope.as_of < ref.effective_to):
                    raise ValueError("引用范围或时效不符")
                if key not in citations:
                    citations[key] = _citation(len(citations) + 1, ref)
            label = "平台" if main.scope_level == "platform" else query.program_name
            if main.station_id:
                label += query.station_name
            if finding.policy_type == "refund_fee":
                label = ""
            elif finding.policy_type in {"event_change", "attendee_change", "entry", "ticket_credential", "purchase_limit"}:
                label = f"在{label}，"
            statements.append(PolicyStatement(statement_id=f"{query.goal.value}-{len(statements) + 1}",
                                               policy_type=finding.policy_type, text=label + _text(finding),
                                               citation_ids=ids))
        if not statements or refs.keys() != citations.keys():
            raise ValueError("证据链不完整")
        return PolicyAnswer(**common, statements=tuple(statements), citations=tuple(citations.values()))


class CitationList:
    """每次合成独立分配编号。跨目标重复使用时，主证据优先于前提。"""
    def __init__(self):
        self.entries = {}

    def render(self, answer):
        for ref in answer.citations:
            existing = self.entries.get(ref.chunk_id)
            if not existing:
                self.entries[ref.chunk_id] = ref.model_copy(update={"index": len(self.entries) + 1})
            elif ref.evidence_role == "primary":
                self.entries[ref.chunk_id] = ref.model_copy(update={"index": existing.index})
        for statement in answer.statements:
            indices = sorted(self.entries[k].index for k in statement.citation_ids)
            yield statement.text + "".join(f"[{n}]" for n in indices)

    def sources(self):
        if self.entries:
            yield "政策依据（模拟政策）"
            for ref in self.entries.values():
                yield f"[{ref.index}] {ref.title}（{ref.source}，版本 {ref.version}）"
