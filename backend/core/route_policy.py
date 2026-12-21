# backend/core/route_policy.py
# 路由策略（纯函数、零依赖）：label 枚举校验 + 置信度 clamp + 低置信度转 clarify
#
# 把策略从 API 层（unified_chat）里抽出来，便于离线单测与复用：
#   · 非法/未知 label → 回退默认 label（qa）
#   · confidence 不在 [0,1] → clamp
#   · 非 clarify 且 confidence < threshold → 转 clarify（宁可追问，不要静默路由错 Agent）
#
# 离线自测：python backend/core/route_policy.py

from __future__ import annotations

VALID_LABELS = frozenset({
    "qa", "safety_exam", "opreport", "interview", "multi_agent", "clarify",
})

DEFAULT_LABEL = "qa"
DEFAULT_CONFIDENCE_THRESHOLD = 0.6
_MAX_REASON_CHARS = 300


def normalize_label(label: str | None, default: str = DEFAULT_LABEL) -> str:
    """把 LLM 返回的 label 归一化到合法枚举；非法值回退 default。"""
    value = str(label or "").strip().lower()
    if value in VALID_LABELS:
        return value
    return default if default in VALID_LABELS else DEFAULT_LABEL


def clamp_confidence(confidence) -> float:
    try:
        value = float(confidence)
    except (TypeError, ValueError):
        value = 0.0
    if value != value:          # NaN
        return 0.0
    return max(0.0, min(1.0, value))


def resolve_route_policy(
    label: str | None,
    confidence,
    reason: str = "",
    *,
    threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    default_label: str = DEFAULT_LABEL,
) -> tuple[str, float, str]:
    """路由策略决策：返回 (label, confidence, reason)。

    - label 非法 → default_label
    - confidence clamp 到 [0,1]
    - 非 clarify 且置信度低于阈值 → 转 clarify，并在 reason 中记录原判断
    """
    normalized = normalize_label(label, default=default_label)
    conf = clamp_confidence(confidence)
    text = str(reason or "")[:_MAX_REASON_CHARS]
    try:
        thr = float(threshold)
    except (TypeError, ValueError):
        thr = DEFAULT_CONFIDENCE_THRESHOLD
    if normalized != "clarify" and conf < thr:
        text = f"路由置信度不足（{conf:.2f} < {thr:.2f}），转澄清追问；原判断：{text}"[:_MAX_REASON_CHARS]
        normalized = "clarify"
    return normalized, conf, text


if __name__ == "__main__":
    assert normalize_label(" QA ") == "qa"
    assert normalize_label("unknown") == "qa"
    assert clamp_confidence(1.7) == 1.0 and clamp_confidence(-1) == 0.0
    lab, conf, reason = resolve_route_policy("opreport", 0.42, "用户提到报告")
    assert lab == "clarify" and "置信度不足" in reason
    lab2, _, _ = resolve_route_policy("opreport", 0.9, "ok")
    assert lab2 == "opreport"
    lab3, _, _ = resolve_route_policy("clarify", 0.2, "不明确")
    assert lab3 == "clarify"
    print("✅ route_policy 离线自测通过")
