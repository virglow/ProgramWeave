"""描述性条款的受控事实。仅在装配快照时读取独立声明，不参与向量索引。"""
import hashlib
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import Literal, Mapping

from pydantic import AwareDatetime, Field

from knowledge.contracts import Descriptive, FrozenModel
from knowledge.corpus import ROOT, _decode
from knowledge.index import digest

SEMANTICS = ROOT.parent / "semantics/v1.jsonl"


class Facts(FrozenModel):
    real_name_required: bool | None = None
    valid_identity_required: bool | None = None
    credential: Literal["electronic"] | None = None
    paper_exchange_required: bool | None = None
    entry_start_at: AwareDatetime | None = None


class Declaration(FrozenModel):
    schema_version: int = Field(ge=1, le=1)
    chunk_id: str
    policy_type: str
    version: int = Field(gt=0)
    content_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    supported_subjects: tuple[str, ...]
    facts: Facts


@dataclass(frozen=True)
class SemanticContract:
    declarations: Mapping[str, Declaration]
    digest: str


_TEMPLATES = {
    "real_name": ("实名购票", ("general",), Facts(real_name_required=True)),
    "entry": ("入场须携带有效身份证件。", ("general", "entry_document"), Facts(valid_identity_required=True)),
    "ticket_credential": ("使用电子票入场，无需兑换纸票。", ("general",),
                          Facts(credential="electronic", paper_exchange_required=False)),
}


def _template(chunk, declaration, corpus):
    if chunk.policy_type != "event_change":
        return _TEMPLATES.get(chunk.policy_type)
    at = declaration.facts.entry_start_at
    if not at or at.second or at.microsecond or at.utcoffset() != timedelta(hours=8):
        return None
    if not chunk.applicable_session_ids or any(
            corpus.session_parents[sid][1].date() != at.date() for sid in chunk.applicable_session_ids):
        return None
    text = f"{at.year} 年 {at.month} 月 {at.day} 日场次的检票开始时间调整至 {at:%H:%M}。"
    return text, ("entry_time_change",), Facts(entry_start_at=at)


def load_semantics(corpus, path=SEMANTICS):
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        _decode(line)  # 严格拒绝重复键，再按 JSON 类型解析带时区的时间。
        row = Declaration.model_validate_json(line)
        chunk = corpus.by_id.get(row.chunk_id)
        if (not chunk or row.chunk_id in rows or not isinstance(chunk.conditions, Descriptive)
                or (row.policy_type, row.version) != (chunk.policy_type, chunk.version)
                or row.content_sha256 != hashlib.sha256(chunk.content.encode()).hexdigest()
                or (chunk.content, row.supported_subjects, row.facts) != _template(chunk, row, corpus)):
            raise ValueError("描述性声明与已校验的政策不符")
        rows[row.chunk_id] = row
    return SemanticContract(MappingProxyType(rows), digest(
        [rows[k].model_dump(mode="json") for k in sorted(rows)]))
