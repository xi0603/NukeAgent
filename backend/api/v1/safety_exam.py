# backend/api/v1/safety_exam.py

import io
import os
import uuid
import zipfile

from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException, status
from pydantic import BaseModel, Field, StrictInt
from langgraph.types import Command
from sqlalchemy import text

from backend.agents.safety_exam.graph import get_safety_exam_graph
from backend.dependencies import get_current_user, AsyncSessionLocal, require_examiner_or_admin
from backend.core.memory import build_config
from backend.core.logger import get_logger
from backend.core.audit import write_audit        # 审计：谁看了预批改、谁确认了结果
from backend.core.job_queue import register_job_handler   # 持久化后台任务注册
from backend.core import file_store               # 上传文件落盘（任务 payload 只存业务 ID）

router = APIRouter()
logger = get_logger(__name__)

# 模块级编译图（进程内复用；与质量闸门共用同一实例，确保命中同一份 Checkpointer 状态）
_graph = None  # 懒加载：等 lifespan 初始化完 checkpointer 后再编译（首次请求时）

def _get_graph():
    global _graph
    if _graph is None:
        _graph = get_safety_exam_graph()
    return _graph


@router.post("/submit", status_code=202)
async def submit_exam(
    safety_exam_id: str      = Form(...),
    file:    UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """
    运行人员提交作答 Word 考核卷，触发 AI 三轨批改（异步后台）。
    立即返回 202 和 submission_id，批改在后台异步完成。
    """
    if not (file.filename or "").endswith(".docx"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅支持 .docx 格式",
        )

    # 入口治理：用户级限流 + 租户每日 token 预算
    from backend.core.distributed import check_rate_limit
    _allowed, _retry_after = await check_rate_limit(f"upload:{current_user['user_id']}:safety_exam")
    if not _allowed:
        raise HTTPException(status_code=429, detail=f"操作过于频繁，请 {max(1, int(_retry_after))} 秒后再试")
    from backend.core.cost_guard import get_token_budget
    _budget_ok, _ = get_token_budget().check(current_user["tenant_id"])
    if not _budget_ok:
        raise HTTPException(status_code=503, detail="今日 AI 调用额度已用完，请明日再试或联系管理员")

    submission_id = str(uuid.uuid4())
    operator_id    = current_user["user_id"]
    saved_path: str | None = None

    # 把上传文件保存到上传目录（边读边限制 10MB；校验 docx=zip 魔数 + 防 zip 炸弹）
    MAX_DOCX_SIZE = 10 * 1024 * 1024
    MAX_DOCX_UNCOMPRESSED = 100 * 1024 * 1024      # 解压后最大 100MB
    MAX_DOCX_RATIO = 100                            # 解压/压缩 比例上限
    chunks, total = [], 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_DOCX_SIZE:
            raise HTTPException(status_code=413, detail="文件过大，最大支持 10MB")
        chunks.append(chunk)
    content = b"".join(chunks)
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if not content.startswith(b"PK\x03\x04"):
        raise HTTPException(status_code=400, detail="文件内容不是有效的 .docx（魔数校验失败）")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            uncompressed = sum(info.file_size for info in zf.infolist())
        if uncompressed > MAX_DOCX_UNCOMPRESSED or (
            len(content) > 0 and uncompressed / len(content) > MAX_DOCX_RATIO
        ):
            raise HTTPException(status_code=400, detail="docx 文件解压比异常（疑似 zip 炸弹）")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="文件内容不是有效的 .docx（zip 结构损坏）")

    saved_path = file_store.save_upload("safety_exam", submission_id, content, ".docx")

    # ── 验证考核卷 ID 是否存在 ─────────────────────────────────────
    async with AsyncSessionLocal() as session:
        exam_row = (await session.execute(
            text("SELECT id FROM safety_exams WHERE id = :safety_exam_id AND tenant_id = :tenant_id"),
            {"safety_exam_id": safety_exam_id, "tenant_id": current_user["tenant_id"]},
        )).fetchone()

    if not exam_row:
        file_store.delete_upload("safety_exam", submission_id, ".docx")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"考核卷 ID 不存在（{safety_exam_id}）。"
                "本地开发环境请先运行 python scripts/seed_safety_exam.py。"
            ),
        )

    # ── 检查是否已有提交记录（同一运行人员同一考核卷只能有一份）────────
    existing_id: str | None = None
    async with AsyncSessionLocal() as session:
        row = (await session.execute(
            text("""
                SELECT id, status FROM safety_exam_submissions
                WHERE safety_exam_id = :safety_exam_id AND operator_id = :operator_id
            """),
            {"safety_exam_id": safety_exam_id, "operator_id": operator_id},
        )).fetchone()

    if row:
        _existing_id, _existing_status = str(row[0]), row[1]
        if _existing_status in ("pending_review", "reviewed", "published"):
            # 已有待确认或已发布的结果，拒绝重新提交
            file_store.delete_upload("safety_exam", submission_id, ".docx")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="该考核卷已有待确认或已发布的批改结果，无法重新提交。",
            )
        # ai_processing 或 submitted 状态：允许重提（删旧记录）
        existing_id = _existing_id

    # ── 写入提交记录 ─────────────────────────────────────────────
    async with AsyncSessionLocal() as session:
        async with session.begin():
            if existing_id:
                await session.execute(
                    text("DELETE FROM safety_exam_submissions WHERE id = :id"),
                    {"id": existing_id},
                )
            await session.execute(
                text("""
                    INSERT INTO safety_exam_submissions
                        (id, tenant_id, safety_exam_id, operator_id, status, submitted_at)
                    VALUES
                        (:id, :tenant_id, :safety_exam_id, :operator_id, 'ai_processing', NOW())
                """),
                {
                    "id":         submission_id,
                    "tenant_id":  current_user["tenant_id"],
                    "safety_exam_id":    safety_exam_id,
                    "operator_id": operator_id,
                },
            )

    # ── 提交持久化后台任务（替代裸 create_task：重启可恢复、失败重试、带租户上下文）──
    from backend.core.job_queue import dispatch_job
    payload = {
        "submission_id": submission_id,
        "safety_exam_id": safety_exam_id,
        "operator_id": current_user["user_id"],
        "tenant_id": current_user["tenant_id"],
    }
    dispatch_mode = await dispatch_job(
        "safety_exam.grade", payload,
        tenant_id=current_user["tenant_id"], operator_id=current_user["user_id"],
    )

    logger.info(
        "safety_exam.submitted",
        submission_id=submission_id,
        operator_id=current_user["user_id"],
        safety_exam_id=safety_exam_id,
        dispatch_mode=dispatch_mode,
    )

    return {
        "submission_id": submission_id,
        "status":        "ai_processing",
        "message":       "考核卷已提交，AI 正在批改中，完成后等待考官确认。",
    }


@router.get("/my-submissions")
async def list_my_submissions(
    current_user: dict = Depends(get_current_user),
):
    """运行人员查询自己所有的考核卷提交记录"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT es.id AS submission_id, e.title AS exam_title,
                       es.safety_exam_id, es.status, es.submitted_at
                FROM safety_exam_submissions es
                LEFT JOIN safety_exams e ON e.id = es.safety_exam_id
                WHERE es.operator_id = :operator_id AND es.tenant_id = :tenant_id
                ORDER BY es.submitted_at DESC
                LIMIT 20
            """),
            {"operator_id": current_user["user_id"], "tenant_id": current_user["tenant_id"]},
        )
        rows = result.mappings().all()

    return {
        "items": [
            {
                "submission_id": str(r["submission_id"]),
                "safety_exam_id":       str(r["safety_exam_id"]),
                "exam_title":    r["exam_title"] or "",
                "status":        r["status"],
                "submitted_at":  r["submitted_at"].isoformat() if r["submitted_at"] else None,
            }
            for r in rows
        ]
    }


@router.get("/my-submissions/{submission_id}")
async def get_my_submission(
    submission_id: str,
    current_user:  dict = Depends(get_current_user),
):
    """
    运行人员查询批改状态与结果。
    - 未发布（ai_processing / pending_review）：只返回状态，等待
    - 已发布（published）：返回完整批改结果（逐题 + 薄弱点）
    """
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT id, status, weak_points, weak_points_summary
                FROM safety_exam_submissions
                WHERE id = :sid AND operator_id = :operator_id AND tenant_id = :tenant_id
            """),
            {"sid": submission_id, "operator_id": current_user["user_id"],
             "tenant_id": current_user["tenant_id"]},
        )
        row = result.mappings().fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="提交记录不存在")

    # 未发布：只返回状态，让运行人员继续轮询
    if row["status"] != "published":
        return {"submission_id": submission_id, "status": row["status"]}

    # 已发布：从 safety_exam_reviews 读取完整结果
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT er.question_id, er.question_type, er.knowledge_tag,
                       er.operator_answer, er.ai_score, er.ai_feedback,
                       er.examiner_score, er.examiner_comment, er.final_score,
                       er.needs_review, er.ai_raw_result,
                       q.question_no, q.content, q.correct_answer, q.score AS full_score
                FROM safety_exam_reviews er
                JOIN questions q ON q.id = er.question_id
                WHERE er.submission_id = :sid
                ORDER BY q.question_no
            """),
            {"sid": submission_id},
        )
        reviews = result.mappings().all()

    by_question      = []
    total_score      = 0
    full_score_total = 0

    for r in reviews:
        import json as _json
        raw = r["ai_raw_result"] or {}
        if isinstance(raw, str):
            try:
                raw = _json.loads(raw)
            except Exception:
                raw = {}
        final = r["final_score"] if r["final_score"] is not None else r["ai_score"]
        by_question.append({
            "question_id":       str(r["question_id"]),
            "question_no":       r["question_no"],
            "question_type":     r["question_type"],
            "full_score":        r["full_score"],
            "score":             r["ai_score"],
            "final_score":       final,
            "operator_answer":    r["operator_answer"] or "",
            "correct_answer":    r["correct_answer"] or "",
            "ai_feedback":       r["ai_feedback"] or "",
            "examiner_comment":   r["examiner_comment"] or "",
            "needs_review":      r["needs_review"],
            "point_results":     raw.get("point_results", []),
            "quality_feedback":  raw.get("quality_feedback", []),
        })
        total_score      += final or 0
        full_score_total += r["full_score"] or 0

    # weak_points 是 JSONB 数组；兼容驱动返回字符串或历史双重编码的数据
    _wp = row["weak_points"]
    if isinstance(_wp, str):
        import json as _json
        try:
            _wp = _json.loads(_wp)
            if isinstance(_wp, str):
                _wp = _json.loads(_wp)
        except Exception:
            _wp = []
    weak_points         = _wp if isinstance(_wp, list) else []
    weak_points_summary = row["weak_points_summary"] or ""

    final_result = None
    try:
        from backend.core.quality_gate import get_audit_by_target, TARGET_SAFETY_EXAM
        audit = await get_audit_by_target(TARGET_SAFETY_EXAM, submission_id)
        if audit:
            final_result = audit.get("final_result")
    except Exception:                                # noqa: BLE001
        pass

    return {
        "submission_id": submission_id,
        "status":        "published",
        "pre_review_summary": {
            "total_score": total_score,
            "full_score":  full_score_total,
            "score_rate":  round(total_score / full_score_total, 4) if full_score_total else 0,
            "by_question": by_question,
        },
        "weak_points":         weak_points,
        "weak_points_summary": weak_points_summary,
        "final_result":        final_result,
    }



@router.get("/submissions/{submission_id}/review")
async def get_submission_review(
    submission_id: str,
    current_user:  dict = Depends(require_examiner_or_admin),
):
    """考官获取 AI 预批改详情（从 MemorySaver 读取图暂停时的 State）"""
    # 先校验归属：提交记录必须属于当前租户（防跨租户越权读取）
    async with AsyncSessionLocal() as session:
        _row = (await session.execute(
            text("SELECT operator_id FROM safety_exam_submissions WHERE id = :sid AND tenant_id = :tid"),
            {"sid": submission_id, "tid": current_user["tenant_id"]},
        )).fetchone()
    if not _row:
        raise HTTPException(status_code=404, detail="提交记录不存在")

    config = {"configurable": {"thread_id": await _get_thread_id(submission_id)}}

    try:
        state_snapshot = await _get_graph().aget_state(config)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"找不到该提交记录的批改状态：{e}")

    if not state_snapshot or not state_snapshot.values:
        raise HTTPException(status_code=404, detail="批改尚未完成或记录不存在")

    sv = state_snapshot.values

    # 审计：查看预批改详情（含 correct_answer 标准答案）——必须留痕
    await write_audit(
        "safety_exam.view_review",
        user_id=current_user["user_id"],
        tenant_id=current_user["tenant_id"],
        resource=submission_id,
        detail={"operator_id": sv.get("operator_id", "")},
    )

    quality_audit = None
    try:
        from backend.core.quality_gate import get_audit_by_target, TARGET_SAFETY_EXAM
        audit = await get_audit_by_target(TARGET_SAFETY_EXAM, submission_id)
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
        logger.warning("safety_exam.audit_read_failed", submission_id=submission_id, error=str(qe))

    return {
        "submission_id":       submission_id,
        "operator_id":          sv.get("operator_id", ""),
        "pre_review_summary":  sv.get("pre_review_summary", {}),
        "weak_points":         sv.get("weak_points", []),
        "weak_points_summary": sv.get("weak_points_summary", ""),
        "quality_audit":       quality_audit,
    }

# ── 辅助函数：从 DB 获取 thread_id ───────────────────────────

async def _get_thread_id(submission_id: str) -> str:
    """从 safety_exam_submissions 读 operator_id，拼出 MemorySaver 的 thread_id"""
    from backend.core.memory import build_thread_id
    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                text("SELECT operator_id FROM safety_exam_submissions WHERE id = :sid"),
                {"sid": submission_id},
            )
            row = result.fetchone()
            if row:
                return build_thread_id(str(row[0]), submission_id)
    except Exception as e:
        logger.warning("safety_exam.get_thread_id_failed", submission_id=submission_id, error=str(e))
    return f"operator_unknown_session_{submission_id}"


@router.get("/pending-reviews")
async def get_pending_reviews(
    current_user: dict = Depends(require_examiner_or_admin),
):
    """考官获取所有待确认的提交（status=pending_review）"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT
                    es.id           AS submission_id,
                    es.operator_id,
                    u.username      AS operator_name,
                    e.title         AS exam_title,
                    es.submitted_at
                FROM safety_exam_submissions es
                JOIN users u ON u.id = es.operator_id
                JOIN safety_exams e ON e.id = es.safety_exam_id
                WHERE es.tenant_id = :tenant_id
                  AND es.status    = 'pending_review'
                ORDER BY es.submitted_at DESC
            """),
            {"tenant_id": current_user["tenant_id"]},
        )
        rows = result.mappings().all()

    items = []
    for row in rows:
        submission_id = str(row["submission_id"])
        pre_review    = {"total_score": 0, "full_score": 0, "needs_review_count": 0}
        weak_points   = []

        # 从 MemorySaver 读取 AI 预批改结果（图暂停时保存的 State）
        try:
            thread_id = await _get_thread_id(submission_id)
            config    = {"configurable": {"thread_id": thread_id}}
            snapshot  = await _get_graph().aget_state(config)
            if snapshot and snapshot.values:
                sv         = snapshot.values
                summary    = sv.get("pre_review_summary", {})
                pre_review = {
                    "total_score":        summary.get("total_score", 0),
                    "full_score":         summary.get("full_score", 0),
                    "needs_review_count": summary.get("needs_review_count", 0),
                }
                weak_points = sv.get("weak_points", [])
        except Exception as _e:
            logger.warning("safety_exam.pending_review_state_read_failed",
                           submission_id=submission_id, error=str(_e))

        items.append({
            "submission_id": submission_id,
            "operator_name":  row["operator_name"],
            "exam_title":    row["exam_title"],
            "submitted_at":  row["submitted_at"].isoformat() if row["submitted_at"] else None,
            "pre_review":    pre_review,
            "weak_points":   weak_points[:3],  # 列表只显示前3条
            "quality_audit": await _audit_brief("safety_exam", submission_id),
        })

    return {"items": items, "total": len(items)}


async def _audit_brief(target_type: str, target_id: str):
    """列表用质量审计摘要（评审状态/得分/主要质疑条数）。"""
    try:
        from backend.core.quality_gate import get_audit_by_target
        audit = await get_audit_by_target(target_type, target_id)
        if not audit:
            return None
        critic = audit.get("critic_output") or {}
        return {
            "audit_id": audit["id"],
            "status": audit["status"],
            "verdict": audit["verdict"],
            "reasonableness_score": audit["reasonableness_score"],
            "confidence": audit["confidence"],
            "findings_count": len(critic.get("findings") or []),
            "high_findings_count": sum(
                1 for f in (critic.get("findings") or [])
                if str((f or {}).get("severity", "")).lower() == "high"
            ),
        }
    except Exception:                                # noqa: BLE001
        return None


class ModificationItem(BaseModel):
    """考官改分项：只允许合法字段名与类型（new_score 必须是 0~1000 的整数，拒绝字符串/负数）。"""
    question_id: str = Field(..., min_length=1, max_length=64)
    new_score:   StrictInt | None = Field(None, ge=0, le=1000)
    comment:     str | None = Field(None, max_length=2000)


class ConfirmRequest(BaseModel):
    action:        str
    modifications: list[ModificationItem] = Field(default_factory=list, max_length=200)


async def _revert_confirm_status(submission_id: str) -> None:
    """确认失败时把状态从 reviewed（确认中占位）回滚为 pending_review。"""
    try:
        async with AsyncSessionLocal() as sess:
            await sess.execute(
                text("UPDATE safety_exam_submissions SET status='pending_review', updated_at=NOW() "
                     "WHERE id=:sid AND status='reviewed'"),
                {"sid": submission_id},
            )
            await sess.commit()
    except Exception as e:
        logger.error("safety_exam.confirm_revert_failed", submission_id=submission_id, error=str(e))


@router.post("/submissions/{submission_id}/confirm")
async def confirm_review(
    submission_id: str,
    req:           ConfirmRequest,
    current_user:  dict = Depends(require_examiner_or_admin),
):
    """
    考官确认批改结果，恢复 interrupt，触发 apply_examiner_decision → publish_results。

    并发安全：用原子状态迁移 pending_review → reviewed 占位（CAS），替代会话级 advisory lock
    （advisory lock 绑在连接上，请求取消时可能随连接回池泄漏）。失败时回滚 pending_review。
    """
    if req.action not in ("approve", "modify"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="action 只能为 approve 或 modify",
        )

    # 1) 原子占位：只有 pending_review 才能迁移到 reviewed（同一时刻只放行一个确认请求）
    async with AsyncSessionLocal() as claim_sess:
        async with claim_sess.begin():
            claimed = (await claim_sess.execute(
                text("UPDATE safety_exam_submissions SET status='reviewed', updated_at=NOW() "
                     "WHERE id=:sid AND tenant_id=:tid AND status='pending_review' RETURNING id"),
                {"sid": submission_id, "tid": current_user["tenant_id"]},
            )).fetchone()
    if not claimed:
        async with AsyncSessionLocal() as check_sess:
            st = (await check_sess.execute(
                text("SELECT status FROM safety_exam_submissions WHERE id=:sid AND tenant_id=:tid"),
                {"sid": submission_id, "tid": current_user["tenant_id"]},
            )).fetchone()
        if not st:
            raise HTTPException(status_code=404, detail="提交记录不存在")
        raise HTTPException(status_code=409, detail=f"当前状态为 {st[0]}，不可重复确认或正在确认中")

    thread_id = await _get_thread_id(submission_id)
    config    = {"configurable": {"thread_id": thread_id}}
    mods      = [m.model_dump(exclude_none=True) for m in req.modifications]
    decision  = {
        "action":        req.action,
        "modifications": mods,
        "examiner_id":   current_user["user_id"],
    }

    try:
        # Command(resume=decision) 让图从 examiner_review_node 的 interrupt() 处继续
        result = await _get_graph().ainvoke(Command(resume=decision), config=config)
        if isinstance(result, dict) and result.get("published") is False:
            raise RuntimeError("发布未完成")
    except Exception as e:
        logger.error("safety_exam.confirm_failed", submission_id=submission_id, error=str(e))
        await _revert_confirm_status(submission_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"发布失败：{e}",
        )

    structured = result.get("structured_output", {}) or {}

    # ── 人在环处理完成：结果汇总 Agent 产出最终结果并更新质量审计记录 ──
    final_result = None
    try:
        from backend.core import quality_gate
        audit = await quality_gate.finalize_after_human_confirm(
            target_type=quality_gate.TARGET_SAFETY_EXAM,
            target_id=submission_id,
            operator_id=current_user["user_id"],
            tenant_id=current_user["tenant_id"],
            decision={**decision, "note": "考官人工确认批改结果"},
            target_payload={
                "final_score": structured.get("final_score", 0),
                "full_score": structured.get("full_score", 0),
                "score_rate": structured.get("score_rate", 0),
                "weak_points": structured.get("weak_points", []),
                "weak_points_summary": structured.get("weak_points_summary", ""),
            },
        )
        final_result = (audit or {}).get("final_result")
    except Exception as qg_err:                       # noqa: BLE001
        logger.error("safety_exam.final_summary_failed", submission_id=submission_id,
                     error=str(qg_err), exc_info=True)

    await write_audit(
        "safety_exam.confirm",
        user_id=current_user["user_id"],
        tenant_id=current_user["tenant_id"],
        resource=submission_id,
        detail={"action": req.action, "modifications": len(mods),
                "final_score": structured.get("final_score", 0)},
    )

    logger.info(
        "safety_exam.published",
        submission_id=submission_id,
        examiner_id=current_user["user_id"],
        final_score=structured.get("final_score", 0),
    )

    return {
        "submission_id":       submission_id,
        "status":              "published",
        "final_score":         structured.get("final_score", 0),
        "full_score":          structured.get("full_score", 0),
        "score_rate":          structured.get("score_rate", 0),
        "weak_points":         structured.get("weak_points", []),
        "weak_points_summary": structured.get("weak_points_summary", ""),
        "final_result":        final_result,
    }


# ──────────────────────────────────────────────────────────────
# 持久化后台任务处理器：safety_exam.grade
# ──────────────────────────────────────────────────────────────

def _remove_tmp_file(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


async def _run_safety_exam_job(payload: dict, meta: dict) -> None:
    submission_id  = payload["submission_id"]
    safety_exam_id = payload["safety_exam_id"]
    operator_id    = payload["operator_id"]
    tenant_id      = payload.get("tenant_id") or "tenant_default"
    # 不信任 payload 里的路径：按业务 ID 从共享上传目录确定性推导（多实例/重启后仍可找到）
    word_file_path = file_store.path_for("safety_exam", submission_id, ".docx")
    attempts       = int(meta.get("attempts", 1))
    max_attempts   = int(meta.get("max_attempts", 1))
    is_final       = attempts >= max_attempts

    config = build_config(operator_id, submission_id)  # noqa: F841  (thread_id 由 run_job 按相同格式拼接)
    initial_state = {
        "messages":            [],
        "operator_id":         operator_id,
        "tenant_id":           tenant_id,
        "session_id":          submission_id,
        "safety_exam_id":      safety_exam_id,
        "submission_id":       submission_id,
        "word_file_path":      word_file_path,
        "parsed_questions":    [],
        "objective_results":   [],
        "subjective_results":  [],
        "case_results":        [],
        "pre_review_summary":  {},
        "weak_points":         [],
        "weak_points_summary": "",
        "examiner_decision":   None,
        "final_results":       [],
        "structured_output":   None,
        "fallback_used":       False,
        "examiner_notified":   False,
        "published":           False,
    }
    try:
        # 统一治理执行：预算预扣 / 并发闸门 / 熔断重试 / trace / 指标（与同步对话同一入口）
        from backend.core.orchestrator import AgentType, get_orchestrator
        await get_orchestrator().run_job(
            agent_type=AgentType.SAFETY_EXAM,
            operator_id=operator_id,
            tenant_id=tenant_id,
            session_id=submission_id,
            initial_state=initial_state,
        )
    except Exception as e:
        logger.error("safety_exam.grading_job_failed", submission_id=submission_id,
                     attempt=attempts, max_attempts=max_attempts, error=str(e), exc_info=True)
        if is_final:
            # 最终失败：回滚为 submitted 允许重新提交，并清理临时文件
            try:
                async with AsyncSessionLocal() as db_sess:
                    async with db_sess.begin():
                        await db_sess.execute(
                            text("""
                                UPDATE safety_exam_submissions
                                SET status = 'submitted', updated_at = NOW()
                                WHERE id = :sid AND status = 'ai_processing'
                            """),
                            {"sid": submission_id},
                        )
            except Exception as db_err:
                logger.warning("safety_exam.status_reset_failed", submission_id=submission_id,
                               error=str(db_err))
            file_store.delete_upload("safety_exam", submission_id, ".docx")
        raise
    else:
        file_store.delete_upload("safety_exam", submission_id, ".docx")
        await _run_safety_exam_quality_gate(
            submission_id, operator_id, tenant_id, is_final=is_final
        )


async def _run_safety_exam_quality_gate(
    submission_id: str, operator_id: str, tenant_id: str, is_final: bool = True,
) -> None:
    """试卷批改完成（图停在考官确认 interrupt）后：质疑评审 → 合理自动放行 / 不合理转人工 → 汇总。"""
    from backend.core import quality_gate

    try:
        graph = _get_graph()
        snap = await graph.aget_state(build_config(operator_id, submission_id))
        state_vals = (snap.values if snap else {}) or {}
        pre_summary = state_vals.get("pre_review_summary") or {}
        if not pre_summary:
            # 图状态丢失（如进程重启后 MemorySaver 清空）：保守转人工
            await quality_gate.ensure_pending_human(
                quality_gate.TARGET_SAFETY_EXAM, submission_id, operator_id, tenant_id,
                {}, "未读取到试卷批改状态（可能服务重启），请人工复核",
            )
            return

        payload = {
            "pre_review_summary": pre_summary,
            "weak_points": state_vals.get("weak_points", []),
            "weak_points_summary": state_vals.get("weak_points_summary", ""),
        }
        # 组卷原文节选：题号 + 题型 + 题干 + 标准答案 + 作答，供质疑评审核对证据
        parsed = state_vals.get("parsed_questions", []) or []
        source_lines = []
        for q in parsed[:40]:
            source_lines.append(
                f"第{q.get('question_no', '?')}题[{q.get('question_type', '')}] "
                f"题干：{str(q.get('content', ''))[:400]} "
                f"标准答案：{str(q.get('correct_answer', ''))[:300]} "
                f"作答：{str(q.get('operator_answer', ''))[:500]}"
            )
        source_text = "\n".join(source_lines)

        audit = await quality_gate.run_quality_gate(
            target_type=quality_gate.TARGET_SAFETY_EXAM,
            target_id=submission_id,
            operator_id=operator_id,
            tenant_id=tenant_id,
            payload=payload,
            source_text=source_text,
        )

        if audit.get("status") == quality_gate.STATUS_PASSED and audit.get("final_result"):
            # 评审合理 → 自动放行：恢复被 interrupt 的批改图，应用"通过"决定并发布结果
            try:
                published = await quality_gate.auto_confirm_safety_exam(submission_id, operator_id)
                logger.info("safety_exam.auto_released", submission_id=submission_id,
                            final_score=published.get("final_score"))
            except Exception as pub_err:             # noqa: BLE001
                logger.error("safety_exam.auto_release_publish_failed", submission_id=submission_id,
                             error=str(pub_err), exc_info=True)
                await quality_gate.mark_audit_pending_human(
                    audit["id"], f"自动放行发布失败：{type(pub_err).__name__}: {pub_err}"
                )
        else:
            logger.info("safety_exam.pending_human", submission_id=submission_id,
                        audit_id=audit.get("id"))
    except Exception as qg_err:                      # noqa: BLE001
        logger.error("safety_exam.quality_gate_failed", submission_id=submission_id,
                     error=str(qg_err), exc_info=True)
        try:
            await quality_gate.ensure_pending_human(
                quality_gate.TARGET_SAFETY_EXAM, submission_id, operator_id, tenant_id,
                {}, f"质量闸门异常：{type(qg_err).__name__}: {qg_err}",
            )
        except Exception:                            # noqa: BLE001
            logger.error("safety_exam.ensure_pending_human_failed", submission_id=submission_id,
                         exc_info=True)


register_job_handler("safety_exam.grade", _run_safety_exam_job)
