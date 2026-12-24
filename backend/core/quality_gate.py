# backend/core/quality_gate.py
# 质量闸门服务：把「质疑评审 Agent → 判定 → 人在环 → 结果汇总 Agent」串成统一闭环。
#
# 流程（运行报告审查 / 安全月考试卷批改 共用）：
#   1. 上游 Agent 产出结果
#   2. run_quality_gate() 调质疑评审 Agent（经 Orchestrator.run_job 统一治理）
#   3. 确定性卡口判定在 Critic 图内完成：
#        pass   → 自动放行 → 立即调结果汇总 Agent → 写入 final_result
#        reject → 写入 quality_audits(status=pending_human)，等待人工处理
#   4. resolve_human_audit() 人工（examiner/admin）处理后 → 结果汇总 Agent 产出最终结果
#
# 表：quality_audits（见 scripts/init_db.sql / backend/db/migrations.py）

from __future__ import annotations

import json
import uuid
from typing import Any, Optional

from sqlalchemy import text

from backend.core.logger import get_logger

logger = get_logger(__name__)

TARGET_OPREPORT = "opreport"
TARGET_SAFETY_EXAM = "safety_exam"

STATUS_PASSED = "passed"
STATUS_PENDING_HUMAN = "pending_human"
STATUS_RESOLVING = "resolving"
STATUS_HUMAN_RESOLVED = "human_resolved"


# ──────────────────────────────────────────────────────────────
# 小型工具
# ──────────────────────────────────────────────────────────────

def _to_obj(v: Any) -> Any:
    """兼容 asyncpg 已解析 JSONB 与字符串两种返回形态。"""
    if v is None:
        return None
    if isinstance(v, (dict, list)):
        return v
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return v
    return v


def _dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def _row_to_dict(row: Any) -> Optional[dict]:
    if not row:
        return None
    d = dict(row)
    for key in ("target_payload", "critic_output", "human_decision", "final_result"):
        if key in d:
            d[key] = _to_obj(d[key])
    return d


def _critic_failure_output(target_type: str, target_id: str, error: str) -> dict:
    """质疑评审 Agent 整体异常时的保守结论：一律转人工。"""
    return {
        "critic": "质疑评审 Agent",
        "target_type": target_type,
        "target_id": target_id,
        "verdict": "reject",
        "reasonableness_score": 0,
        "confidence": 0.0,
        "overall_comment": f"质疑评审 Agent 执行异常（{error[:300]}），按保守策略转人工处理。",
        "findings": [{
            "category": "评审失败",
            "severity": "high",
            "target": "整体产出",
            "challenge": "质疑评审未能完成，无法确认结果合理性",
            "evidence": error[:500],
            "suggestion": "请人工复核上游 Agent 全部产出",
        }],
        "item_assessments": [],
        "strengths": [],
        "decision_reasons": [f"质疑评审异常: {error[:300]}"],
        "review_failed": True,
        "gate_status": STATUS_PENDING_HUMAN,
    }


# ──────────────────────────────────────────────────────────────
# 调用两个新 Agent（统一走 Orchestrator.run_job 治理）
# ──────────────────────────────────────────────────────────────

async def _invoke_critic(
    target_type: str, target_id: str, operator_id: str, tenant_id: str,
    payload: dict, source_text: str = "",
) -> dict:
    from backend.core.orchestrator import AgentType, get_orchestrator

    session_id = f"critic_{target_type}_{target_id}"
    initial_state = {
        "messages": [],
        "operator_id": operator_id,
        "tenant_id": tenant_id,
        "session_id": session_id,
        "target_type": target_type,
        "target_id": target_id,
        "target_payload": payload or {},
        "source_text": source_text or "",
        "evidence_digest": "",
        "challenge_result": None,
        "verdict": "reject",
        "reasonableness_score": 0,
        "confidence": 0.0,
        "findings": [],
        "item_assessments": [],
        "decision_reasons": [],
        "review_failed": False,
        "fallback_used": False,
        "structured_output": None,
    }
    result = await get_orchestrator().run_job(
        agent_type=AgentType.CRITIC,
        operator_id=operator_id,
        tenant_id=tenant_id,
        session_id=session_id,
        initial_state=initial_state,
    )
    out = (result or {}).get("structured_output")
    if not isinstance(out, dict):
        raise RuntimeError("critic agent returned no structured_output")
    return out


async def _invoke_summary(
    target_type: str, target_id: str, operator_id: str, tenant_id: str,
    target_payload: dict, critic_result: dict, human_decision: Optional[dict],
) -> dict:
    from backend.core.orchestrator import AgentType, get_orchestrator

    session_id = f"summary_{target_type}_{target_id}"
    initial_state = {
        "messages": [],
        "operator_id": operator_id,
        "tenant_id": tenant_id,
        "session_id": session_id,
        "target_type": target_type,
        "target_id": target_id,
        "target_payload": target_payload or {},
        "critic_result": critic_result or {},
        "human_decision": human_decision,
        "evidence_digest": None,
        "final_output": None,
        "fallback_used": False,
        "structured_output": None,
    }
    result = await get_orchestrator().run_job(
        agent_type=AgentType.SUMMARY,
        operator_id=operator_id,
        tenant_id=tenant_id,
        session_id=session_id,
        initial_state=initial_state,
    )
    out = (result or {}).get("structured_output")
    if not isinstance(out, dict):
        raise RuntimeError("summary agent returned no structured_output")
    return out


# ──────────────────────────────────────────────────────────────
# quality_audits 读写
# ──────────────────────────────────────────────────────────────

async def _save_audit(
    target_type: str, target_id: str, operator_id: str, tenant_id: str,
    target_payload: dict, critic_output: dict, error_msg: Optional[str] = None,
) -> dict:
    from backend.dependencies import AsyncSessionLocal

    audit_id = str(uuid.uuid4())
    verdict = str(critic_output.get("verdict", "reject")).lower()
    status = STATUS_PASSED if verdict == "pass" else STATUS_PENDING_HUMAN
    try:
        score = int(critic_output.get("reasonableness_score", 0) or 0)
    except (TypeError, ValueError):
        score = 0
    try:
        confidence = float(critic_output.get("confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    async with AsyncSessionLocal() as session:
        row = (await session.execute(
            text("""
                INSERT INTO quality_audits
                    (id, tenant_id, operator_id, target_type, target_id, status, verdict,
                     reasonableness_score, confidence, target_payload, critic_output, error_msg,
                     created_at, updated_at)
                VALUES
                    (:id, :tenant_id, :operator_id, :target_type, :target_id, :status, :verdict,
                     :score, :confidence, CAST(:target_payload AS JSONB), CAST(:critic_output AS JSONB),
                     :error_msg, NOW(), NOW())
                ON CONFLICT (target_type, target_id) DO UPDATE SET
                    tenant_id = EXCLUDED.tenant_id,
                    operator_id = EXCLUDED.operator_id,
                    status = EXCLUDED.status,
                    verdict = EXCLUDED.verdict,
                    reasonableness_score = EXCLUDED.reasonableness_score,
                    confidence = EXCLUDED.confidence,
                    target_payload = EXCLUDED.target_payload,
                    critic_output = EXCLUDED.critic_output,
                    error_msg = EXCLUDED.error_msg,
                    human_decision = NULL,
                    human_handler_id = NULL,
                    human_handled_at = NULL,
                    final_result = NULL,
                    updated_at = NOW()
                RETURNING id
            """),
            {
                "id": audit_id,
                "tenant_id": tenant_id,
                "operator_id": str(operator_id or ""),
                "target_type": target_type,
                "target_id": str(target_id),
                "status": status,
                "verdict": verdict,
                "score": score,
                "confidence": confidence,
                "target_payload": _dumps(target_payload or {}),
                "critic_output": _dumps(critic_output or {}),
                "error_msg": (error_msg or "")[:1000] or None,
            },
        )).fetchone()
        await session.commit()
    new_id = str(row[0]) if row else audit_id
    logger.info("quality_gate.audit_saved", audit_id=new_id, target_type=target_type,
                target_id=target_id, status=status, score=score)
    return await get_audit_by_id(new_id) or {}


async def get_audit_by_id(audit_id: str) -> Optional[dict]:
    from backend.dependencies import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        row = (await session.execute(
            text("SELECT * FROM quality_audits WHERE id = :id"), {"id": audit_id}
        )).mappings().fetchone()
    return _row_to_dict(row)


async def get_audit_by_target(target_type: str, target_id: str) -> Optional[dict]:
    from backend.dependencies import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        row = (await session.execute(
            text("SELECT * FROM quality_audits WHERE target_type = :t AND target_id = :i"),
            {"t": target_type, "i": str(target_id)},
        )).mappings().fetchone()
    return _row_to_dict(row)


async def list_pending_audits(tenant_id: str, limit: int = 100) -> list[dict]:
    from backend.dependencies import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            text("""
                SELECT * FROM quality_audits
                WHERE tenant_id = :tid AND status = :st
                ORDER BY updated_at DESC
                LIMIT :limit
            """),
            {"tid": tenant_id, "st": STATUS_PENDING_HUMAN, "limit": limit},
        )).mappings().all()
    return [_row_to_dict(r) for r in rows]


async def _update_audit_final(
    audit_id: str, summary_output: dict, human_decision: Optional[dict],
    status: str, handler_id: Optional[str] = None,
    target_payload: Optional[dict] = None, error_msg: Optional[str] = None,
) -> dict:
    from backend.dependencies import AsyncSessionLocal

    final_result = summary_output.get("final_result") if isinstance(summary_output, dict) else summary_output
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("""
                UPDATE quality_audits
                SET status = :status,
                    final_result = CAST(:final_result AS JSONB),
                    human_decision = CAST(:human_decision AS JSONB),
                    human_handler_id = COALESCE(:handler_id, human_handler_id),
                    human_handled_at = CASE WHEN :handler_id IS NOT NULL THEN NOW() ELSE human_handled_at END,
                    target_payload = COALESCE(CAST(:target_payload AS JSONB), target_payload),
                    error_msg = COALESCE(:error_msg, error_msg),
                    updated_at = NOW()
                WHERE id = :id
            """),
            {
                "id": audit_id,
                "status": status,
                "final_result": _dumps(final_result or {}),
                "human_decision": _dumps(human_decision) if human_decision is not None else None,
                "handler_id": handler_id,
                "target_payload": _dumps(target_payload) if target_payload is not None else None,
                "error_msg": error_msg,
            },
        )
        await session.commit()
    return await get_audit_by_id(audit_id) or {}


# ──────────────────────────────────────────────────────────────
# 对外的核心入口
# ──────────────────────────────────────────────────────────────

async def run_quality_gate(
    target_type: str,
    target_id: str,
    operator_id: str,
    tenant_id: str,
    payload: dict,
    source_text: str = "",
) -> dict:
    """上游 Agent 产出后调用：质疑评审 → 判定 → 通过则汇总最终结果，不通过转人工。"""
    error_msg = None
    try:
        critic_output = await _invoke_critic(
            target_type, target_id, operator_id, tenant_id, payload, source_text
        )
    except Exception as e:                           # noqa: BLE001
        error_msg = f"{type(e).__name__}: {e}"
        logger.error("quality_gate.critic_failed", target_type=target_type,
                     target_id=target_id, error=error_msg, exc_info=True)
        critic_output = _critic_failure_output(target_type, target_id, error_msg)

    audit = await _save_audit(
        target_type, target_id, operator_id, tenant_id, payload, critic_output, error_msg
    )

    if audit.get("status") == STATUS_PASSED:
        try:
            summary_output = await _invoke_summary(
                target_type, target_id, operator_id, tenant_id,
                payload, critic_output, human_decision=None,
            )
            audit = await _update_audit_final(audit["id"], summary_output, None, STATUS_PASSED)
            logger.info("quality_gate.auto_released", target_type=target_type,
                        target_id=target_id, audit_id=audit["id"])
        except Exception as e:                       # noqa: BLE001
            logger.error("quality_gate.summary_failed_auto", target_id=target_id,
                         error=str(e), exc_info=True)
            # 汇总失败不伪造通过：降级为人工处理（保留质疑通过结论，由人工确认后重试汇总）
            audit = await _update_audit_final(
                audit["id"], {}, None, STATUS_PENDING_HUMAN,
                error_msg=f"结果汇总失败：{type(e).__name__}: {e}"[:1000],
            )
    else:
        logger.warning("quality_gate.pending_human", target_type=target_type,
                       target_id=target_id, audit_id=audit.get("id"),
                       score=audit.get("reasonableness_score"))
    return audit


async def resolve_human_audit(
    audit_id: str,
    tenant_id: str,
    reviewer_id: str,
    decision: dict,
) -> dict:
    """人工处理 pending_human 审计：原子占位 → （安全月考恢复图发布）→ 结果汇总 → 落最终结果。

    decision: {"action": "approve"|"modify", "note": "...", "modifications": [...],
               "final_score": optional, "override_comment": optional}
    """
    from backend.dependencies import AsyncSessionLocal

    # ① 原子占位：只有 pending_human 才能进入 resolving（防并发重复处理）
    async with AsyncSessionLocal() as session:
        claimed = (await session.execute(
            text("""
                UPDATE quality_audits SET status = :resolving, updated_at = NOW()
                WHERE id = :id AND tenant_id = :tid AND status = :pending
                RETURNING id
            """),
            {"resolving": STATUS_RESOLVING, "id": audit_id, "tid": tenant_id,
             "pending": STATUS_PENDING_HUMAN},
        )).fetchone()
        await session.commit()
    if not claimed:
        existing = await get_audit_by_id(audit_id)
        if not existing:
            raise LookupError("质量审计记录不存在")
        raise RuntimeError(f"当前状态为 {existing.get('status')}，不可重复处理或正在处理中")

    audit = await get_audit_by_id(audit_id) or {}
    target_type = audit.get("target_type", "")
    target_id = audit.get("target_id", "")
    operator_id = audit.get("operator_id", "") or reviewer_id
    human_decision = dict(decision or {})
    human_decision.setdefault("action", "approve")
    human_decision["reviewer_id"] = reviewer_id

    try:
        payload = dict(audit.get("target_payload") or {})
        if target_type == TARGET_SAFETY_EXAM:
            # 安全月考：人工决定要恢复被 interrupt 的批改图 → 应用考官修改 → 发布结果
            published = await _resume_safety_exam_publish(
                target_id, operator_id, human_decision, reviewer_id
            )
            payload = {**payload, **(published or {})}
            human_decision.setdefault("published_result", published or {})

        summary_output = await _invoke_summary(
            target_type, target_id, operator_id, tenant_id,
            payload, audit.get("critic_output") or {}, human_decision=human_decision,
        )
        audit = await _update_audit_final(
            audit_id, summary_output, human_decision, STATUS_HUMAN_RESOLVED,
            handler_id=reviewer_id, target_payload=payload,
        )
        logger.info("quality_gate.human_resolved", audit_id=audit_id,
                    target_type=target_type, target_id=target_id,
                    action=human_decision.get("action"))
        return audit
    except Exception:
        # 处理失败：回滚为 pending_human，允许人工重试
        async with AsyncSessionLocal() as session:
            await session.execute(
                text("UPDATE quality_audits SET status = :pending, updated_at = NOW() "
                     "WHERE id = :id AND status = :resolving"),
                {"pending": STATUS_PENDING_HUMAN, "id": audit_id,
                 "resolving": STATUS_RESOLVING},
            )
            await session.commit()
        raise


async def _resume_safety_exam_publish(
    submission_id: str, operator_id: str, decision: dict, reviewer_id: str,
) -> dict:
    """恢复安全月考图（从 examiner_review 的 interrupt 继续），应用人工/自动决定并发布。"""
    from langgraph.types import Command
    from backend.agents.safety_exam.graph import get_safety_exam_graph
    from backend.core.memory import build_config

    graph = get_safety_exam_graph()
    config = build_config(operator_id, submission_id)
    resume_decision = {
        "action": decision.get("action", "approve"),
        "modifications": decision.get("modifications", []) or [],
        "examiner_id": reviewer_id or decision.get("examiner_id"),
        "comment": decision.get("note", ""),
    }
    result = await graph.ainvoke(Command(resume=resume_decision), config=config)
    if isinstance(result, dict) and result.get("published") is False:
        raise RuntimeError("安全月考试卷发布未完成")
    structured = (result or {}).get("structured_output") or {}
    return {
        "submission_id": submission_id,
        "final_score": structured.get("final_score", 0),
        "full_score": structured.get("full_score", 0),
        "score_rate": structured.get("score_rate", 0),
        "weak_points": structured.get("weak_points", []),
        "weak_points_summary": structured.get("weak_points_summary", ""),
        "published": True,
    }


async def auto_confirm_safety_exam(submission_id: str, operator_id: str) -> dict:
    """质疑评审通过后自动放行安全月考试卷：恢复图并发布（无需考官点击确认）。"""
    from backend.agents.safety_exam.graph import get_safety_exam_graph
    from backend.core.memory import build_config

    graph = get_safety_exam_graph()
    config = build_config(operator_id, submission_id)
    snap = await graph.aget_state(config)
    if not snap or not snap.values:
        raise RuntimeError("找不到安全月考试卷的批改状态，无法自动放行")

    decision = {"action": "approve", "modifications": [], "examiner_id": None,
                "note": "质疑评审 Agent 评审通过，系统自动放行"}
    from langgraph.types import Command
    result = await graph.ainvoke(Command(resume=decision), config=config)
    if isinstance(result, dict) and result.get("published") is False:
        raise RuntimeError("安全月考试卷自动放行发布失败")
    structured = (result or {}).get("structured_output") or {}
    return {
        "submission_id": submission_id,
        "final_score": structured.get("final_score", 0),
        "full_score": structured.get("full_score", 0),
        "score_rate": structured.get("score_rate", 0),
        "weak_points": structured.get("weak_points", []),
        "weak_points_summary": structured.get("weak_points_summary", ""),
        "published": True,
    }


async def ensure_pending_human(
    target_type: str, target_id: str, operator_id: str, tenant_id: str,
    payload: dict, error_msg: str,
) -> Optional[dict]:
    """质量闸门外层异常兜底：确保该目标一定进入人工待处理队列。"""
    existing = await get_audit_by_target(target_type, target_id)
    if existing:
        await mark_audit_pending_human(existing["id"], error_msg)
        return await get_audit_by_id(existing["id"])
    critic_out = _critic_failure_output(target_type, target_id, error_msg)
    return await _save_audit(
        target_type, target_id, operator_id, tenant_id, payload or {}, critic_out, error_msg
    )


async def mark_audit_pending_human(audit_id: str, error_msg: str) -> None:
    """自动放行后续步骤失败时，把审计记录退回 pending_human，避免"审计通过但未真正发布"。"""
    from backend.dependencies import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        await session.execute(
            text("""
                UPDATE quality_audits
                SET status = :pending, final_result = NULL, error_msg = :err, updated_at = NOW()
                WHERE id = :id AND status IN (:passed, :resolving)
            """),
            {"pending": STATUS_PENDING_HUMAN, "err": error_msg[:1000],
             "id": audit_id, "passed": STATUS_PASSED, "resolving": STATUS_RESOLVING},
        )
        await session.commit()


async def finalize_after_human_confirm(
    target_type: str, target_id: str, operator_id: str, tenant_id: str,
    decision: dict, target_payload: Optional[dict] = None,
) -> Optional[dict]:
    """兼容旧人工入口（如安全月考 /confirm）：人工确认后补跑结果汇总并更新审计记录。"""
    audit = await get_audit_by_target(target_type, target_id)
    if not audit:
        # 没有审计记录（例如旧数据/未走质疑评审）：补建一条人工处理记录
        try:
            audit = await _save_audit(
                target_type, target_id, operator_id, tenant_id, target_payload or {},
                {"critic": "质疑评审 Agent", "verdict": "reject",
                 "reasonableness_score": 0, "confidence": 0.0,
                 "overall_comment": "未经质疑评审自动流程，由人工直接确认。",
                 "findings": [], "item_assessments": [], "strengths": [],
                 "decision_reasons": ["人工直接确认"]},
            )
        except Exception as e:                       # noqa: BLE001
            logger.warning("quality_gate.finalize_audit_create_failed", error=str(e))
            return None

    payload = dict(audit.get("target_payload") or {})
    if target_payload:
        payload = {**payload, **target_payload}
    try:
        summary_output = await _invoke_summary(
            target_type, target_id, operator_id, tenant_id,
            payload, audit.get("critic_output") or {}, human_decision=decision,
        )
        return await _update_audit_final(
            audit["id"], summary_output, decision, STATUS_HUMAN_RESOLVED,
            handler_id=str((decision or {}).get("examiner_id") or ""),
            target_payload=payload,
        )
    except Exception as e:                           # noqa: BLE001
        logger.error("quality_gate.finalize_after_confirm_failed", target_id=target_id,
                     error=str(e), exc_info=True)
        return await _update_audit_final(
            audit["id"], {}, decision, STATUS_HUMAN_RESOLVED,
            handler_id=str((decision or {}).get("examiner_id") or ""),
            target_payload=payload, error_msg=f"结果汇总失败：{type(e).__name__}: {e}"[:1000],
        )