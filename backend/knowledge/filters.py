"""范围来自已核验的 PolicyQuery。索引过滤和快照复核使用同一份业务时钟。"""
from dataclasses import dataclass
from datetime import datetime, timezone

from core.intent_schema import TicketIntent as I
from knowledge.query import PolicyQuery, build_query

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def micros(instant):
    delta = instant - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def scope_key(item):
    if item.station_id:
        return f"station/{item.program_id}/{item.station_id}"
    return f"program/{item.program_id}" if item.program_id else "platform"


def metadata(chunk, digest):
    return dict(chunk_id=chunk.chunk_id, document_id=chunk.document_id, rule_id=chunk.rule_id,
                scope_level=chunk.scope_level, scope_key=scope_key(chunk), program_id=chunk.program_id or "-",
                station_id=chunk.station_id or "-", policy_type=chunk.policy_type, version=chunk.version,
                effective_from_us=micros(chunk.effective_from), effective_to_us=micros(chunk.effective_to),
                session_restricted=bool(chunk.applicable_session_ids), corpus_digest=digest,
                fee_scope=getattr(chunk.conditions, "refund_scope", "-"))


@dataclass(frozen=True)
class Group:
    key: str
    kind: str
    eligible: frozenset[str]
    where: dict


def _validate(query, corpus):
    # 再校验对象，包括通过 model_copy 绕过的字段。仅接受系统生成的规范查询文本。
    if not isinstance(query, PolicyQuery) or PolicyQuery.model_validate(query.model_dump()) != query:
        raise ValueError("无效查询")
    s = query.scope
    program = corpus.program_names[s.program_id] if s.program_id else ""
    parent, station = corpus.station_parents[s.station_id] if s.station_id else (s.program_id, "")
    if parent != s.program_id or s.session_id and (
            corpus.session_parents[s.session_id] != (s.station_id, s.session_start_at)):
        raise ValueError("目录归属错误")
    if not s.program_id and query.goal != I.REAL_NAME_RULE:
        raise ValueError("缺少演出")
    if not s.station_id and query.goal in {I.REFUND_RULE, I.REFUND_FEE_RULE, I.RESCHEDULE_RULE}:
        raise ValueError("缺少站点")
    for chunk in corpus.chunks:
        if (chunk.policy_type in query.policy_types and chunk.program_id == s.program_id
                and chunk.effective_from <= s.as_of < chunk.effective_to):
            if chunk.station_id and not s.station_id:
                raise ValueError("缺少可能影响结论的站点")
            if chunk.station_id == s.station_id and chunk.applicable_session_ids and not s.session_id:
                raise ValueError("缺少公告适用场次")
    if query != build_query(query.goal, query.conditions, s, program_name=program, station_name=station):
        raise ValueError("查询文本与目录不一致")


def plan(query, corpus):
    _validate(query, corpus)
    s = query.scope
    levels = ["platform"]
    if s.program_id:
        levels.append(f"program/{s.program_id}")
    if s.station_id:
        levels.append(scope_key(s))
    groups = []
    boundaries = set()
    now = micros(s.as_of)
    kinds = query.policy_types
    if query.goal == I.REFUND_FEE_RULE and not query.conditions.refund_scope:
        # 费率条款依赖特定退票条件。只扩展可信条款的前提，不能据此认定用户要整单退。
        fees = {c.conditions.refund_scope for c in corpus.chunks if c.policy_type == "refund_fee"
                and scope_key(c) in levels and c.effective_from <= s.as_of < c.effective_to
                and (not c.applicable_session_ids or s.session_id in c.applicable_session_ids)}
        if len(fees) > 1:
            raise ValueError("手续费需要明确退票范围")
        if fees:
            kinds = (*kinds, next(iter(fees)) + "_refund")
    for kind in kinds:
        fee = query.conditions.refund_scope if kind == "refund_fee" else None
        for level in levels:
            chunks = [c for c in corpus.chunks if c.policy_type == kind and scope_key(c) == level
                      and (not fee or c.conditions.refund_scope == fee)]
            allowed = [c.chunk_id for c in chunks if s.session_id in c.applicable_session_ids]
            unrestricted = {"session_restricted": False}
            where = [{"corpus_digest": corpus.corpus_digest}, {"scope_key": level}, {"policy_type": kind},
                     {"effective_from_us": {"$lte": now}}, {"effective_to_us": {"$gt": now}},
                     {"$or": [unrestricted, {"chunk_id": {"$in": allowed}}]} if allowed else unrestricted]
            if fee:
                where.append({"fee_scope": fee})
            for c in chunks:
                boundaries.update((micros(c.effective_from), micros(c.effective_to)))
            eligible = frozenset(c.chunk_id for c in chunks if c.effective_from <= s.as_of < c.effective_to
                                 and (not c.applicable_session_ids or s.session_id in c.applicable_session_ids))
            groups.append(Group(level, kind, eligible, {"$and": where}))
    # 任一相关条款开始或结束都会划分新区间，包括当前尚未生效的站点例外。
    window = (max((t for t in boundaries if t <= now), default=None),
              min((t for t in boundaries if t > now), default=None))
    return tuple(groups), window
