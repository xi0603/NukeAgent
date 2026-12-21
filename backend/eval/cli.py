# backend/eval/cli.py
# Agent 工业级评测命令行入口
#
# 用法（在项目根目录 Nuke/ 下）：
#   python -m backend.eval.cli --suite all --mode offline --gate
#   python -m backend.eval.cli --suite qa --report docs/eval_report.md --json-out docs/eval_report.json
#   python -m backend.eval.cli --suite all --mode agent --gate --operator-id <真实运行人员UUID>
#
# 说明：--mode offline 用数据集自带的 mock_output 跑框架自测（不需要任何外部服务）；
#      --mode agent   用 AgentTarget 调真实生产代码路径（需要 DB/Milvus/DeepSeek/本地模型）。

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.eval.report import apply_gate, render_markdown, to_json, write_report  # noqa: E402
from backend.eval.runner import MockTarget, load_cases, run_dataset_dir, run_suite  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="NukeAgent Agent 工业级评测 CLI")
    parser.add_argument("--dataset-dir", default="backend/eval/datasets",
                        help="金标集目录（相对项目根目录）")
    parser.add_argument("--suite", default="all", help="suite 名（datasets/<suite>.jsonl）或 all")
    parser.add_argument("--mode", choices=["offline", "agent"], default="offline",
                        help="offline=mock_output 自测；agent=真实 Agent 生产路径")
    parser.add_argument("--operator-id", default="eval-user",
                        help="agent 模式使用的运行人员 ID（DB 相关套件建议传真实 UUID）")
    parser.add_argument("--tenant-id", default="tenant_default")
    parser.add_argument("--report", default="", help="Markdown 报告输出路径")
    parser.add_argument("--json-out", default="", help="JSON 报告输出路径")
    parser.add_argument("--gate", action="store_true", help="发布门禁：低于阈值返回非 0")
    parser.add_argument("--thresholds", default=str(Path(__file__).resolve().parent / "thresholds.json"))
    args = parser.parse_args(argv)

    if args.mode == "agent":
        from backend.eval.agent_target import AgentTarget
        target = AgentTarget(operator_id=args.operator_id, tenant_id=args.tenant_id)
        print(f"[agent mode] operator_id={args.operator_id} tenant_id={args.tenant_id}")
    else:
        target = MockTarget()

    dataset_dir = Path(args.dataset_dir)
    try:
        if args.suite == "all":
            reports = run_dataset_dir(str(dataset_dir), target)
        else:
            path = dataset_dir / f"{args.suite}.jsonl"
            if not path.exists():
                print(f"suite not found: {path}")
                return 2
            reports = [run_suite(load_cases(str(path)), target, suite=args.suite)]
    finally:
        # agent 模式：整个 suite 共用一个常驻事件循环，结束时统一关闭
        if hasattr(target, "close"):
            target.close()

    thresholds = {}
    tpath = Path(args.thresholds)
    if tpath.exists():
        thresholds = json.loads(tpath.read_text(encoding="utf-8"))
    gate_results = apply_gate(reports, thresholds) if args.gate else None

    # 控制台摘要
    print(f"{'suite':<12}{'cases':>8}{'passed':>8}{'pass_rate':>12}{'P95(ms)':>10}{'ECE':>8}{'R@3':>8}")
    for r in reports:
        latency95 = (r.get("latency_ms") or {}).get("p95", 0)
        ece_text = f"{r['ece']:.3f}" if r.get("ece") is not None else "-"
        retr_text = f"{r['retrieval']['recall@3']:.3f}" if r.get("retrieval") else "-"
        print(f"{r['suite']:<12}{r['total']:>8}{r['passed']:>8}{r['pass_rate']*100:>11.1f}%"
              f"{latency95:>10.1f}{ece_text:>8}{retr_text:>8}")

    if args.report:
        md = render_markdown(reports, meta={"mode": args.mode, "dataset_dir": str(dataset_dir)},
                             gate_results=gate_results)
        write_report(args.report, md)
        print("report written:", args.report)
    if args.json_out:
        write_report(args.json_out, to_json(reports))
        print("json written:", args.json_out)

    if gate_results is not None:
        for g in gate_results:
            print(f"GATE {g['suite']}: {g['pass_rate']*100:.1f}% vs threshold "
                  f"{g['threshold']*100:.1f}% -> {'PASS' if g['ok'] else 'FAIL'}")
        failed = [g for g in gate_results if not g["ok"]]
        if failed:
            print(f"❌ gate failed: {len(failed)} suite(s)")
            return 1
        print("✅ gate passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
