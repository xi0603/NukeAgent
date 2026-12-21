# backend/api/v1/observability.py
# Agent 可观测性查询接口（需要登录）
#   GET /api/v1/observability/traces              最近 N 条 trace 摘要
#   GET /api/v1/observability/traces/{trace_id}   某条 trace 的完整 span 树
#   GET /api/v1/observability/overview            并发闸门 / 限流器 / trace 总量快照

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text

from backend.core.concurrency import concurrency_snapshot, get_rate_limiter
from backend.core.observability import get_tracer
from backend.core.circuit_breaker import circuit_breakers_snapshot
from backend.core.cost_guard import get_token_budget
from backend.dependencies import AsyncSessionLocal, require_admin   # RBAC：可观测性接口仅管理员可看

router = APIRouter()


@router.get("/traces")
async def list_traces(
    limit: int = Query(20, ge=1, le=200),
    current_user: dict = Depends(require_admin),
):
    """最近 N 条 trace 摘要（按当前管理员所属租户过滤，防止跨租户查看）。"""
    return {"traces": get_tracer().list_traces(limit=limit, tenant_id=current_user["tenant_id"])}


@router.get("/traces/{trace_id}")
async def get_trace(
    trace_id: str,
    current_user: dict = Depends(require_admin),
):
    """某条 trace 的完整调用链（仅限当前管理员所属租户）。"""
    data = get_tracer().get_trace(trace_id, tenant_id=current_user["tenant_id"])
    if data is None:
        raise HTTPException(status_code=404, detail="trace not found")
    return data


@router.get("/overview")
async def overview(current_user: dict = Depends(require_admin)):
    """运维总览：并发闸门占用 / 限流器状态 / trace 条数（预算按当前租户过滤）。"""
    from backend.core.prompt_registry import snapshot as prompt_snapshot

    guard_snapshot = concurrency_snapshot()
    tenant_id = current_user["tenant_id"]
    return {
        "concurrency": guard_snapshot,
        "rate_limiter": get_rate_limiter().snapshot(),
        "trace_count": len(get_tracer().list_traces(limit=200, tenant_id=tenant_id)),
        "circuit_breakers": circuit_breakers_snapshot(),
        "token_budget": get_token_budget().snapshot(tenant_id=tenant_id),
        # 当前生效的 prompt 版本 + 内容指纹（改 prompt 后可对照评测回归）
        "prompts": prompt_snapshot(),
    }


@router.get("/audit")
async def list_audit_logs(
    limit: int = Query(50, ge=1, le=500),
    event: str = Query("", max_length=64),
    current_user: dict = Depends(require_admin),
):
    """最近审计日志（仅管理员；按当前租户过滤）。"""
    sql_base = (
        "SELECT id, user_id, event, resource, detail, created_at "
        "FROM audit_logs WHERE tenant_id = :tid"
    )
    params: dict = {"tid": current_user["tenant_id"], "limit": limit}
    if event:
        sql_base += " AND event = :event"
        params["event"] = event
    sql_base += " ORDER BY created_at DESC LIMIT :limit"

    async with AsyncSessionLocal() as session:
        result = await session.execute(text(sql_base), params)
        rows = result.mappings().all()

    items = []
    for r in rows:
        detail = r["detail"]
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except Exception:
                detail = {}
        items.append({
            "id": str(r["id"]),
            "user_id": r["user_id"],
            "event": r["event"],
            "resource": r["resource"],
            "detail": detail or {},
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        })
    return {"items": items, "total": len(items)}


@router.get("/audit/verify")
async def verify_audit(current_user: dict = Depends(require_admin)):
    """校验审计日志哈希链完整性（检测删改/插队）；返回断点位置。"""
    from backend.core.audit import verify_audit_chain

    return await verify_audit_chain()
