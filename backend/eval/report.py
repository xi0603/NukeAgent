# backend/eval/report.py
# 评测报告：Markdown 渲染 / JSON 导出 / 与基线对比 / 门禁判定

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional


def apply_gate(reports: List[dict], thresholds: Dict[str, dict]) -> List[dict]:
    """门禁：每个 suite 的 pass_rate 必须 >= 阈值。返回 [{suite, pass_rate, threshold, ok}]。"""
    results = []
    for rep in reports:
        suite = rep.get("suite", "")
        rule = thresholds.get(suite) or thresholds.get("default") or {}
        threshold = rule.get("pass_rate")
        if threshold is None:
            continue
        ok = rep.get("pass_rate", 0.0) >= float(threshold)
        results.append({
            "suite": suite,
            "pass_rate": rep.get("pass_rate", 0.0),
            "threshold": float(threshold),
            "ok": ok,
        })
    return results


def compare_to_baseline(current: dict, baseline: dict) -> dict:
    """与基线报告比 delta：只比 pass_rate 和 P95 延迟。"""
    return {
        "suite": current.get("suite"),
        "pass_rate_delta": round(current.get("pass_rate", 0.0) - baseline.get("pass_rate", 0.0), 4),
        "p95_delta": round(
            (current.get("latency_ms") or {}).get("p95", 0.0)
            - (baseline.get("latency_ms") or {}).get("p95", 0.0), 3
        ),
    }


def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def render_markdown(
    reports: List[dict],
    meta: Optional[Dict[str, Any]] = None,
    gate_results: Optional[List[dict]] = None,
) -> str:
    meta = meta or {}
    lines: List[str] = []
    lines.append("# NukeAgent Agent 工业级评测报告\n")
    lines.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"- 评测模式：{meta.get('mode', 'offline')}")
    if meta.get("dataset_dir"):
        lines.append(f"- 数据集目录：`{meta['dataset_dir']}`")
    lines.append("")

    # ── 总览 ──
    lines.append("## 一、总览\n")
    lines.append("| Suite | 用例数 | 通过 | Pass Rate | 95% CI | P50 (ms) | P95 (ms) | 平均 tokens |")
    lines.append("|---|---:|---:|---:|---|---:|---:|---:|")
    for rep in reports:
        latency = rep.get("latency_ms") or {}
        ci = rep.get("pass_rate_ci95") or [0, 0]
        lines.append(
            f"| {rep['suite']} | {rep['total']} | {rep['passed']} | {_pct(rep['pass_rate'])} | "
            f"[{_pct(ci[0])}, {_pct(ci[1])}] | {latency.get('p50', 0)} | {latency.get('p95', 0)} | "
            f"{(rep.get('tokens') or {}).get('avg', 0)} |"
        )
    lines.append("")

    if gate_results:
        lines.append("### 发布门禁\n")
        lines.append("| Suite | Pass Rate | 阈值 | 结论 |")
        lines.append("|---|---:|---:|---|")
        for g in gate_results:
            lines.append(f"| {g['suite']} | {_pct(g['pass_rate'])} | {_pct(g['threshold'])} | "
                         f"{'✅ PASS' if g['ok'] else '❌ FAIL'} |")
        lines.append("")

    # ── 各 suite 明细 ──
    lines.append("## 二、各 Suite 明细\n")
    for rep in reports:
        lines.append(f"### {rep['suite']}\n")
        lines.append(f"- 用例 {rep['total']}，通过 {rep['passed']}，Pass Rate **{_pct(rep['pass_rate'])}**")
        if rep.get("ece") is not None:
            lines.append(f"- 置信度校准 ECE：**{rep['ece']}**（越小越准）")
        if rep.get("label_accuracy") is not None:
            lines.append(f"- 标签准确率：**{_pct(rep['label_accuracy'])}**")
        if rep.get("retrieval"):
            r = rep["retrieval"]
            lines.append(
                f"- 检索质量（n={r['n']}）：Recall@3 **{_pct(r['recall@3'])}**，"
                f"MRR **{r['mrr']:.3f}**，nDCG@3 **{r['ndcg@3']:.3f}**"
            )

        if rep.get("by_category"):
            lines.append("\n**按分类**\n")
            lines.append("| 分类 | 用例 | 通过 | Pass Rate |")
            lines.append("|---|---:|---:|---:|")
            for k, v in rep["by_category"].items():
                lines.append(f"| {k} | {v['total']} | {v['passed']} | {_pct(v['pass_rate'])} |")
        if rep.get("by_difficulty"):
            lines.append("\n**按难度**\n")
            lines.append("| 难度 | 用例 | 通过 | Pass Rate |")
            lines.append("|---|---:|---:|---:|")
            for k, v in rep["by_difficulty"].items():
                lines.append(f"| {k} | {v['total']} | {v['passed']} | {_pct(v['pass_rate'])} |")

        if rep.get("confusion"):
            lines.append("\n**混淆矩阵（行=期望，列=预测）**\n")
            labels = list(rep["confusion"].keys())
            lines.append("| 期望 \\ 预测 | " + " | ".join(labels) + " |")
            lines.append("|---|" + "---:|" * len(labels))
            for t in labels:
                row = rep["confusion"][t]
                lines.append(f"| {t} | " + " | ".join(str(row.get(p, 0)) for p in labels) + " |")

        failures = rep.get("failures") or []
        if failures:
            lines.append(f"\n**失败用例（{len(failures)}）**\n")
            for f in failures[:10]:
                suffix = f"（error: {f['error']}）" if f.get("error") else ""
                lines.append(f"- `{f['case_id']}` {f['input']} → " + "；".join(f["failed_checks"]) + suffix)
        lines.append("")

    lines.append("---\n")
    lines.append("> 指标定义：Pass Rate = checks 全通过用例占比；95% CI 为 bootstrap 重采样；"
                 "ECE 为置信度校准误差；延迟为输出自带 latency_ms 的 P50/P95。")
    return "\n".join(lines) + "\n"


def to_json(reports: List[dict]) -> str:
    return json.dumps(reports, ensure_ascii=False, indent=2)


def write_report(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


if __name__ == "__main__":
    demo = [
        {"suite": "qa", "total": 10, "passed": 8, "pass_rate": 0.8, "pass_rate_ci95": [0.6, 0.9],
         "latency_ms": {"p50": 800, "p95": 1500}, "tokens": {"avg": 1200},
         "by_category": {"规程条款": {"total": 4, "passed": 3, "pass_rate": 0.75}},
         "by_difficulty": {}, "failures": [], "ece": 0.07},
    ]
    md = render_markdown(demo, meta={"mode": "offline"}, gate_results=apply_gate(demo, {"qa": {"pass_rate": 0.85}}))
    assert "# NukeAgent" in md and "❌ FAIL" in md
    print(md[:400])
    print("✅ report 离线自测通过")
