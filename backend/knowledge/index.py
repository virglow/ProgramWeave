"""按内容寻址的 Chroma 索引。只在独立临时集合中写入，校验后发布。"""
import hashlib
import json
import math
import os
import re
from pathlib import Path
from threading import Lock
from uuid import uuid4

from knowledge.filters import metadata


class IndexFailure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


class OfflineEncoder:
    # 与 Dockerfile 固定的 Chroma 0.5.23 模型包对应。仅使用本地推理所需的两个文件。
    files = {
        "model.onnx": "4f148ba8ae9c2c7fbee4af2b132db8d06c6a6545b47fc83bbb98c3d22b8393e6",
        "tokenizer.json": "da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0",
    }
    version = "chroma-0.5.23/all-MiniLM-L6-v2/" + digest(files)
    dimensions = 384

    def __init__(self):
        self._lock = Lock()
        self._model = None
        self._path = os.getenv("PW_POLICY_MODEL_DIR")

    def _load(self):
        from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2

        class LocalModel(ONNXMiniLM_L6_V2):
            def _download_model_if_not_exists(self):
                pass

        model = LocalModel(preferred_providers=["CPUExecutionProvider"])
        if self._path:
            model.DOWNLOAD_PATH = Path(self._path)
        for name, expected in self.files.items():
            with (model.DOWNLOAD_PATH / model.EXTRACTED_FOLDER_NAME / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise IndexFailure("model_mismatch")
        return model

    def __call__(self, texts):
        try:
            with self._lock:
                if self._model is None:
                    self._model = self._load()
                return [list(map(float, row)) for row in self._model(texts)]
        except IndexFailure:
            raise
        except Exception as exc:
            raise IndexFailure("model_unavailable") from exc


def _connect():
    import chromadb
    settings = chromadb.Settings(anonymized_telemetry=False)
    path = os.getenv("PW_POLICY_INDEX_PATH")
    if path:
        return chromadb.PersistentClient(path=path, settings=settings)
    # 固定版 Chroma 显式设置证书校验时使用有默认超时的 httpx 客户端。
    settings.chroma_server_ssl_verify = True
    return chromadb.HttpClient(host=os.getenv("CHROMA_HOST", "chromadb"),
                               port=int(os.getenv("CHROMA_PORT", "8000")), settings=settings)


class PolicyIndex:
    def __init__(self, corpus, namespace, *, encoder=None, connect=_connect):
        if not re.fullmatch(r"live|v010|eval|test_[a-z0-9]{1,12}", namespace):
            raise ValueError("无效索引命名空间")
        self.corpus = corpus
        self.namespace = namespace
        self.encoder = encoder or OfflineEncoder()
        self.digest = digest([corpus.corpus_digest, self.encoder.version, self.encoder.dimensions,
                              "cosine", "policy-index-v1"])
        self.name = f"pw_policy_{namespace}_{self.digest[:32]}"
        self._connect = connect
        self._collection = None
        self._client = None
        self._lock = Lock()

    def _verify(self, collection):
        meta = collection.metadata or {}
        if meta.get("index_digest") != self.digest or meta.get("hnsw:space") != "cosine":
            raise IndexFailure("index_mismatch")
        data = collection.get(include=["metadatas", "documents", "embeddings"])
        if len(data["ids"]) != len(self.corpus.chunks) or set(data["ids"]) != self.corpus.by_id.keys():
            raise IndexFailure("index_mismatch")
        for key, attrs, doc, vector in zip(data["ids"], data["metadatas"], data["documents"],
                                           data["embeddings"], strict=True):
            if (attrs != metadata(self.corpus.by_id[key], self.corpus.corpus_digest)
                    or doc != self.corpus.search_text[key] or len(vector) != self.encoder.dimensions
                    or not all(map(math.isfinite, vector))):
                raise IndexFailure("index_mismatch")
        return collection

    def _open(self):
        from chromadb.errors import InvalidCollectionException
        if self._client is None:
            self._client = self._connect()
        client = self._client
        try:
            collection = client.get_collection(self.name, embedding_function=None)
        except InvalidCollectionException:
            collection = None
        if collection is not None:
            return self._verify(collection)
        ids = list(self.corpus.by_id)
        texts = [self.corpus.search_text[k] for k in ids]
        vectors = self.encoder(texts)
        temp = "pw_build_" + uuid4().hex
        staging = client.create_collection(temp, embedding_function=None,
                                           metadata={"index_digest": self.digest, "hnsw:space": "cosine"})
        try:
            staging.add(ids=ids, documents=texts, embeddings=vectors,
                        metadatas=[metadata(self.corpus.by_id[k], self.corpus.corpus_digest) for k in ids])
            self._verify(staging)
            try:
                staging.modify(name=self.name)
            except Exception:
                # 其他进程可能先发布了同一摘要，只接受完整且匹配的集合。
                return self._verify(client.get_collection(self.name, embedding_function=None))
            return staging
        finally:
            if staging.name == temp:
                client.delete_collection(temp)

    def prepare(self):
        with self._lock:
            if self._collection is None:
                self._collection = self._open()
            return self._collection

    def search(self, vector, group, limit):
        collection = self.prepare()
        rows = collection.query(query_embeddings=[vector], where=group.where, n_results=limit,
                                include=["metadatas", "distances"])
        try:
            found = []
            for key, attrs, distance in zip(rows["ids"][0], rows["metadatas"][0], rows["distances"][0],
                                            strict=True):
                if key not in group.eligible:
                    raise IndexFailure("scope_violation")
                if (attrs != metadata(self.corpus.by_id[key], self.corpus.corpus_digest)
                        or not math.isfinite(distance)):
                    raise IndexFailure("index_mismatch")
                found.append((key, float(distance)))
            if len(found) > limit or len({k for k, _ in found}) != len(found):
                raise IndexFailure("index_mismatch")
            return tuple(found)
        except (KeyError, ValueError, TypeError, IndexError) as exc:
            raise IndexFailure("index_mismatch") from exc
