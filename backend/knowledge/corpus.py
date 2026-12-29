"""一次构建完整的只读快照，不加载评测答案，不依赖索引或在线服务。"""
import hashlib
import json
from pathlib import Path
from types import MappingProxyType

from ticketing.seed import SEEDS, instant

from .contracts import TYPE_NAMES, CorpusSnapshot, Manifest, PolicyChunk
from .validation import validate_corpus

ROOT = Path(__file__).resolve().parents[2] / "datasets/ticketing/knowledge/v1"
_SEARCH_VERSION = "policy-text-v1"


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复 JSON 键")
    return obj


def _invalid(value):
    raise ValueError(f"非法数值 {value}")


def _decode(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid)


def _read(path):
    try:
        return _decode(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path.name}: {exc}") from exc


def _digest(data):
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _catalog(seeds, manifest):
    # 读取范围定位需要的字段。票价与订单、评测标注不参与政策快照。
    fields = {"programs": ("program_id", "name"), "stations": ("station_id", "program_id", "city", "station_name"),
              "sessions": ("session_id", "station_id", "start_at")}
    catalog = {}
    for table, keys in fields.items():
        rows = _read(seeds / f"{table}.json")
        if not isinstance(rows, list) or len(rows) != manifest["counts"].get(table):
            raise ValueError(f"{table} 数据量与种子清单不符")
        entries = catalog[table] = {}
        for row in rows:
            if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k].strip() for k in keys):
                raise ValueError(f"{table} 缺失或无效的目录字段")
            code = row[keys[0]]
            if code in entries:
                raise ValueError(f"{table} 编号重复 {code}")
            if table == "stations" and row["program_id"] not in catalog["programs"]:
                raise ValueError(f"{code} 站点所属项目不存在")
            if table == "sessions":
                instant(row["start_at"])
                if row["station_id"] not in catalog["stations"]:
                    raise ValueError(f"{code} 所属站点不存在")
            entries[code] = {k: row[k] for k in keys}
    return catalog


def _base_chunk(raw, catalog):
    """仅适配 v1 旧格式。同一站点的两代部分退票条款共享规则编号。"""
    row = raw.copy()
    kind = row["policy_type"]
    if kind not in ("real_name", "entry", "partial_refund"):
        raise ValueError("未知旧版政策类型")
    pid, sid = row["program_id"], row["station_id"]
    name = catalog["programs"][pid]["name"] if pid else "平台"
    if sid:
        name += catalog["stations"][sid]["station_name"]
    prefix = "-".join(filter(None, (pid, sid))) or "PLATFORM"
    conditions = {}
    if kind == "partial_refund":
        conditions = {"allowed": row.pop("partial_allowed"), "min_hours": row.pop("min_hours")}
    return PolicyChunk(**row, title=name + TYPE_NAMES[kind] + "规则",
                       rule_id=f"RULE-{prefix}-{kind.upper().replace('_', '-')}",
                       simulated=True, applicable_session_ids=(), overrides_rule_id=None, conditions=conditions)


def _load_chunks(root, seeds, manifest, catalog):
    rows = _read(seeds / "policies.json")
    if not isinstance(rows, list) or len(rows) != manifest.base_count:
        raise ValueError("基础政策数量与清单不符")
    chunks = []
    for number, row in enumerate(rows, 1):
        try:
            chunks.append(_base_chunk(row, catalog))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"policies.json 第 {number} 条: {exc}") from exc
    lines = (root / "extensions.jsonl").read_text(encoding="utf-8").splitlines()
    if len(lines) != manifest.extension_count:
        raise ValueError("扩展政策数量与清单不符")
    for number, line in enumerate(lines, 1):
        try:
            chunks.append(PolicyChunk.model_validate(_decode(line)))
        except ValueError as exc:
            raise ValueError(f"extensions.jsonl 第 {number} 行: {exc}") from exc
    return tuple(sorted(chunks, key=lambda c: c.chunk_id))


def _search_text(item, catalog):
    parts = []
    if item.program_id:
        parts.append("演出项目：" + catalog["programs"][item.program_id]["name"])
    if item.station_id:
        parts.append("城市站点：" + catalog["stations"][item.station_id]["station_name"])
    if item.applicable_session_ids:
        parts.append("适用场次：" + "、".join(catalog["sessions"][sid]["start_at"]
                                         for sid in item.applicable_session_ids))
    parts.extend(("政策类型：" + TYPE_NAMES[item.policy_type], "政策标题：" + item.title,
                  "政策正文：" + item.content))
    return "\n".join(parts)


def load_corpus(root: Path = ROOT, *, seeds: Path = SEEDS) -> CorpusSnapshot:
    manifest = Manifest.model_validate(_read(root / "manifest.json"))
    base = _read(seeds / "manifest.json")
    if (not isinstance(base, dict) or not isinstance(base.get("counts"), dict)
            or base.get("version") != manifest.seed_version or base.get("simulated") is not True
            or not manifest.simulated or base["counts"].get("policies") != manifest.base_count
            or manifest.total_count != manifest.base_count + manifest.extension_count):
        raise ValueError("知识清单、模拟标记或种子版本不匹配")
    catalog = _catalog(seeds, base)
    chunks = _load_chunks(root, seeds, manifest, catalog)
    by_rule, conflicts = validate_corpus(chunks, catalog)
    texts = {c.chunk_id: _search_text(c, catalog) for c in chunks}
    catalog_digest = _digest(catalog)
    digest = _digest({"manifest": manifest.model_dump(), "catalog": catalog_digest,
                      "chunks": [c.model_dump(mode="json") for c in chunks],
                      "search_version": _SEARCH_VERSION, "search_text": texts})
    return CorpusSnapshot(
        corpus_id=manifest.corpus_id, corpus_version=manifest.corpus_version,
        schema_version=manifest.schema_version, corpus_digest=digest, catalog_digest=catalog_digest,
        chunks=chunks, by_id=MappingProxyType({c.chunk_id: c for c in chunks}),
        by_rule=MappingProxyType(by_rule), search_text=MappingProxyType(texts),
        potential_conflicts=conflicts,
        program_names=MappingProxyType({k: r["name"] for k, r in catalog["programs"].items()}),
        station_parents=MappingProxyType({k: (r["program_id"], r["station_name"])
                                          for k, r in catalog["stations"].items()}),
        session_parents=MappingProxyType({k: (r["station_id"], instant(r["start_at"]))
                                          for k, r in catalog["sessions"].items()}),
    )
