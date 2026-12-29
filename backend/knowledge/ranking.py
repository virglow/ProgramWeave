"""增强模式只允许模型提供补充文本及候选排列。没有工具、缓存和目录写权限。"""
import asyncio
import json
import re


class ModelRanking:
    def __init__(self, client, model):
        self.client, self.model = client, model
        self.version = f"policy-prompt-v1/{model}"

    async def _ask(self, stage, text):
        from core.llm_utils import create_message, extract_text_content
        reply = await create_message(self.client, stage=stage, model=self.model, max_tokens=512,
                                     temperature=0, messages=[{"role": "user", "content": text}])
        if reply.stop_reason == "max_tokens":
            raise ValueError("截断")
        data = json.loads(extract_text_content(reply.content))
        if not isinstance(data, list) or not all(isinstance(t, str) for t in data):
            raise ValueError("无效列表")
        return data

    async def rewrite(self, text):
        return await self._ask("rag.rewrite", "仅返回 JSON 字符串数组。给出不含项目名、地名、日期和编号的两个"
                               "简短票务政策检索同义问法，保留退票范围。问题为" + text)

    async def rerank(self, text, candidates):
        return await self._ask("rag.rerank", "按相关性排列全部候选，仅返回不重复的片段编号 JSON 数组。"
                               + json.dumps([text, candidates], ensure_ascii=False))


async def expansions(ranker, query, corpus, timeout):
    original = query.query_text
    if not ranker:
        return (original,), "off"
    texts = [original]
    rejected = False
    try:
        async with asyncio.timeout(timeout):
            proposals = await ranker.rewrite(original)
        names = (*corpus.program_names.values(), *(name.removesuffix("站") for _, name in corpus.station_parents.values()))
        for value in proposals[:2]:
            text = value.strip()
            if (not 2 <= len(text) <= 120 or re.search(r"[站场市省《》0-9\r\n]|订单号|身份证号|手机号", text)
                    or any(name in text for name in names)
                    or query.conditions.refund_scope == "partial" and re.search("整单|全部退", text)
                    or query.conditions.refund_scope == "full" and re.search("部分退|只退", text)):
                rejected = True
                continue
            if text not in texts:
                texts.append(text)
    except Exception:
        return (original,), "fallback"
    return tuple(texts), "filtered" if rejected else "ok" if len(texts) > 1 else "fallback"


async def order(ranker, query, corpus, ids, timeout):
    if not ranker or len(ids) < 2:
        return ids, "off"
    try:
        async with asyncio.timeout(timeout):
            ordered = await ranker.rerank(query.query_text, {k: corpus.search_text[k] for k in ids})
        if len(ordered) == len(ids) and set(ordered) == set(ids):
            return tuple(ordered), "ok"
    except Exception:
        pass
    return ids, "fallback"
