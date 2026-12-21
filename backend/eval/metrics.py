# backend/eval/metrics.py
# Agent 评测指标库（纯标准库，可离线自测）
#
# 覆盖：
#   · 分类：accuracy / precision / recall / F1 / confusion matrix
#   · 检索：Recall@K / Hit@K / MRR / nDCG@K
#   · 置信度校准：ECE（Expected Calibration Error）
#   · 延迟：P50 / P95 / P99 / mean / max
#   · 统计：bootstrap 95% CI、Cohen's kappa（LLM Judge 与人工标注一致性）
#   · 稳定性：pass@k
#
# 自测：python backend/eval/metrics.py

from __future__ import annotations

import math
import random
from typing import Dict, Iterable, List, Sequence, Tuple


# ── 分类 ──────────────────────────────────────────────────────
def accuracy(y_true: Sequence, y_pred: Sequence) -> float:
    if not y_true:
        return 0.0
    return sum(1 for t, p in zip(y_true, y_pred) if t == p) / len(y_true)


def confusion_matrix(y_true: Sequence, y_pred: Sequence, labels: Sequence) -> Dict[str, Dict[str, int]]:
    cm = {lab: {l2: 0 for l2 in labels} for lab in labels}
    for t, p in zip(y_true, y_pred):
        if t in cm:
            if p not in cm[t]:
                cm[t][p] = 0
            cm[t][p] += 1
    return cm


def precision_recall_f1(y_true: Sequence, y_pred: Sequence, positive="1") -> Tuple[float, float, float]:
    tp = fp = fn = 0
    for t, p in zip(y_true, y_pred):
        if p == positive and t == positive:
            tp += 1
        elif p == positive and t != positive:
            fp += 1
        elif p != positive and t == positive:
            fn += 1
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return precision, recall, f1


# ── 检索 ──────────────────────────────────────────────────────
def recall_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    relevant = set(relevant_ids)
    if not relevant:
        return 0.0
    top = set(list(retrieved_ids)[:k])
    return len(top & relevant) / len(relevant)


def hit_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> int:
    relevant = set(relevant_ids)
    return 1 if set(list(retrieved_ids)[:k]) & relevant else 0


def mrr(retrieved_ids: Sequence[str], relevant_ids: Iterable[str]) -> float:
    relevant = set(relevant_ids)
    for i, rid in enumerate(retrieved_ids, 1):
        if rid in relevant:
            return 1.0 / i
    return 0.0


def ndcg_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    relevant = set(relevant_ids)
    dcg = 0.0
    for i, rid in enumerate(list(retrieved_ids)[:k], 1):
        if rid in relevant:
            dcg += 1.0 / math.log2(i + 1)
    ideal_n = min(len(relevant), k)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, ideal_n + 1))
    return dcg / ideal if ideal else 0.0


# ── 置信度校准 ─────────────────────────────────────────────────
def ece(confidences: Sequence[float], correctness: Sequence[bool], n_bins: int = 10) -> float:
    """Expected Calibration Error：预测置信度与真实正确率的加权平均偏差。
    0 = 完美校准；越大越「过于自信/过于保守」。
    """
    if not confidences:
        return 0.0
    bins: List[List[Tuple[float, float]]] = [[] for _ in range(n_bins)]
    for c, ok in zip(confidences, correctness):
        idx = min(n_bins - 1, max(0, int(float(c) * n_bins)))
        bins[idx].append((float(c), 1.0 if ok else 0.0))
    total = len(confidences)
    err = 0.0
    for bucket in bins:
        if not bucket:
            continue
        conf = sum(x[0] for x in bucket) / len(bucket)
        acc = sum(x[1] for x in bucket) / len(bucket)
        err += (len(bucket) / total) * abs(acc - conf)
    return err


# ── 延迟 ──────────────────────────────────────────────────────
def percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    k = max(0, min(len(vals) - 1, int(round((p / 100.0) * (len(vals) - 1)))))
    return float(vals[k])


def latency_stats(values: Sequence[float]) -> dict:
    if not values:
        return {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "mean": 0.0, "max": 0.0}
    vals = [float(v) for v in values]
    return {
        "count": len(vals),
        "p50": round(percentile(vals, 50), 3),
        "p95": round(percentile(vals, 95), 3),
        "p99": round(percentile(vals, 99), 3),
        "mean": round(sum(vals) / len(vals), 3),
        "max": round(max(vals), 3),
    }


# ── 统计 ──────────────────────────────────────────────────────
def bootstrap_ci(values: Sequence[float], n_boot: int = 1000, alpha: float = 0.05, seed: int = 42) -> Tuple[float, float]:
    """bootstrap 置信区间：不假设分布，对均值做重采样。"""
    if not values:
        return (0.0, 0.0)
    rng = random.Random(seed)
    vals = list(values)
    n = len(vals)
    means = []
    for _ in range(n_boot):
        sample = [vals[rng.randrange(n)] for _ in range(n)]
        means.append(sum(sample) / n)
    means.sort()
    lo = means[int((alpha / 2) * n_boot)]
    hi = means[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return (round(lo, 4), round(hi, 4))


def cohen_kappa(y1: Sequence, y2: Sequence) -> float:
    """Cohen's kappa：两名评分者（如 LLM Judge 与人工标注）的一致性，扣除随机一致。"""
    if not y1:
        return 0.0
    n = len(y1)
    cats = set(y1) | set(y2)
    po = sum(1 for a, b in zip(y1, y2) if a == b) / n
    pe = 0.0
    for c in cats:
        p1 = sum(1 for a in y1 if a == c) / n
        p2 = sum(1 for b in y2 if b == c) / n
        pe += p1 * p2
    if pe == 1.0:
        return 1.0
    return (po - pe) / (1.0 - pe)


def pass_at_k(n: int, c: int, k: int) -> float:
    """经典 pass@k 无偏估计（Chen et al., 2021）：n 次采样中 c 次正确，取 k 次至少一次正确的概率。"""
    if n <= 0 or k <= 0 or c < 0:
        return 0.0
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


# ══════════════════════════════════════════════════════════════
# 离线自测：python backend/eval/metrics.py
# ══════════════════════════════════════════════════════════════
if __name__ == "__main__":
    assert accuracy([1, 1, 0, 0], [1, 0, 0, 0]) == 0.75
    p, r, f1 = precision_recall_f1([1, 1, 0, 0], [1, 0, 0, 0], positive=1)
    assert abs(p - 1.0) < 1e-9 and abs(r - 0.5) < 1e-9 and abs(f1 - 2 / 3) < 1e-9
    assert recall_at_k(["a", "b", "c"], ["b", "z"], 2) == 0.5
    assert hit_at_k(["a", "b"], ["b"], 2) == 1
    assert mrr(["a", "b", "c"], ["c"]) == 1 / 3
    assert 0 < ndcg_at_k(["a", "b", "c"], ["a", "c"], 3) <= 1.0
    assert ece([1.0, 1.0, 1.0, 1.0], [True, True, True, True]) == 0.0
    assert round(ece([0.9, 0.9], [False, False]), 3) > 0.5
    stats = latency_stats([10, 20, 30, 40, 50])
    assert stats["p50"] == 30 and stats["p95"] == 50
    lo, hi = bootstrap_ci([1, 1, 0, 1, 0])
    assert lo <= 0.6 <= hi
    assert cohen_kappa([1, 1, 0, 0], [1, 1, 0, 0]) == 1.0
    assert abs(pass_at_k(10, 5, 1) - 0.5) < 1e-9
    assert pass_at_k(10, 5, 2) > 0.5
    print("✅ metrics 离线自测通过")
