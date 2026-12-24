import os
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import text

from backend.core.logger import get_logger
from backend.core.audit import write_audit
from backend.core.job_queue import register_job_handler
from backend.core import file_store
from backend.dependencies import AsyncSessionLocal, get_current_user

router = APIRouter()
logger = get_logger(__name__)

# ── 后台任务已迁移到持久化 job_queue（见文件末尾 handler）──
RESUME_REVIEW_TIMEOUT_SECONDS = 15 * 60          # 审查超时阈值：15 分钟


async def _mark_review_failed(review_id: str, error_msg: str) -> None:
    """把仍处于 processing 的记录标记为 failed（幂等：仅当当前是 processing 才改）。"""
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("""
                UPDATE opreport_reviews
                SET status = 'failed', error_msg = :error_msg, updated_at = NOW()
                WHERE id = :review_id AND status = 'processing'
            """),
            {"review_id": review_id, "error_msg": error_msg[:1000]},
        )
        await session.commit()


@router.post("/upload", status_code=202)         # 202 Accepted：已接受、正在处理
async def upload_opreport(
    file: UploadFile = File(...),                # 上传的文件
    current_user: dict = Depends(get_current_user),   # 鉴权：拿到当前用户
):
    """上传 PDF 运行报告，触发异步审查，立即返回 review_id。"""
    # 入口治理：用户级限流 + 租户每日 token 预算
    from backend.core.distributed import check_rate_limit
    _allowed, _retry_after = await check_rate_limit(f"upload:{current_user['user_id']}:opreport")
    if not _allowed:
        raise HTTPException(status_code=429, detail=f"操作过于频繁，请 {max(1, int(_retry_after))} 秒后再试")
    from backend.core.cost_guard import get_token_budget
    _budget_ok, _ = get_token_budget().check(current_user["tenant_id"])
    if not _budget_ok:
        raise HTTPException(status_code=503, detail="今日 AI 调用额度已用完，请明日再试或联系管理员")

    if not file.filename.lower().endswith(".pdf"):       # 只收 PDF
        raise HTTPException(status_code=400, detail="仅支持 PDF 格式")

    review_id  = str(uuid.uuid4())
    operator_id = current_user["user_id"]
    tenant_id  = current_user["tenant_id"]

    # 1. 边读边限流：超过 20MB 立刻中断，避免「先读完再判断」被恶意大文件打爆内存
    MAX_PDF_SIZE = 20 * 1024 * 1024              # 20MB 上限
    chunks, total = [], 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_PDF_SIZE:
            raise HTTPException(status_code=413, detail="文件过大，最大支持 20MB")
        chunks.append(chunk)
    file_bytes = b"".join(chunks)
    if not file_bytes:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if not file_bytes.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="文件内容不是有效的 PDF（魔数校验失败）")

    # 落盘到上传目录（共享卷；任务 payload 只存 review_id，worker 按 ID 推导路径）
    saved_path = file_store.save_upload("opreport", review_id, file_bytes, ".pdf")
    logger.info("upload_opreport.file_saved", review_id=review_id, path=saved_path)

    # 2. 写入 opreport_reviews 初始记录（status=processing）
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("""
                INSERT INTO opreport_reviews (id, tenant_id, operator_id, pdf_minio_path, status)
                VALUES (:id, :tenant_id, :operator_id, :pdf_minio_path, 'processing')
            """),
            {"id": review_id, "tenant_id": tenant_id, "operator_id": operator_id,
             "pdf_minio_path": f"opreports/{operator_id}/{review_id}.pdf"},
        )
        await session.commit()

    await write_audit("opreport.upload", user_id=operator_id, tenant_id=tenant_id,
                      resource=review_id, detail={"size_bytes": total})

    # 3. 提交持久化后台任务（重启可恢复 / 失败重试 / 带租户上下文）
    from backend.core.job_queue import dispatch_job
    payload = {
        "review_id": review_id,
        "operator_id": operator_id,
        "tenant_id": tenant_id,
    }
    dispatch_mode = await dispatch_job(
        "opreport.review", payload, tenant_id=tenant_id, operator_id=operator_id
    )
    logger.info("upload_opreport.task_started", review_id=review_id, dispatch_mode=dispatch_mode)

    return {                                          # 立即返回（不等审查完成）
        "review_id": review_id, "status": "processing",
        "message": "运行报告已上传，正在审查中，预计 30-60 秒完成。",
    }


@router.get("/reviews/{review_id}")
async def get_review(review_id: str, current_user: dict = Depends(get_current_user)):
    """查询审查状态/结果。processing / done / failed / 404。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT id, status, scores, issues, summary, error_msg, created_at, updated_at
                FROM opreport_reviews
                WHERE id = :review_id AND operator_id = :operator_id AND tenant_id = :tenant_id
            """),
            {"review_id": review_id, "operator_id": current_user["user_id"],
             "tenant_id": current_user["tenant_id"]},
        )
        row = result.mappings().fetchone()

    if not row:                                       # 不存在或不属于自己
        raise HTTPException(status_code=404, detail="审查记录不存在")

    if row["status"] == "processing":
        # 超时兜底：防止后台任务中断后长期卡 processing
        last_ts = row["updated_at"] or row["created_at"]
        if isinstance(last_ts, datetime):
            elapsed = (datetime.now(timezone.utc) - last_ts).total_seconds()
            if elapsed >= RESUME_REVIEW_TIMEOUT_SECONDS:
                timeout_msg = "审查任务超时或被中断，请重新上传后重试。"
                await _mark_review_failed(review_id, timeout_msg)
                return {"review_id": review_id, "status": "failed", "error_msg": timeout_msg}
        return {"review_id": review_id, "status": "processing"}

    if row["status"] == "failed":
        return {"review_id": review_id, "status": "failed",
                "error_msg": row.get("error_msg") or "审查任务失败，请重新上传。"}

    # status == done：JSONB 列已被 asyncpg 自动反序列化为 dict/list，无需 json.loads
    def _to_dict(v):
        if v is None:
            return {}
        if isinstance(v, (dict, list)):
            return v
        import json as _json
        return _json.loads(v)

    scores_data = _to_dict(row["scores"])

    # 附带质疑评审 / 人在环 / 结果汇总状态（未执行质量闸门的旧记录返回 None）
    quality_audit = None
    try:
        from backend.core.quality_gate import get_audit_by_target, TARGET_OPREPORT
        audit = await get_audit_by_target(TARGET_OPREPORT, review_id)
        if audit:
            quality_audit = {
                "audit_id": audit["id"],
                "status": audit["status"],
                "verdict": audit["verdict"],
                "reasonableness_score": audit["reasonableness_score"],
                "confidence": audit["confidence"],
                "critic_output": audit.get("critic_output"),
                "human_decision": audit.get("human_decision"),
                "final_result": audit.get("final_result"),
                "error_msg": audit.get("error_msg"),
            }
    except Exception as qe:                          # noqa: BLE001
        logger.warning("opreport.audit_read_failed", review_id=review_id, error=str(qe))

    return {
        "review_id": review_id, "status": "done",
        "weighted_score": scores_data.get("weighted_score", 0),
        "dimension_scores": scores_data.get("dimension_scores", []),
        "issues": _to_dict(row["issues"]) if not isinstance(row["issues"], list) else row["issues"],
        "summary": _to_dict(row["summary"]),
        "quality_audit": quality_audit,
    }


@router.delete("/reviews/{review_id}", status_code=204)
async def delete_review(review_id: str, current_user: dict = Depends(get_current_user)):
    """删除审查记录（WHERE 带 operator_id，只能删自己的）。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                DELETE FROM opreport_reviews
                WHERE id = :review_id AND operator_id = :operator_id AND tenant_id = :tenant_id
                  AND status <> 'processing'
            """),
            {"review_id": review_id, "operator_id": current_user["user_id"],
             "tenant_id": current_user["tenant_id"]},
        )
        await session.commit()
        if result.rowcount == 0:
            # 区分「不存在/无权限」和「仍在处理中」：审查任务运行期间禁止删除
            row = (await session.execute(
                text("SELECT status FROM opreport_reviews "
                     "WHERE id = :review_id AND operator_id = :operator_id AND tenant_id = :tenant_id"),
                {"review_id": review_id, "operator_id": current_user["user_id"],
                 "tenant_id": current_user["tenant_id"]},
            )).fetchone()
            if row and row[0] == "processing":
                raise HTTPException(status_code=409, detail="审查任务进行中，暂不可删除，请稍后再试")
            raise HTTPException(status_code=404, detail="记录不存在")
    await write_audit("opreport.delete", user_id=current_user["user_id"],
                      tenant_id=current_user["tenant_id"], resource=review_id)


@router.get("/reviews")
async def list_reviews(current_user: dict = Depends(get_current_user)):
    """列出本人历史审查记录（摘要，按时间倒序）。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT id, status, created_at,
                       (scores::jsonb ->> 'weighted_score')::float AS weighted_score
                FROM opreport_reviews
                WHERE operator_id = :operator_id AND tenant_id = :tenant_id
                ORDER BY created_at DESC
                LIMIT 50
            """),
            {"operator_id": current_user["user_id"], "tenant_id": current_user["tenant_id"]},
        )
        rows = result.mappings().all()

    items = [
        {"review_id": row["id"], "status": row["status"],
         "created_at": row["created_at"].isoformat() if row["created_at"] else None,
         "weighted_score": row["weighted_score"]}
        for row in rows
    ]
    return {"items": items, "total": len(items)}

# ──────────────────────────────────────────────────────────────
# 持久化后台任务处理器：opreport.review
# ──────────────────────────────────────────────────────────────

async def _run_opreport_job(payload: dict, meta: dict) -> None:
    review_id   = payload["review_id"]
    operator_id = payload["operator_id"]
    tenant_id   = payload.get("tenant_id") or "tenant_default"
    # 按业务 ID 从共享上传目录推导文件路径（多实例/重启后仍可找到）
    pdf_path    = file_store.path_for("opreport", review_id, ".pdf")
    attempts     = int(meta.get("attempts", 1))
    max_attempts = int(meta.get("max_attempts", 1))
    is_final     = attempts >= max_attempts

    initial_state = {
        "messages": [], "operator_id": operator_id, "tenant_id": tenant_id,
        "review_id": review_id, "pdf_minio_path": "", "pdf_local_path": pdf_path,
        "raw_text": "", "page_count": 0, "structured": None,
        "dimension_scores": [], "weighted_score": 0.0, "issues": [],
        "summary": None, "fallback_used": False, "structured_output": None,
    }
    try:
        # 统一治理执行：预算预扣 / 并发闸门 / 熔断重试 / trace / 指标
        from backend.core.orchestrator import AgentType, get_orchestrator
        result_state = await get_orchestrator().run_job(
            agent_type=AgentType.OPREPORT,
            operator_id=operator_id,
            tenant_id=tenant_id,
            session_id=review_id,
            initial_state=initial_state,
        )
    except Exception as e:
        logger.error("opreport.review_job_failed", review_id=review_id,
                     attempt=attempts, max_attempts=max_attempts, error=str(e), exc_info=True)
        if is_final:
            await _mark_review_failed(review_id, f"审查任务执行失败：{e}")
            file_store.delete_upload("opreport", review_id, ".pdf")
        raise
    else:
        file_store.delete_upload("opreport", review_id, ".pdf")

        # ── 质量闸门：质疑评审 Agent → 合理放行 / 不合理转人工 → 结果汇总 Agent ──
        structured = (result_state or {}).get("structured_output") or {}
        if structured:
            try:
                from backend.core import quality_gate
                source_text = str((result_state or {}).get("raw_text") or "")
                await quality_gate.run_quality_gate(
                    target_type=quality_gate.TARGET_OPREPORT,
                    target_id=review_id,
                    operator_id=operator_id,
                    tenant_id=tenant_id,
                    payload=structured,
                    source_text=source_text,
                )
            except Exception as qg_err:              # noqa: BLE001
                # 质量闸门异常不能把已完成的审查判失败：记录日志并保守转人工
                logger.error("opreport.quality_gate_failed", review_id=review_id,
                             error=str(qg_err), exc_info=True)
                try:
                    from backend.core import quality_gate
                    await quality_gate.ensure_pending_human(
                        quality_gate.TARGET_OPREPORT, review_id, operator_id, tenant_id,
                        structured, f"质量闸门异常：{type(qg_err).__name__}: {qg_err}",
                    )
                except Exception:                    # noqa: BLE001
                    logger.error("opreport.ensure_pending_human_failed", review_id=review_id,
                                 exc_info=True)


register_job_handler("opreport.review", _run_opreport_job)
