# backend/agents/critic/nodes.py
# 质疑评审 Agent 节点：整理证据 → 严刑拷打（结构化质疑+打分）→ 确定性卡口判定。

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from backend.agents.critic.state import CriticState, CriticVerdict
from backend.agents.critic.prompts import (
    CRITIC_SYSTEM_PROMPT,
    OPREPORT_CHALLENGE_PROMPT,
    SAFETY_EXAM_CHALLENGE_PROMPT,
)
from backend.core.guardrails import UNTRUSTED_NOTICE, wrap_untrusted
from backend.core.llm_factory import get_structured_llm
from backend.core.logger import get_logger

logger = get_logger(__name__)

_MAX_SOURCE_CHARS = 6000     # 送进评审的原文节选上限，防止 token 失控


def _clip(text: Any, limit: int = _MAX_SOURCE_CHARS) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[:limit] + "\n…（已截断）"


# ──────────────────────────────────────────────────────────────
# 节点①：prepare_evidence —— 把上游产出整理成可评审的材料
# ──────────────────────────────────────────────────────────────

def _format_opreport_sections(payload: dict) -> dict:
    dims = payload.get("dimension_scores") or []
    dim_lines = []
    for d in dims:
        failed = "【评审失败】" if d.get("failed") else ""
        dim_lines.append(
            f"  · {d.get('dimension', d.get('key', '?'))}（权重 {d.get('weight', 0)}）"
            f"{failed} 得分：{d.get('score', 'N/A')}；问题：{d.get('issues', [])}；建议：{d.get('suggestions', [])}"
        )

    issues = payload.get("issues") or []
    issue_lines = [
        f"  {i+1}. [{it.get('priority', '?')}] [{it.get('dimension', '?')}] "
        f"{it.get('description', '')}（位置：{it.get('location', '')}；建议：{it.get('suggestion', '')}）"
        for i, it in enumerate(issues)
    ]

    summary = payload.get("summary") or {}
    summary_text = (
        f"亮点={summary.get('highlights', [])}；核心改进={summary.get('core_improvements', [])}；"
        f"综合评语={summary.get('overall_comment', '')}；岗位胜任度={summary.get('fit_assessment', '')}"
    )

    structured = payload.get("structured") or {}
    st_lines = []
    if structured.get("operator_name"):
        st_lines.append(f"运行人员：{structured.get('operator_name')}")
    if structured.get("shift_post"):
        st_lines.append(f"岗位：{structured.get('shift_post')}")
    if structured.get("events"):
        st_lines.append(f"事件数：{len(structured.get('events', []))}")
    if structured.get("shift_records"):
        st_lines.append(f"值班记录：{len(structured.get('shift_records', []))} 段")

    return {
        "dimension_scores_text": "\n".join(dim_lines) or "（无维度评分）",
        "issues_text": "\n".join(issue_lines) or "（无问题清单）",
        "summary_text": summary_text or "（无整体评价）",
        "structured_summary": "；".join(st_lines) or "（无结构化摘要）",
    }


def _format_safety_exam_sections(payload: dict) -> dict:
    by_question = payload.get("by_question") or payload.get("pre_review_summary", {}).get("by_question") or []
    q_lines = []
    for q in by_question:
        pts = q.get("point_results") or []
        pt_text = "；".join(
            f"{p.get('point_desc', '')}:{p.get('point_score', '')}分/{'得分' if p.get('earned') else '未得分'}"
            for p in pts
        )
        q_lines.append(
            f"  第{q.get('question_no', '?')}题 [{q.get('question_type', '?')}] "
            f"得分 {q.get('score', q.get('final_score', 0))}/{q.get('full_score', 0)} "
            f"needs_review={q.get('needs_review', False)} "
            f"| 作答：{_clip(q.get('operator_answer', ''), 220)} "
            f"| 参考答案：{_clip(q.get('correct_answer', ''), 180)} "
            f"| 评语：{_clip(q.get('ai_feedback', q.get('overall_comment', '')), 220)}"
            + (f" | 得分点：{pt_text}" if pt_text else "")
        )

    wp = payload.get("weak_points") or []
    wp_lines = [
        f"  · {w.get('tag', '?')}（错 {w.get('wrong_count', 0)} 题，题号 {w.get('question_nos', [])}）：{w.get('suggestion', '')}"
        for w in wp
    ]

    return {
        "total_score": payload.get("total_score", payload.get("pre_review_summary", {}).get("total_score", 0)),
        "full_score": payload.get("full_score", payload.get("pre_review_summary", {}).get("full_score", 0)),
        "score_rate": payload.get("score_rate", payload.get("pre_review_summary", {}).get("score_rate", 0)),
        "needs_review_count": payload.get(
            "needs_review_count",
            payload.get("pre_review_summary", {}).get("needs_review_count", 0),
        ),
        "questions_text": "\n".join(q_lines) or "（无逐题批改结果）",
        "weak_points_text": "\n".join(wp_lines) or "（无薄弱点）",
        "weak_points_summary": payload.get("weak_points_summary", "") or "（无）",
    }


async def prepare_evidence_node(state: CriticState) -> dict:
    """整理评审材料：按 target_type 生成送进 LLM 的书面证据摘要。"""
    target_type = (state.get("target_type") or "").strip().lower()
    payload = state.get("target_payload") or {}
    if not isinstance(payload, dict):
        payload = {}

    source = _clip(state.get("source_text") or "", _MAX_SOURCE_CHARS)
    wrapped_source = wrap_untrusted(source, source="upstream_material", max_chars=len(source) or 1)

    if target_type == "opreport":
        sections = _format_opreport_sections(payload)
        prompt = OPREPORT_CHALLENGE_PROMPT.format(
            weighted_score=payload.get("weighted_score", payload.get("scores", {}).get("weighted_score", "N/A")),
            source_text=wrapped_source,
            **sections,
        )
    elif target_type == "safety_exam":
        sections = _format_safety_exam_sections(payload)
        prompt = SAFETY_EXAM_CHALLENGE_PROMPT.format(source_text=wrapped_source, **sections)
    else:
        # 未知类型：仍然执行通用质疑，但明确标记需要人工确认
        sections = {
            "dimension_scores_text": json.dumps(payload, ensure_ascii=False)[:6000],
            "issues_text": "（未知目标类型）",
            "summary_text": "",
            "structured_summary": "",
        }
        prompt = OPREPORT_CHALLENGE_PROMPT.format(
            weighted_score="N/A", source_text=wrapped_source, **sections
        )

    digest = prompt
    logger.info("critic.prepare_evidence_done", target_type=target_type,
                target_id=state.get("target_id", ""), digest_chars=len(digest))
    return {"evidence_digest": digest}


# ──────────────────────────────────────────────────────────────
# 节点②：challenge —— LLM 逐项质疑并打分（失败时保守转人工）
# ──────────────────────────────────────────────────────────────

def _failed_verdict(reason: str) -> dict:
    """质疑评审自身失败时的保守结论：不伪造通过，直接判 reject 交人工。"""
    return {
        "reasonableness_score": 0,
        "verdict": "reject",
        "confidence": 0.0,
        "overall_comment": f"质疑评审未能完成（{reason}），按保守策略转人工复核。",
        "findings": [{
            "category": "评审失败",
            "severity": "high",
            "target": "整体产出",
            "challenge": "质疑评审 Agent 未产出有效结论，无法确认上游结果是否合理",
            "evidence": reason[:500],
            "suggestion": "请人工复核上游 Agent 的全部产出",
        }],
        "item_assessments": [],
        "strengths": [],
    }


async def challenge_node(state: CriticState) -> dict:
    prompt = state.get("evidence_digest") or ""
    last_error = ""
    for attempt in range(2):
        try:
            structured_llm = get_structured_llm("critic", CriticVerdict)
            result: CriticVerdict = await structured_llm.ainvoke([
                SystemMessage(content=CRITIC_SYSTEM_PROMPT + "\n\n" + UNTRUSTED_NOTICE),
                HumanMessage(content=prompt),
            ])
            if result is None:
                raise ValueError("structured output returned None")
            verdict = result.model_dump()
            logger.info("critic.challenge_done", target_type=state.get("target_type", ""),
                        score=verdict.get("reasonableness_score"),
                        llm_verdict=verdict.get("verdict"))
            return {"challenge_result": verdict, "review_failed": False}
        except Exception as e:                       # noqa: BLE001
            last_error = f"{type(e).__name__}: {e}"
            logger.warning("critic.challenge_attempt_failed", attempt=attempt + 1, error=last_error)
            if attempt == 0:
                await asyncio.sleep(1)

    logger.error("critic.challenge_failed", error=last_error)
    return {"challenge_result": _failed_verdict(last_error), "review_failed": True}


# ──────────────────────────────────────────────────────────────
# 节点③：decide —— 确定性卡口（不把放行权交给 LLM 一句话）
# ──────────────────────────────────────────────────────────────

def decide_verdict(
    challenge_result: Optional[dict],
    threshold: Optional[float] = None,
    min_confidence: Optional[float] = None,
    review_failed: bool = False,
) -> dict:
    """纯函数：根据质疑结果做确定性放行判定（便于单测/追溯）。

    放行条件全部满足才 pass：
      1. 质疑评审未失败
      2. LLM verdict == "pass"
      3. reasonableness_score >= threshold（默认 80）
      4. confidence >= min_confidence（默认 0.6）
      5. 不存在 high 级质疑发现
    """
    if threshold is None or min_confidence is None:
        try:
            from backend.config import get_settings
            s = get_settings()
            threshold = float(getattr(s, "critic_pass_threshold", 80.0) or 80.0) if threshold is None else threshold
            min_confidence = float(getattr(s, "critic_min_confidence", 0.6) or 0.6) if min_confidence is None else min_confidence
        except Exception:                            # 测试/离线环境无配置时用默认值
            threshold = 80.0 if threshold is None else threshold
            min_confidence = 0.6 if min_confidence is None else min_confidence

    cr = challenge_result or {}
    score = int(max(0, min(100, int(cr.get("reasonableness_score", 0) or 0))))
    try:
        confidence = float(cr.get("confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    llm_verdict = str(cr.get("verdict", "reject") or "reject").strip().lower()
    findings = list(cr.get("findings") or [])
    high_findings = [f for f in findings if str((f or {}).get("severity", "")).lower() == "high"]

    reasons: list[str] = []
    passed = True
    if review_failed:
        passed = False
        reasons.append("质疑评审执行失败")
    if llm_verdict != "pass":
        passed = False
        reasons.append(f"质疑评审初步结论为 {llm_verdict or 'reject'}")
    if score < threshold:
        passed = False
        reasons.append(f"合理性得分 {score} 低于放行阈值 {threshold:g}")
    if confidence < min_confidence:
        passed = False
        reasons.append(f"判定置信度 {confidence:.2f} 低于阈值 {min_confidence:g}")
    if high_findings:
        passed = False
        reasons.append(f"存在 {len(high_findings)} 条 high 级质疑")

    verdict = "pass" if passed else "reject"
    if passed:
        reasons.append(f"合理性得分 {score}≥{threshold:g}、置信度 {confidence:.2f}≥{min_confidence:g}、无 high 级质疑")

    return {
        "verdict": verdict,
        "reasonableness_score": score,
        "confidence": round(confidence, 4),
        "findings": findings,
        "item_assessments": list(cr.get("item_assessments") or []),
        "overall_comment": str(cr.get("overall_comment") or ""),
        "strengths": list(cr.get("strengths") or []),
        "decision_reasons": reasons,
        "review_failed": bool(review_failed),
        "gate_status": "passed" if passed else "pending_human",
    }


async def decide_node(state: CriticState) -> dict:
    decision = decide_verdict(
        state.get("challenge_result"),
        review_failed=bool(state.get("review_failed", False)),
    )
    structured = {
        "critic": "质疑评审 Agent",
        "target_type": state.get("target_type", ""),
        "target_id": state.get("target_id", ""),
        **decision,
        "threshold": _safe_threshold(),
    }
    logger.info(
        "critic.decide_done",
        target_type=state.get("target_type", ""),
        target_id=state.get("target_id", ""),
        verdict=decision["verdict"],
        score=decision["reasonableness_score"],
        reasons=decision["decision_reasons"],
    )
    return {
        "verdict": decision["verdict"],
        "reasonableness_score": decision["reasonableness_score"],
        "confidence": decision["confidence"],
        "findings": decision["findings"],
        "item_assessments": decision["item_assessments"],
        "decision_reasons": decision["decision_reasons"],
        "fallback_used": False,
        "structured_output": structured,
    }


def _safe_threshold() -> float:
    try:
        from backend.config import get_settings
        return float(getattr(get_settings(), "critic_pass_threshold", 80.0) or 80.0)
    except Exception:
        return 80.0