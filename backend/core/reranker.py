
import os
from dataclasses import dataclass
from typing import Optional

from backend.config import get_settings
from backend.core.logger import get_logger
from backend.core.paths import resolve_project_path

logger = get_logger(__name__)
backend_path = os.path.dirname(os.path.dirname(__file__))
RERANK_MAX_INPUT_CHARS = 512   # 截断过长文档，防止超出 CrossEncoder max_length=512


@dataclass
class RankedDocument:
    """精排后的单个文档结果"""
    content:        str    # 文档文本
    score:          float  # BGE-Reranker 输出的相关性概率 [0, 1]
    original_index: int    # 在原始召回列表中的位置（0 起）
    metadata:       dict   # 来源元数据（source_name / chunk_type / course_id 等）


class BGEReranker:
    """
    BGE-Reranker-v2-m3 精排服务（单例）。

    对 Hybrid 召回的候选文档做 CrossEncoder 精排，
    直接返回 [0, 1] 置信度，无需额外归一化。

    用法：
        reranker = BGEReranker.get_instance()
        docs, confidence = reranker.rerank_with_confidence(
            query="反应堆保护系统的紧急停堆整定值是多少？",
            documents=candidates,
            top_k=3,
        )
    """

    _instance: Optional["BGEReranker"] = None

    def __init__(self):
        os.environ["ACCELERATE_USE_META_DEVICE"] = "0"
        settings = get_settings()
        model_path = resolve_project_path(settings.reranker_model_path)

        use_local = (
            os.path.exists(model_path)
            and os.path.isdir(model_path)
            and any(f.endswith((".bin", ".safetensors", ".json")) for f in os.listdir(model_path))
        )
        if use_local:
            model_id = model_path
        elif bool(getattr(settings, "reranker_allow_remote", False)):
            # 只有显式允许时才联网下载，且模型 ID 与本地配置保持一致（可复现）
            model_id = getattr(settings, "reranker_remote_model", "BAAI/bge-reranker-large")
        else:
            raise RuntimeError(
                f"重排序模型本地权重不存在或为空: {model_path}。"
                "请下载权重到该目录；如确需联网加载，请设置 RERANKER_ALLOW_REMOTE=true。"
            )
        import torch
        from sentence_transformers import CrossEncoder
        device = "cuda" if torch.cuda.is_available() else "cpu"

        logger.info("reranker.loading", model_id=model_id, device=device)
        self._model = CrossEncoder(model_id, device=device, max_length=512)
        logger.info("reranker.loaded", model_id=model_id)
    @classmethod
    def get_instance(cls) -> "BGEReranker":
        """获取单例，首次调用时加载模型"""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def rerank_with_confidence(
            self,
            query: str,
            documents: list[dict],
            top_k: int = 3,
    ) -> tuple[list[RankedDocument], float]:
        """
        精排并返回置信度。

        Args:
            query:     用户 Query
            documents: 候选文档列表，每项含 "content" 字段
            top_k:     返回文档数量

        Returns:
            (ranked_docs, confidence)
            ranked_docs:  按相关性降序排列的 RankedDocument，长度 <= top_k
            confidence:   Top-1 文档的 BGE 相关性概率 [0, 1]，
                          ≥ 0.75 → 高置信度，直接走 LLM 生成；
                          < 0.75 → 低置信度，触发 Web 兜底
        """
        if not documents:
            return [], 0.0

        # CrossEncoder 输入：(query, document) 对，截断过长文档
        pairs = [
            (query, (doc.get("content") or "")[:RERANK_MAX_INPUT_CHARS])
            for doc in documents
        ]
        # CrossEncoder 默认 sigmoid 激活，predict() 直接输出 [0, 1] 概率
        scores: list[float] = self._model.predict(pairs).tolist()
        ranked = sorted(
            [
                RankedDocument(
                    content=documents[i].get("content", ""),
                    score=scores[i],
                    original_index=i,
                    metadata=documents[i].get("metadata", {}),
                )
                for i in range(len(documents))
            ],
            key=lambda x: x.score,
            reverse=True,
        )
        top_results = ranked[:top_k]
        confidence = top_results[0].score if top_results else 0.0

        logger.info(
            "reranker.done",
            candidates=len(documents),
            top_k=top_k,
            confidence=round(confidence, 4),
        )

        return top_results, confidence

# backend/core/reranker.py（续，追加到文件末尾）

def retrieve(
    query: str,
    tenant_id: str,
    course_id: Optional[str] = None,
    recall_top_k: int = 10,
    rerank_top_k: int = 3,
) -> tuple[list[RankedDocument], float]:
    """
    Hybrid 召回 → BGE 精排一体化 Pipeline。

    调用方只需传 Query 文本和租户/规程分类参数，向量化在内部完成。

    Args:
        query:        用户 Query 文本
        tenant_id:    租户 ID（Milvus 过滤条件）
        course_id:    规程分类 ID（可选，进一步缩小检索范围）
        recall_top_k: Hybrid 召回数量（默认 10，送给精排）
        rerank_top_k: 精排后返回数量（默认 3，送给 LLM）

    Returns:
        (ranked_docs, confidence)
        ranked_docs:  精排后 Top-rerank_top_k 文档
        confidence:   Top-1 文档的 BGE 置信度 [0, 1]
    """
    import time as _time

    from backend.core.knowledge_base import BGEMEmbedder, KnowledgeBaseClient  # 延迟导入，避免循环依赖
    from backend.core.concurrency import retrieval_cache                        # 高并发：检索结果缓存
    from backend.core.observability import RETRIEVAL_DURATION, trace_span      # 可观测：span + 耗时

    # ── 第零步：缓存命中直接返回（热点问题不重复跑检索）────────────
    cache_key = (tenant_id, course_id, query, recall_top_k, rerank_top_k)
    cached = retrieval_cache.get(cache_key)
    if cached is not None:
        return cached

    started = _time.perf_counter()
    try:
        with trace_span("retrieval", query_preview=query[:50], tenant_id=tenant_id):
            # ── 第一步：向量化（在 Pipeline 内部完成，调用方无需感知）──────
            embedder = BGEMEmbedder.get_instance()
            dense_vec, sparse_vec = embedder.encode_query(query)

            # ── 第二步：Hybrid 召回 ─────────────────────────────────────────
            kb = KnowledgeBaseClient()
            filters = kb._build_filter(tenant_id, course_id)
            candidates = kb._hybrid_search(
                query_embedding=dense_vec,
                query_sparse=sparse_vec,
                top_k=recall_top_k,
                filters=filters,
            )

            if not candidates:
                logger.info("retrieve.empty", query_preview=query[:50])
                return [], 0.0

            # ── 第三步：精排 ────────────────────────────────────────────────
            reranker = BGEReranker.get_instance()
            result = reranker.rerank_with_confidence(query, candidates, top_k=rerank_top_k)
            retrieval_cache.set(cache_key, result)     # 缓存命中窗口 300s
            return result
    finally:
        RETRIEVAL_DURATION.observe({}, _time.perf_counter() - started)

if __name__ == '__main__':
    query = "反应堆保护系统的动作逻辑是什么"
    results = retrieve(query, tenant_id="tenant_default")
    print(f"results[0]: {results[0]}")
    print("*"*80)
    print(f"results[1]: {results[1]}")