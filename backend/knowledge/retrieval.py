"""读取公开政策候选。召回成功不表示结论已有证据。"""
import asyncio
import math
import os
from dataclasses import asdict, dataclass, replace
from time import perf_counter
from typing import Literal

from core.performance import measure_stage
from knowledge.cache import QueryCache
from knowledge.evidence import PolicyEvidenceEvaluator, query_digest
from knowledge.filters import plan
from knowledge.index import IndexFailure, PolicyIndex, digest
from knowledge.ranking import ModelRanking, expansions, order
from knowledge.semantics import load_semantics


@dataclass(frozen=True)
class RetrievalHit:
    chunk_id: str
    document_id: str
    rule_id: str
    policy_type: str
    scope_level: str
    version: int
    distance: float | None
    rank: int
    matched_queries: tuple[int, ...]
    retrieval_reason: str


@dataclass(frozen=True)
class RetrievalResult:
    goal: str
    status: Literal["success", "empty", "partial", "failed"]
    corpus_digest: str
    index_digest: str
    hits: tuple[RetrievalHit, ...] = ()
    missing_types: tuple[str, ...] = ()
    cache_status: str = "miss"
    degraded: bool = False
    error_code: str = ""
    retryable: bool = False
    scopes: tuple[str, ...] = ()
    policy_types: tuple[str, ...] = ()
    l2: tuple[str, ...] = ()
    vector_queries: int = 0
    rejected: int = 0
    rewrite: str = "off"
    rerank: str = "off"
    elapsed_ms: float = 0
    search_ms: float = 0
    rewrite_ms: float = 0
    rerank_ms: float = 0
    query_digest: str = ""
    vector_ranked_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    group_k: int = 5
    top_k: int = 5
    max_hits: int = 20
    concurrency: int = 4
    l1_capacity: int = 512
    l2_capacity: int = 2048
    l1_ttl: float = 300
    l2_ttl: float = 600
    timeout: float = 8
    model_timeout: float = 1

    def __post_init__(self):
        sizes = (self.group_k, self.top_k, self.max_hits, self.concurrency, self.l1_capacity, self.l2_capacity)
        if (not all(type(n) is int and n >= 0 for n in sizes) or not self.concurrency
                or not 1 <= self.group_k <= self.max_hits <= 20 or not 1 <= self.top_k <= self.max_hits
                or not all(math.isfinite(v) and v >= 0 for v in (
                    self.timeout, self.model_timeout, self.l1_ttl, self.l2_ttl)) or not self.timeout):
            raise ValueError("检索配置越界")


def _ms(start):
    return round((perf_counter() - start) * 1000, 3)


@dataclass(frozen=True)
class _Batch:
    rows: tuple
    calls: int
    errors: tuple[str, ...] = ()


_FATAL = {"index_mismatch", "scope_violation", "model_mismatch"}


class PolicyRetriever:
    def __init__(self, index, *, settings=Settings(), ranker=None, evaluator=None, mode="shadow"):
        if mode not in {"shadow", "active"}:
            raise ValueError("无效票务检索模式")
        self.mode = mode
        self.index, self.corpus = index, index.corpus
        self.settings, self.ranker = settings, ranker
        if evaluator is None:
            try:
                contract = load_semantics(self.corpus)
            except (ValueError, OSError, KeyError):
                contract = None
            evaluator = PolicyEvidenceEvaluator(self.corpus, index.digest, contract)
        self.evaluator = evaluator
        self._limit = asyncio.Semaphore(settings.concurrency)
        self._l1 = QueryCache(settings.l1_capacity, settings.l1_ttl)
        self._l2 = QueryCache(settings.l2_capacity, settings.l2_ttl)

    def fork(self, *, offline=False):
        """评测任务间共享已校验的索引和只读判断器，缓存和并发状态不共享。"""
        return PolicyRetriever(self.index, settings=self.settings, ranker=None if offline else self.ranker,
                               evaluator=self.evaluator, mode=self.mode)

    def configuration(self):
        return dict(mode=self.mode, namespace=self.index.namespace, index=self.index.digest,
                    encoder=self.index.encoder.version, ranking=self.ranker.version if self.ranker else "baseline-v1",
                    settings=asdict(self.settings))

    def _result(self, query, status, **kwargs):
        return RetrievalResult(query.goal.value, status, self.corpus.corpus_digest, self.index.digest, **kwargs)

    async def _blocking(self, function, *args):
        # 同步 Chroma 调用超时后可能继续运行。直到线程真正返回才释放并发额度。
        await self._limit.acquire()
        future = asyncio.get_running_loop().run_in_executor(None, function, *args)

        def finish(done):
            self._limit.release()
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finish)
        return await asyncio.shield(future)

    async def retrieve(self, query):
        start = perf_counter()
        try:
            groups, window = plan(query, self.corpus)
        except (KeyError, ValueError, TypeError, AttributeError):
            return RetrievalResult(str(getattr(query, "goal", "")), "failed", self.corpus.corpus_digest,
                                   self.index.digest, error_code="invalid_scope", elapsed_ms=_ms(start))
        scopes = tuple(dict.fromkeys(g.key for g in groups))
        kinds = tuple(dict.fromkeys(g.kind for g in groups))
        scope = query.scope.model_dump(mode="json", exclude={"as_of"})
        base = digest([self.configuration(), self.corpus.corpus_digest, query.goal, kinds, scope,
                       query.conditions.model_dump(), window])
        key = digest([base, query.query_text])
        eligible = frozenset().union(*(g.eligible for g in groups))
        try:
            async with asyncio.timeout(self.settings.timeout):
                result, cache = await self._l1.run(key, lambda: self._retrieve(query, base, groups, eligible))
            if any(h.chunk_id not in eligible for h in result.hits):
                raise IndexFailure("scope_violation")
            if cache in {"hit", "shared"}:
                result = replace(result, vector_queries=0, l2=(), search_ms=0, rewrite_ms=0, rerank_ms=0)
            result = replace(result, cache_status=cache)
        except Exception as exc:
            code = exc.code if isinstance(exc, IndexFailure) else (
                "retrieval_timeout" if isinstance(exc, TimeoutError) else "index_unavailable")
            result = self._result(query, "failed", error_code=code, retryable=code not in _FATAL,
                                  rejected=int(code in _FATAL))
        # 缓存只含候选。返回时绑定本次查询（含精确时刻），防止跨问题复用判断输入。
        return replace(result, scopes=scopes, policy_types=kinds, elapsed_ms=_ms(start),
                       query_digest=query_digest(query))

    async def _search(self, text, groups):
        try:
            with measure_stage("policy_embedding"):
                vector, = await self._blocking(self.index.encoder, [text])
            await self._blocking(self.index.prepare)
        except IndexFailure as exc:
            return _Batch((), 0, (exc.code,))
        except Exception:
            return _Batch((), 0, ("index_unavailable",))
        rows, errors = [], []
        with measure_stage("policy_vector"):
            answers = await asyncio.gather(*(self._blocking(self.index.search, vector, group, self.settings.group_k)
                                             for group in groups), return_exceptions=True)
        for group, answer in zip(groups, answers, strict=True):
            if isinstance(answer, Exception):
                errors.append(answer.code if isinstance(answer, IndexFailure) else "index_unavailable")
                continue
            if any(k not in group.eligible or not math.isfinite(d) for k, d in answer):
                errors.append("scope_violation")
                continue
            if len(answer) < min(self.settings.group_k, len(group.eligible)):
                errors.append("incomplete_index")
            rows.extend(answer)
        return _Batch(tuple(rows), len(groups), tuple(errors))

    async def _retrieve(self, query, base, groups, eligible):
        started = perf_counter()
        texts, rewrite = await expansions(self.ranker, query, self.corpus, self.settings.model_timeout)
        rewrite_ms = _ms(started)
        keys = [digest([base, text]) for text in texts]

        async def recall(key, text):
            return await self._l2.run(key, lambda: self._search(text, groups))

        started = perf_counter()
        batches = await asyncio.gather(*(recall(k, t) for k, t in zip(keys, texts, strict=True)))
        timings = dict(search_ms=_ms(started), rewrite_ms=rewrite_ms, rewrite=rewrite,
                       l2=tuple(state for _, state in batches),
                       vector_queries=sum(b.calls for b, state in batches if state not in {"hit", "shared"}))
        distances, matches = {}, {}
        failures = []
        for i, (batch, _) in enumerate(batches):
            failures.extend(batch.errors)
            for key, distance in batch.rows:
                if key not in eligible:
                    raise IndexFailure("scope_violation")
                distances[key] = min(distance, distances.get(key, math.inf))
                matches.setdefault(key, []).append(i)
        fatal = next((f for f in failures if f in _FATAL), None)
        if fatal:
            return self._result(query, "failed", error_code=fatal, rejected=failures.count(fatal), **timings)
        primary_errors = batches[0][0].errors
        kinds = tuple(dict.fromkeys(g.kind for g in groups))
        if not distances:
            code = primary_errors[0] if primary_errors else ""
            return self._result(query, "failed" if code else "empty", error_code=code, retryable=bool(code),
                                missing_types=kinds, degraded=bool(failures) or rewrite in {"filtered", "fallback"},
                                **timings)

        # 关联规则同样须通过范围与时效检查。仅补齐因 K 截断而遗漏的已核验规则。
        chunks = self.corpus.by_id
        linked = {chunks[k].overrides_rule_id for k in eligible if chunks[k].overrides_rule_id}
        required = {k for k in eligible if chunks[k].rule_id in linked or chunks[k].overrides_rule_id}
        if query.goal == "refund_fee_rule":
            required.update(eligible)
        missing_links = linked - {chunks[k].rule_id for k in eligible}
        ranked = sorted(distances, key=lambda k: (distances[k], k))
        # 保留关联补齐、截断和重排之前的去重向量排名，缓存命中沿用原排名。
        timings["vector_ranked_ids"] = tuple(ranked)
        if not primary_errors:
            ranked.extend(sorted(required - distances.keys()))
        # 每个类型与层级至少保留一个，必要关联条款不被普通 Top-K 裁掉。
        for group in groups:
            first = next((k for k in ranked if k in group.eligible), None)
            if first:
                required.add(first)
        keep = required.union(ranked[:self.settings.top_k])
        selected = tuple(k for k in ranked if k in keep)
        overflow = len(selected) > self.settings.max_hits
        selected = selected[:self.settings.max_hits]
        started = perf_counter()
        ids, rerank = await order(self.ranker, query, self.corpus, selected, self.settings.model_timeout)
        hits = tuple(RetrievalHit(k, chunks[k].document_id, chunks[k].rule_id, chunks[k].policy_type,
                                  chunks[k].scope_level, chunks[k].version, distances.get(k), n,
                                  tuple(matches.get(k, ())), "vector" if k in matches else "association")
                     for n, k in enumerate(ids, 1))
        missing = tuple(t for t in kinds if not any(h.policy_type == t for h in hits))
        # 未指定整单或部分时，各种退票类型是备选。明确的手续费前提则必须同时满足。
        code = (primary_errors[0] if primary_errors else "candidate_limit" if overflow else
                "missing_association" if missing_links or not required.issubset(ids) else
                "missing_type" if missing and query.goal == "refund_fee_rule" else "")
        degraded = bool(failures) or rewrite in {"filtered", "fallback"} or rerank == "fallback"
        result = self._result(query, "partial" if code else "success", hits=hits, missing_types=missing,
                              error_code=code, retryable=bool(primary_errors), degraded=degraded,
                              rerank=rerank, rerank_ms=_ms(started), **timings)
        if not code and not degraded:
            for key, (batch, state) in zip(keys, batches, strict=True):
                if batch.rows and state == "miss":
                    self._l2.put(key, batch)
            self._l1.put(keys[0], result)
        return result


def configured_retriever(corpus, namespace, *, client=None, model=None):
    mode = os.getenv("PW_POLICY_RETRIEVAL", "off")
    if mode == "off":
        return None
    strategy = os.getenv("PW_POLICY_RANKING", "baseline")
    if mode not in {"shadow", "active"} or strategy not in {"baseline", "enhanced"}:
        raise ValueError("票务政策仅支持 off/shadow/active 和 baseline/enhanced")
    ranker = None
    if strategy == "enhanced":
        if client is None or not model:
            raise ValueError("增强检索需要显式配置模型")
        ranker = ModelRanking(client, model)
    return PolicyRetriever(PolicyIndex(corpus, namespace), ranker=ranker, mode=mode)
