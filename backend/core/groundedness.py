# backend/core/groundedness.py
# 答案级引用一致性（groundedness）校验器 —— QA 的 Generate → Verify → Repair 的 Verify 环节
#
# 设计目标：不依赖任何第三方库 / 不调用 LLM，用确定性规则回答一个问题——
#   「这段 RAG 回答，有多少能被检索到的参考内容支撑？」
#
# 三个信号：
#   1) coverage        词面覆盖度：回答正文的字符 bigram 命中「参考内容 + 来源名」的比例
#   2) numeric_support 数值支撑度：回答中出现的数值，能在参考内容中找到的比例
#                      （核电场景：具体数值/限值必须可溯源，不能由模型编造）
#   3) citation        来源引用：回答正文点名了哪些来源（source_name 的段落）
#
# 判定（阈值可通过 config 调整）：
#   grounded = coverage >= min_coverage
#              and numeric_support >= min_numeric_support
#              and (citation_ok or coverage >= STRONG_GROUNDING_COVERAGE)
#   citation_ok = 至少点名了一个来源；或覆盖度 >= 0.55 视为强词面支撑
#
# 离线自测：python backend/core/groundedness.py

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

DEFAULT_MIN_COVERAGE = 0.35
DEFAULT_MIN_NUMERIC_SUPPORT = 0.8
STRONG_GROUNDING_COVERAGE = 0.55
MIN_ANSWER_CHARS = 8

_ALNUM_CJK_RE = re.compile(r"[0-9a-z一-鿿]+")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_SOURCE_SPLIT_RE = re.compile(r"[>›/|｜]")
_LEADING_INDEX_RE = re.compile(r"^[\s\d.、]+")


def _stream(text: str) -> str:
    """归一化文本流：NFKC + 小写，只保留数字/字母/中文（去空白与标点）。"""
    norm = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(_ALNUM_CJK_RE.findall(norm))


def _bigrams(stream: str) -> set[str]:
    if not stream:
        return set()
    if len(stream) == 1:
        return {stream}
    return {stream[i:i + 2] for i in range(len(stream) - 1)}


def _source_segments(source_name: str) -> list[str]:
    """把 "技术规格书 > 第3章 > 3.2 反应堆保护系统" 拆成可用于匹配的段落流。"""
    segments: list[str] = []
    for part in _SOURCE_SPLIT_RE.split(str(source_name or "")):
        part = _LEADING_INDEX_RE.sub("", part)      # 去掉前导编号（"3.2 "）
        seg = _stream(part)
        if len(seg) >= 2:
            segments.append(seg)
    return segments


@dataclass
class GroundednessResult:
    """一次 groundedness 校验的结果（可直接 JSON 序列化进结构化输出 / trace）。"""
    grounded: bool
    score: float
    coverage: float
    numeric_support: float
    cited_sources: list[str] = field(default_factory=list)
    unsupported_numbers: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "grounded": self.grounded,
            "score": round(self.score, 4),
            "coverage": round(self.coverage, 4),
            "numeric_support": round(self.numeric_support, 4),
            "cited_sources": list(self.cited_sources),
            "unsupported_numbers": list(self.unsupported_numbers),
            "reason": self.reason,
        }


def _resolve_thresholds(min_coverage, min_numeric_support) -> tuple[float, float]:
    """缺省阈值从配置中心读取；无配置环境回退到模块默认值。"""
    if min_coverage is None or min_numeric_support is None:
        try:
            from backend.config import get_settings
            settings = get_settings()
            if min_coverage is None:
                min_coverage = float(
                    getattr(settings, "groundedness_min_coverage", DEFAULT_MIN_COVERAGE)
                    or DEFAULT_MIN_COVERAGE
                )
            if min_numeric_support is None:
                min_numeric_support = float(
                    getattr(settings, "groundedness_min_numeric_support", DEFAULT_MIN_NUMERIC_SUPPORT)
                    or DEFAULT_MIN_NUMERIC_SUPPORT
                )
        except Exception:
            pass
    mc = DEFAULT_MIN_COVERAGE if min_coverage is None else float(min_coverage)
    mn = DEFAULT_MIN_NUMERIC_SUPPORT if min_numeric_support is None else float(min_numeric_support)
    return mc, mn


def verify_groundedness(
    answer_body: str,
    chunks: list[str] | None,
    sources: list[str] | None = None,
    *,
    min_coverage: float | None = None,
    min_numeric_support: float | None = None,
) -> GroundednessResult:
    """确定性校验回答正文与参考内容的一致性。

    Args:
        answer_body: LLM 生成的回答正文（不含「📚 参考来源」页脚）
        chunks:      精排后送入生成的参考 chunk 文本
        sources:     来源标注列表（source_name）
        min_coverage / min_numeric_support: 可覆盖阈值（默认读配置）

    Returns:
        GroundednessResult
    """
    chunk_list = [str(c) for c in (chunks or []) if c]
    source_list = [str(s) for s in (sources or []) if s]
    min_cov, min_num = _resolve_thresholds(min_coverage, min_numeric_support)

    if not chunk_list:
        return GroundednessResult(
            grounded=False, score=0.0, coverage=0.0, numeric_support=0.0,
            reason="no_reference",
        )

    answer_norm = unicodedata.normalize("NFKC", str(answer_body or ""))
    answer_stream = _stream(answer_body)
    if len(answer_stream) < MIN_ANSWER_CHARS:
        return GroundednessResult(
            grounded=False, score=0.0, coverage=0.0, numeric_support=0.0,
            reason="answer_too_short",
        )

    context_raw = "\n".join(chunk_list + source_list)
    context_stream = _stream(context_raw)
    answer_grams = _bigrams(answer_stream)
    context_grams = _bigrams(context_stream)
    coverage = (len(answer_grams & context_grams) / len(answer_grams)) if answer_grams else 0.0

    # 数值支撑：回答里的每个数值都必须在参考内容中出现（核电：数值不能编造）
    context_norm = unicodedata.normalize("NFKC", context_raw).lower()
    numbers = list(dict.fromkeys(_NUMBER_RE.findall(answer_norm)))
    unsupported_numbers = [n for n in numbers if n not in context_norm]
    numeric_support = (
        (len(numbers) - len(unsupported_numbers)) / len(numbers) if numbers else 1.0
    )

    # 来源引用：回答正文是否点名了某个来源（source_name 的任意段落）
    cited_sources: list[str] = []
    for src in source_list:
        if any(seg in answer_stream for seg in _source_segments(src)):
            cited_sources.append(src)
    citation_ok = bool(cited_sources) or not source_list

    reasons: list[str] = []
    if coverage < min_cov:
        reasons.append("low_coverage")
    if numeric_support < min_num:
        reasons.append("unsupported_numbers")
    if not (citation_ok or coverage >= STRONG_GROUNDING_COVERAGE):
        reasons.append("no_citation")

    grounded = not reasons
    score = 0.7 * coverage + 0.3 * numeric_support
    return GroundednessResult(
        grounded=grounded,
        score=score,
        coverage=coverage,
        numeric_support=numeric_support,
        cited_sources=cited_sources,
        unsupported_numbers=unsupported_numbers,
        reason="ok" if grounded else ",".join(reasons),
    )


if __name__ == "__main__":
    chunks = [
        "技术规格书第3章规定：反应堆保护系统紧急停堆整定值为 15.5 MPa，达到整定值后自动触发紧急停堆。"
    ]
    sources = ["技术规格书 > 第3章 > 3.2 反应堆保护系统"]

    ok = verify_groundedness(
        "根据技术规格书第3章，反应堆保护系统紧急停堆整定值为 15.5 MPa，达到整定值后自动触发紧急停堆。",
        chunks, sources,
    )
    assert ok.grounded is True, ok.to_dict()

    bad_num = verify_groundedness(
        "根据技术规格书，反应堆保护系统紧急停堆整定值为 99.9 MPa。", chunks, sources,
    )
    assert bad_num.grounded is False and "unsupported_numbers" in bad_num.reason, bad_num.to_dict()

    unrelated = verify_groundedness(
        "今天天气不错，适合出去散步。", chunks, sources,
    )
    assert unrelated.grounded is False and "low_coverage" in unrelated.reason, unrelated.to_dict()
    print("✅ groundedness 离线自测通过")
