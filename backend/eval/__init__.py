# backend/eval/__init__.py
# Agent 工业级评测（Evaluation Harness）
#
# 目录结构：
#   metrics.py     纯函数指标（accuracy / recall@k / MRR / nDCG / ECE / bootstrap CI / kappa / pass@k）
#   checks.py      通用断言引擎（equals / contains_all / source_hit / numeric_range …）
#   runner.py      评测执行器（MockTarget 离线跑 / 任意 callable 接真实 Agent）
#   judge.py       LLM-as-a-Judge 评分模板与解析（防位置偏见、与人工标注校准）
#   report.py      Markdown / JSON 报告渲染 + 基线对比
#   cli.py         命令行入口：python -m backend.eval.cli --suite all --mode offline --gate
#   datasets/      金标评测集（JSONL）
#   thresholds.json 发布门禁阈值
