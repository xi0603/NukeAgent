# backend/api/v1/quality_audit.py
# 质疑评审 / 人在环人工复核 API。
# 评审合理 → 自动放行（status=passed，final_result 已生成）；
# 评审不合理 → status=pending_human，由考官/管理员在此人工处理（approve / modify），
# 处理后自动触发结果汇总 Agent 产出 final_result（status=human_resolved）。

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.dependencies import (
    get_current_user,
    require_examiner_or_admin,
    AsyncSessionLocal,
)
from backend.core import quality_gate
from backend.core.audit import write_audit
from backend.core.logger import get_logger

router = APIRouter()
logger = get_logger(__name__)


class HumanDecisionRequest(BaseModel):
    """人工处理请求：放行原结果，或修改后放行。"""
    action: str = Field("approve", description="approve（认可 AI 结果并放行）| modify（人工修改后放行）")
    note: str = Field("", max_length=2000, description="人工处理说明 / 修改理由")
    modifications: list[dict[str, Any]] = Field(default_factory=list, max_length=200,
                                                description="修改明细；安全月考为改分项，运行报告可为修正说明项")
    final_score: Optional[float] = Field(None, ge=0, le=1000, description="可选：人工修正后的最终得分")
    override_comment: Optional[str] = Field(None, max_length=2000, description="可选：人工补充结论")


def _to_public(audit: dict) -> dict:
    """统一返回结构（不暴露内部 error 堆栈细节）。"""
    return {
        "audit_id": audit.get("id"),
        "target_type": audit.get("target_type"),
        "target_id": audit.get("target_id"),
        "status": audit.get("status"),
        "verdict": audit.get("verdict"),
        "reasonableness_score": audit.get("reasonableness_score"),
        "confidence": audit.get("confidence"),
        "critic_output": audit.get("critic_output"),
        "human_decision": audit.get("human_decision"),
        "human_handler_id": audit.get("human_handler_id"),
        "human_handled_at": audit.get("human_handled_at").isoformat() if audit.get("human_handled_at") else None,
        "final_result": audit.get("final_result"),
        "error_msg": audit.get("error_msg"),
        "created_at": audit.get("created_at").isoformat() if audit.get("created_at") else None,
        "updated_at": audit.get("updated_at").isoformat() if audit.get("updated_at") else None,
    }


@router.get("/pending")
async def list_pending(
    limit: int = Query(100, ge=1, le=300),
    current_user: dict = Depends(require_examiner_or_admin),
):
    """待人工处理列表（质疑评审判不合理 / 评审或汇总异常的任务）。"""
    audits = await quality_gate.list_pending_audits(current_user["tenant_id"], limit=limit)
    return {"items": [_to_public(a) for a in audits], "total": len(audits)}


@router.get("/{audit_id}")
async def get_audit(audit_id: str, current_user: dict = Depends(get_current_user)):
    """查看单条质量审计详情：考官/管理员可看全部，普通运行人员只能看自己的。"""
    audit = await quality_gate.get_audit_by_id(audit_id)
    if not audit or audit.get("tenant_id") != current_user["tenant_id"]:
        raise HTTPException(status_code=404, detail="质量审计记录不存在")
    is_privileged = current_user.get("role") in ("examiner", "admin")
    if not is_privileged and str(audit.get("operator_id")) != str(current_user["user_id"]):
        raise HTTPException(status_code=404, detail="质量审计记录不存在")
    return _to_public(audit)


@router.post("/{audit_id}/resolve")
async def resolve_audit(
    audit_id: str,
    req: HumanDecisionRequest,
    current_user: dict = Depends(require_examiner_or_admin),
):
    """人工处理被质疑的产出：处理后由结果汇总 Agent 生成最终结果。"""
    if req.action not in ("approve", "modify"):
        raise HTTPException(status_code=400, detail="action 只能为 approve 或 modify")

    existing = await quality_gate.get_audit_by_id(audit_id)
    if not existing or existing.get("tenant_id") != current_user["tenant_id"]:
        raise HTTPException(status_code=404, detail="质量审计记录不存在")

    decision = {
        "action": req.action,
        "note": req.note,
        "modifications": req.modifications,
        "final_score": req.final_score,
        "override_comment": req.override_comment,
    }
    try:
        audit = await quality_gate.resolve_human_audit(
            audit_id=audit_id,
            tenant_id=current_user["tenant_id"],
            reviewer_id=current_user["user_id"],
            decision=decision,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:                           # noqa: BLE001
        logger.error("quality_audit.resolve_failed", audit_id=audit_id, error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"人工处理失败：{e}")

    await write_audit(
        "quality_audit.resolve",
        user_id=current_user["user_id"],
        tenant_id=current_user["tenant_id"],
        resource=audit_id,
        detail={
            "target_type": audit.get("target_type"),
            "target_id": audit.get("target_id"),
            "action": req.action,
            "final_score": (audit.get("final_result") or {}).get("final_score"),
        },
    )
    return _to_public(audit)