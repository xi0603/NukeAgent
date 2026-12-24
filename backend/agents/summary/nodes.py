# backend/agents/summary/nodes.py
# 结果汇总 Agent 节点：整理输入 → LLM 汇总（失败时确定性降级）→ 产出结构化最终结果。

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from backend.agents.summary.state import SummaryState, FinalResult
from backend.agents.summary.prompts import SUMMARY_SYSTEM_PROMPT, SUMMARY_PROMPT
from backend.core.guardrails import UNTRUSTED_NOTICE, wrap_untrusted
from backend.core.llm_factory import get_structured_llm
from backend.core.logger import get_logger

logger = get_logger(__name__)

_TARGET_NAMES = {"opreport": "运行报告审查", "safety_exam": "安全月考试卷批改"}


def _clip_json(obj: Any, limit: int = 9000) -> str:
    try:
        text = json.dumps(obj or {}, ensure_ascii=False, default=str)
    except Exception:
        text = str(obj)
    return text if len(text) <= limit else text[:limit] + "…（已截断）"


def _base_score(target_type: str, payload: dict, human_decision: Optional[dict]) -> float:
    """确定性提取最终得分：人工改分优先，其次上游得分。"""
    hd = human_decision or {}
    for key in ("final_score", "override_weighted_score", "override_total_score"):
        if hd.get(key) is not None:
            try:
                return float(hd[key])
            except (TypeError, ValueError):
                pass
    if target_type == "opreport":
        try:
            return float(payload.get("weighted_score", (payload.get("scores") or {}).get("weighted_score", 0)) or 0)
        except (TypeError, ValueError):
            return 0.0
    if target_type == "safety_exam":
        pre = payload.get("pre_review_summary") or {}
        for src in (payload, pre):
            if src.get("final_score") is not None:
                try:
                    return float(src["final_score"])
                except (TypeError, ValueError):
                    pass
            if src.get("total_score") is not None:
                try:
                    return float(src["total_score"])
                except (TypeError, ValueError):
                    pass
    return 0.0


def _release_status(human_decision: Optional[dict]) -> str:
    if not human_decision:
        return "auto_released"
    action = str(human_decision.get("action", "approve") or "approve").lower()
    return "human_approved" if action == "approve" else "human_modified"


async def collect_node(state: SummaryState) -> dict:
    target_type = (state.get("target_type") or "").strip().lower()
    payload = state.get("target_payload") or {}
    critic = state.get("critic_result") or {}
    human = state.get("human_decision")

    safe_payload = wrap_untrusted(_clip_json(payload), source="upstream_result", max_chars=9000)
    safe_critic = wrap_untrusted(_clip_json(critic, 4000), source="critic_result", max_chars=4000)

    if human:
        human_text = wrap_untrusted(_clip_json(human, 3000), source="human_decision", max_chars=3000)
    else:
        human_text = "（无人工介入，质疑评审通过后自动放行）"

    prompt = SUMMARY_PROMPT.format(
        target_type_name=_TARGET_NAMES.get(target_type, target_type or "未知类型"),
        target_id=state.get("target_id", ""),
        payload_text=safe_payload,
        critic_text=safe_critic,
        human_text=human_text,
    )
    return {"evidence_digest": prompt}


def _fallback_final(state: SummaryState) -> dict:
    """LLM 汇总失败时的确定性降级：不编造内容，保守给出 high 风险与人工复核提示。"""
    target_type = (state.get("target_type") or "").lower()
    payload = state.get("target_payload") or {}
    critic = state.get("critic_result") or {}
    human = state.get("human_decision")
    score = _base_score(target_type, payload, human)
    findings = critic.get("findings") or []
    return {
        "title": f"{_TARGET_NAMES.get(target_type, target_type)}最终结论",
        "final_score": score,
        "final_conclusion": f"自动汇总失败，已保留原始得分 {score:g}。"
                            + ("人工已介入处理。" if human else "请人工复核后发布。"),
        "critic_verdict_summary": f"质疑评审得分 {critic.get('reasonableness_score', 0)}，"
                                  f"{len(findings)} 条质疑（自动汇总失败，未进一步归纳）。",
        "human_decision_summary": "人工已提交处理决定。" if human else "无人工介入（自动放行）。",
        "key_findings": [str(f.get("challenge", "")) for f in findings[:5] if isinstance(f, dict)],
        "required_actions": ["请人工复核原始结果与质疑意见"],
        "risk_level": "high",
    }


async def summarize_node(state: SummaryState) -> dict:
    prompt = state.get("evidence_digest") or ""
    last_error = ""
    for attempt in range(2):
        try:
            structured_llm = get_structured_llm("summary", FinalResult)
            result: FinalResult = await structured_llm.ainvoke([
                SystemMessage(content=SUMMARY_SYSTEM_PROMPT + "\n\n" + UNTRUSTED_NOTICE),
                HumanMessage(content=prompt),
            ])
            if result is None:
                raise ValueError("structured output returned None")
            out = result.model_dump()
            # 代码层强制校准：得分以确定性口径为准，释放状态/风险等级必须合法
            out["final_score"] = _base_score(
                (state.get("target_type") or "").lower(),
                state.get("target_payload") or {},
                state.get("human_decision"),
            )
            if str(out.get("risk_level", "")).lower() not in ("low", "medium", "high"):
                out["risk_level"] = "medium"
            else:
                out["risk_level"] = str(out["risk_level"]).lower()
            logger.info("summary.summarize_done", target_type=state.get("target_type", ""),
                        final_score=out["final_score"])
            return {"final_output": out, "fallback_used": False}
        except Exception as e:                       # noqa: BLE001
            last_error = f"{type(e).__name__}: {e}"
            logger.warning("summary.summarize_attempt_failed", attempt=attempt + 1, error=last_error)
            if attempt == 0:
                await asyncio.sleep(1)

    logger.error("summary.summarize_failed", error=last_error)
    return {"final_output": _fallback_final(state), "fallback_used": True}


async def finalize_node(state: SummaryState) -> dict:
    final_output = dict(state.get("final_output") or _fallback_final(state))
    status = _release_status(state.get("human_decision"))
    final_output["release_status"] = status

    structured_output = {
        "agent": "结果汇总 Agent",
        "target_type": state.get("target_type", ""),
        "target_id": state.get("target_id", ""),
        "release_status": status,
        "final_result": final_output,
        "fallback_used": bool(state.get("fallback_used", False)),
    }
    logger.info("summary.finalize_done", target_type=state.get("target_type", ""),
                target_id=state.get("target_id", ""), release_status=status)
    return {"structured_output": structured_output}