# backend/eval/judge.py
# LLM-as-a-Judge（模型评审）：prompt 模板 + 输出解析 + 偏见消除 + 人工校准
#
# 工业级要点：
#   ① 维度化 rubric（1-5 分），每维度要求给一句 reason → 降低「拍脑袋打分」
#   ② 固定结构化 JSON 输出，代码硬校验
#   ③ 位置偏见（position bias）消除：pairwise 比较时 A/B 互换位置各跑一次，不一致算平局
#   ④ 与人工标注校准：抽检人工 labels 与 judge labels 算 agreement / Cohen's kappa
#   ⑤ Judge 与 SUT（被测模型）尽量不同族/不同版本，温度 0
#
# 自测：python backend/eval/judge.py

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

JUDGE_DIMENSIONS = {
    "faithfulness": "忠实度：回答是否完全由参考内容支持，无编造、无超出参考的内容",
    "relevance": "相关性：是否切中用户问题，不跑题",
    "completeness": "完整性：是否覆盖问题的关键要点",
    "citation": "引用规范：涉及数值/条款时是否标注来源",
}

JUDGE_PROMPT_TEMPLATE = """你是一名资深的 AI 评测专家。请根据给出的参考材料，对「待评回答」做 4 维评分（1-5 分整数）。

【评测维度】
- faithfulness 忠实度：回答是否完全由参考内容支持，无编造、无超出参考的内容
- relevance 相关性：是否切中用户问题，不跑题
- completeness 完整性：是否覆盖问题的关键要点
- citation 引用规范：涉及数值/条款时是否标注来源

【用户问题】
{question}

【参考材料（金标，可能为空）】
{reference}

【待评回答】
{answer}

严格按以下 JSON 返回（不要 Markdown 代码块、不要多余文字）：
{{
  "faithfulness": {{"score": <1-5>, "reason": "一句话依据"}},
  "relevance":    {{"score": <1-5>, "reason": "一句话依据"}},
  "completeness": {{"score": <1-5>, "reason": "一句话依据"}},
  "citation":     {{"score": <1-5>, "reason": "一句话依据"}},
  "overall_comment": "一句话总评"
}}"""

PAIRWISE_PROMPT_TEMPLATE = """你是资深 AI 评测专家。请比较两个回答 A 和 B，判断哪一个更好。
只看回答质量（准确性 / 相关性 / 完整性 / 是否编造），忽略长度与措辞风格。

【用户问题】
{question}

【参考材料】
{reference}

【回答 A】
{answer_a}

【回答 B】
{answer_b}

只输出一个词：A 或 B 或 TIE"""


def build_judge_prompt(question: str, answer: str, reference: str = "", contexts: str = "") -> str:
    ref = reference or contexts or "（无）"
    return JUDGE_PROMPT_TEMPLATE.format(question=question, reference=ref, answer=answer)


def parse_judge_response(text: str) -> Optional[Dict[str, Any]]:
    """从模型返回里抠出 JSON 并做硬校验；解析失败返回 None。"""
    if not text:
        return None
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for dim in JUDGE_DIMENSIONS:
        item = data.get(dim)
        if not isinstance(item, dict):
            return None
        score = item.get("score")
        if not isinstance(score, (int, float)) or not (1 <= score <= 5):
            return None
    return data


def normalize_judge_score(judged: Dict[str, Any]) -> float:
    """4 维平均分（1-5）→ 归一化到 0-1。"""
    scores = [float(judged[d]["score"]) for d in JUDGE_DIMENSIONS if d in judged]
    if not scores:
        return 0.0
    return round((sum(scores) / len(scores) - 1.0) / 4.0, 4)


def judge_pass(judged: Dict[str, Any], threshold: int = 4) -> bool:
    """所有维度 >= threshold 才算通过（严格模式：短板不可有）。"""
    return all(float(judged[d]["score"]) >= threshold for d in JUDGE_DIMENSIONS if d in judged)


def resolve_pairwise(winner_ab: str, winner_ba: str) -> str:
    """位置交换后合并两次比较结果：两次一致才有效，否则算平局（消除 position bias）。"""
    w1 = (winner_ab or "").strip().upper()
    w2 = (winner_ba or "").strip().upper()
    if w1 == "TIE" or w2 == "TIE":
        return "TIE"
    if w1 == "A" and w2 == "B":
        return "A"
    if w1 == "B" and w2 == "A":
        return "B"
    return "TIE"


def judge_human_agreement(human_labels: Sequence, judge_labels: Sequence) -> Dict[str, float]:
    """LLM Judge 与人工标注的一致性：agreement + Cohen's kappa。"""
    from backend.eval.metrics import accuracy, cohen_kappa

    return {
        "n": len(human_labels),
        "agreement": round(accuracy(human_labels, judge_labels), 4),
        "kappa": round(cohen_kappa(human_labels, judge_labels), 4),
    }


if __name__ == "__main__":
    sample = json.dumps({
        "faithfulness": {"score": 5, "reason": "完全依据参考"},
        "relevance": {"score": 4, "reason": "切题"},
        "completeness": {"score": 4, "reason": "要点基本覆盖"},
        "citation": {"score": 4, "reason": "有引用"},
        "overall_comment": "整体不错",
    }, ensure_ascii=False)
    judged = parse_judge_response("```json\n" + sample + "\n```")
    assert judged is not None
    assert normalize_judge_score(judged) == round((4.25 - 1) / 4, 4)
    assert judge_pass(judged, threshold=4) is True
    assert parse_judge_response("not json") is None
    assert resolve_pairwise("A", "B") == "A" and resolve_pairwise("A", "A") == "TIE"
    print("✅ judge 离线自测通过")
