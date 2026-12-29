"""模拟票务政策的离线加载入口。"""
from .contracts import CorpusSnapshot, PolicyChunk
from .corpus import load_corpus

__all__ = ["CorpusSnapshot", "PolicyChunk", "load_corpus"]
