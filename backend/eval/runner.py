# backend/eval/runner.py
# 评测执行器：读金标集（JSONL）→ 调被测系统（target）→ checks 评估 → 汇总指标报告
#
# target 是一个可调用对象：case(dict) -> output(dict)
#   · MockTarget：离线演示（直接返回数据集里的 mock_output）
#   · 真实 Agent：把 orchestrator / 各 Agent 的返回转成 dict 即可（见 docs/agent_evaluation.md）
#
# 自测：python backend/eval/runner.py

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.eval.checks import evaluate_checks
from backend.eval.metrics import (
    accuracy,
    bootstrap_ci,
    confusion_matrix,
    ece,
    latency_stats,
    mrr,
    ndcg_at_k,
    recall_at_k,
)


def _match_gold(item: str, gold_contexts: List[str]):
    """把一条检索结果映射到命中的 gold 标签（支持双向子串匹配），未命中返回 None。"""
    item = str(item or "")
    for g in gold_contexts:
        g = str(g or "")
        if g and (g in item or item in g):
            return g
    return None


def load_cases(path: str) -> List[dict]:
    """读 JSONL 金标集，每行一条 case；非法行报精确行号。"""
    cases: List[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                cases.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_no} JSON 解析失败: {exc}")
    return cases


class MockTarget:
    """离线模式：直接返回 cases 里自带的 mock_output（评测框架自测 / 演示用）。"""

    def __call__(self, case: dict) -> dict:
        return dict(case.get("mock_output") or {})


def _group_stats(results: List[dict], key: str) -> Dict[str, dict]:
    groups: Dict[str, List[dict]] = {}
    for r in results:
        groups.setdefault(r.get(key) or "unknown", []).append(r)
    out = {}
    for name, items in sorted(groups.items()):
        total = len(items)
        passed = sum(1 for r in items if r["passed"])
        out[name] = {"total": total, "passed": passed,
                     "pass_rate": round(passed / total, 4) if total else 0.0}
    return out


def run_suite(
    cases: List[dict],
    target: Callable[[dict], dict],
    suite: str = "",
    judge: Optional[Callable[[dict, dict], dict]] = None,
) -> dict:
    """跑完一个 suite，返回结构化报告。"""
    results: List[dict] = []
    labels_true: List[Any] = []
    labels_pred: List[Any] = [] if cases else []
    retrieval_records: List[tuple] = []

    for case in cases:
        t0 = time.perf_counter()
        try:
            output = target(case) or {}
        except Exception as exc:                       # 被测系统异常 → 记为该 case 失败，不中断整轮评测
            output = {"error": f"{type(exc).__name__}: {exc}"}
        elapsed = output.get("latency_ms")
        if elapsed is None:
            elapsed = round((time.perf_counter() - t0) * 1000, 2)

        checks_eval = evaluate_checks(output, case.get("checks", []))
        entry = {
            "case_id": case.get("case_id", ""),
            "category": case.get("category", ""),
            "difficulty": case.get("difficulty", ""),
            "input": case.get("input", ""),
            "passed": checks_eval["passed"],
            "passed_count": checks_eval["passed_count"],
            "total_checks": checks_eval["total"],
            "details": checks_eval["details"],
            "latency_ms": float(elapsed),
            "tokens": int(output.get("tokens") or 0),
            "confidence": output.get("confidence"),
            "error": output.get("error"),
        }

        # 检索质量（可选）：case.gold_contexts + 输出 retrieved_contexts / sources
        gold_contexts = case.get("gold_contexts")
        if gold_contexts:
            retrieved = output.get("retrieved_contexts")
            if retrieved is None:
                retrieved = output.get("sources") or []
            if isinstance(retrieved, str):
                retrieved = [retrieved]
            retrieval_records.append((list(gold_contexts), [str(x) for x in retrieved]))
        if judge is not None:
            try:
                judged = judge(case, output)
                if judged:
                    entry["judge"] = judged
            except Exception:
                pass

        # 路由/分类类：统计 label 准确率 + 混淆矩阵
        if case.get("expected_label") is not None:
            labels_true.append(case.get("expected_label"))
            labels_pred.append(output.get("label"))

        results.append(entry)

    n = len(results)
    passed = sum(1 for r in results if r["passed"])
    pass_flags = [1.0 if r["passed"] else 0.0 for r in results]
    ci_lo, ci_hi = bootstrap_ci(pass_flags)

    report: Dict[str, Any] = {
        "suite": suite,
        "total": n,
        "passed": passed,
        "pass_rate": round(passed / n, 4) if n else 0.0,
        "pass_rate_ci95": [ci_lo, ci_hi],
        "latency_ms": latency_stats([r["latency_ms"] for r in results]),
        "tokens": {
            "total": sum(r["tokens"] for r in results),
            "avg": round(sum(r["tokens"] for r in results) / n, 1) if n else 0.0,
        },
        "by_category": _group_stats(results, "category"),
        "by_difficulty": _group_stats(results, "difficulty"),
        "failures": [
            {
                "case_id": r["case_id"],
                "category": r["category"],
                "input": r["input"][:80],
                "failed_checks": [d["message"] for d in r["details"] if not d["passed"]],
                "error": r.get("error"),
            }
            for r in results if not r["passed"]
        ],
    }

    # 检索质量：Recall@3 / MRR / nDCG@3（有 gold_contexts 的 case 才统计）
    if retrieval_records:
        r3, mrrs, n3 = [], [], []
        for gold, got in retrieval_records:
            mapped = []
            for idx, item in enumerate(got):
                g = _match_gold(item, gold)
                mapped.append(g if g is not None else f"__miss_{idx}")
            r3.append(recall_at_k(mapped, gold, 3))
            mrrs.append(mrr(mapped, gold))
            n3.append(ndcg_at_k(mapped, gold, 3))
        n_ret = len(retrieval_records)
        report["retrieval"] = {
            "n": n_ret,
            "recall@3": round(sum(r3) / n_ret, 4),
            "mrr": round(sum(mrrs) / n_ret, 4),
            "ndcg@3": round(sum(n3) / n_ret, 4),
        }

    # 置信度校准（有 confidence 的 suite 才算）
    confs = [r["confidence"] for r in results if r.get("confidence") is not None]
    if confs and len(confs) == n:
        report["ece"] = round(ece([float(c) for c in confs], [r["passed"] for r in results]), 4)

    # 路由意图：准确率 + 混淆矩阵
    if labels_true:
        labels = sorted(set(labels_true) | set(labels_pred))
        report["label_accuracy"] = round(accuracy(labels_true, labels_pred), 4)
        report["confusion"] = confusion_matrix(labels_true, labels_pred, labels)

    return report


def run_dataset_dir(dataset_dir: str, target: Optional[Callable[[dict], dict]] = None) -> List[dict]:
    """自动遍历目录下所有 *.jsonl，各跑一个 suite。默认 target = MockTarget（离线）。"""
    target = target or MockTarget()
    directory = Path(dataset_dir)
    reports = []
    for path in sorted(directory.glob("*.jsonl")):
        cases = load_cases(str(path))
        if not cases:
            continue
        reports.append(run_suite(cases, target, suite=path.stem))
    return reports


if __name__ == "__main__":
    demo_cases = [
        {"case_id": "t1", "category": "a", "difficulty": "easy", "input": "问题1",
         "checks": [{"type": "equals", "field": "answer_mode", "value": "rag"}],
         "mock_output": {"answer_mode": "rag", "latency_ms": 100, "tokens": 50, "confidence": 0.9}},
        {"case_id": "t2", "category": "a", "difficulty": "hard", "input": "问题2",
         "checks": [{"type": "equals", "field": "answer_mode", "value": "rag"},
                    {"type": "contains_all", "field": "answer", "values": ["整定值"]}],
         "mock_output": {"answer_mode": "llm_direct", "answer": "不知道", "latency_ms": 50, "tokens": 20,
                         "confidence": 0.4}},
    ]
    rep = run_suite(demo_cases, MockTarget(), suite="demo")
    assert rep["total"] == 2 and rep["passed"] == 1 and rep["pass_rate"] == 0.5, rep
    assert len(rep["failures"]) == 1 and rep["failures"][0]["case_id"] == "t2"
    assert rep["ece"] is not None
    assert rep["by_category"]["a"]["total"] == 2

    # target 抛异常 → 记为该 case 失败（error 字段），不炸整个 suite
    def _boom(case):
        raise RuntimeError("backend down")
    rep_err = run_suite([{"case_id": "e1", "checks": [{"type": "truthy", "field": "x"}]}], _boom, suite="err")
    assert rep_err["passed"] == 0 and "backend down" in rep_err["failures"][0]["error"]

    # 检索指标（gold_contexts）
    rep_ret = run_suite([{"case_id": "r1", "gold_contexts": ["整定值"],
                          "checks": [{"type": "truthy", "field": "sources"}],
                          "mock_output": {"sources": ["技术规格书 > 整定值章节"], "latency_ms": 10}}],
                        MockTarget(), suite="ret")
    assert rep_ret["retrieval"]["recall@3"] == 1.0 and rep_ret["retrieval"]["mrr"] == 1.0
    print("✅ runner 离线自测通过")
