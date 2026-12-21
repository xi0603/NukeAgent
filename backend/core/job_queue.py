# backend/core/job_queue.py
# 持久化后台任务队列（PostgreSQL background_jobs 表）：
#   - 替代裸 asyncio.create_task：任务落库、重启可恢复、失败可重试、有状态可查
#   - 多 worker 安全：FOR UPDATE SKIP LOCKED 抢占
#   - 每个任务执行时设置 observability 的 agent/tenant 上下文（token 记账 & 指标归属正确）
#
# 使用：
#   1) register_job_handler("safety_exam.grade", async_fn)   # async_fn(payload, meta)
#   2) await dispatch_job("safety_exam.grade", payload, tenant_id, operator_id)
#   3) lifespan 中 start_job_worker() / stop_job_worker()
#
# 说明：worker 未启动（例如未走 lifespan 的测试）或入队失败时，dispatch_job 自动退回进程内 task。

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional

from sqlalchemy import text

from backend.core.logger import get_logger
from backend.core.observability import (
    JOB_ENQUEUED_TOTAL,
    JOB_FINISHED_TOTAL,
    reset_current_agent,
    reset_current_tenant,
    set_current_agent,
    set_current_tenant,
    trace_span,
)
from backend.dependencies import AsyncSessionLocal

logger = get_logger(__name__)

JobHandler = Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[None]]

_HANDLERS: Dict[str, JobHandler] = {}
_worker_task: Optional[asyncio.Task] = None
_active_job_tasks: set[asyncio.Task] = set()
_inline_tasks: set[asyncio.Task] = set()
# 本进程唯一标识：写入 background_jobs.worker_id，用于区分「别的实例正在跑」与「崩溃遗留」
_WORKER_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def register_job_handler(kind: str, handler: JobHandler) -> None:
    """注册某类后台任务的处理器（同一 kind 后注册的覆盖先注册的）。"""
    _HANDLERS[kind] = handler


def _decode_payload(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (str, bytes, bytearray)):
        try:
            data = json.loads(payload)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def is_job_worker_running() -> bool:
    return _worker_task is not None and not _worker_task.done()


# ── 入队 / 分发 ────────────────────────────────────────────────
async def enqueue_job(
    kind: str,
    payload: Dict[str, Any],
    tenant_id: str = "tenant_default",
    operator_id: str = "",
    max_attempts: int = 2,
) -> str:
    """写入一条 pending 任务，返回 job_id。"""
    async with AsyncSessionLocal() as session:
        row = (await session.execute(
            text("""
                INSERT INTO background_jobs (tenant_id, operator_id, kind, payload, status, max_attempts)
                VALUES (:tenant_id, :operator_id, :kind, CAST(:payload AS JSONB), 'pending', :max_attempts)
                RETURNING id
            """),
            {
                "tenant_id": tenant_id or "tenant_default",
                "operator_id": str(operator_id or ""),
                "kind": kind,
                "payload": json.dumps(payload or {}, ensure_ascii=False),
                "max_attempts": int(max_attempts),
            },
        )).fetchone()
        await session.commit()
    job_id = str(row[0])
    try:
        JOB_ENQUEUED_TOTAL.inc({"kind": kind})
    except Exception:
        pass
    logger.info("job.enqueued", job_id=job_id, kind=kind, tenant_id=tenant_id)
    return job_id


def _run_inline_job(kind: str, payload: Dict[str, Any], tenant_id: str, operator_id: str) -> asyncio.Task:
    """进程内兜底执行（worker 未启动 / 入队失败）：与 worker 相同的上下文与错误处理。"""
    handler = _HANDLERS.get(kind)
    agent_name = kind.split(".")[0] if kind else "default"

    async def _runner():
        agent_token = set_current_agent(agent_name)
        tenant_token = set_current_tenant(tenant_id or "tenant_default")
        meta = {
            "job_id": None, "kind": kind, "tenant_id": tenant_id,
            "operator_id": operator_id, "attempts": 1, "max_attempts": 1,
        }
        try:
            with trace_span(f"job.{kind}", agent=agent_name, mode="inline", tenant_id=tenant_id or "tenant_default"):
                if handler is None:
                    raise RuntimeError(f"no job handler registered for kind={kind}")
                await handler(_decode_payload(payload), meta)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("job.inline_failed", kind=kind, error=str(e), exc_info=True)
        finally:
            reset_current_agent(agent_token)
            reset_current_tenant(tenant_token)

    task = asyncio.create_task(_runner())
    _inline_tasks.add(task)
    task.add_done_callback(_inline_tasks.discard)
    return task


async def dispatch_job(
    kind: str,
    payload: Dict[str, Any],
    tenant_id: str = "tenant_default",
    operator_id: str = "",
    max_attempts: Optional[int] = None,
) -> str:
    """分发后台任务：优先写入持久化队列；worker 未运行或入队异常 → 退化为进程内 task。

    返回 "queued" 或 "inline"。
    """
    if max_attempts is None:
        try:
            from backend.config import get_settings
            max_attempts = int(get_settings().job_max_attempts)
        except Exception:
            max_attempts = 2

    if is_job_worker_running():
        try:
            await enqueue_job(kind, payload, tenant_id=tenant_id,
                              operator_id=operator_id, max_attempts=max_attempts)
            return "queued"
        except Exception as e:
            logger.warning("job.enqueue_failed_fallback_inline", kind=kind, error=str(e))

    _run_inline_job(kind, payload, tenant_id, operator_id)
    return "inline"


# ── Worker ────────────────────────────────────────────────────
async def _recover_stale_jobs() -> None:
    """恢复崩溃遗留的 running 任务。

    多实例安全：只恢复 `started_at` 超过 stale_minutes 的旧任务，
    不会把其他实例「正在跑」的任务重排（否则会重复计费/重复写库）。
    """
    try:
        from backend.config import get_settings
        stale_minutes = int(getattr(get_settings(), "job_stale_minutes", 15) or 15)
    except Exception:
        stale_minutes = 15
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("""
                UPDATE background_jobs
                SET status = 'failed', error_msg = COALESCE(error_msg, 'worker crashed or stale'),
                    finished_at = NOW(), updated_at = NOW()
                WHERE status = 'running'
                  AND started_at < NOW() - make_interval(mins => :stale_minutes)
                  AND attempts >= max_attempts
            """), {"stale_minutes": stale_minutes})
            recovered = await session.execute(text("""
                UPDATE background_jobs
                SET status = 'pending', worker_id = NULL, updated_at = NOW()
                WHERE status = 'running'
                  AND started_at < NOW() - make_interval(mins => :stale_minutes)
                  AND attempts < max_attempts
            """), {"stale_minutes": stale_minutes})
            await session.commit()
        logger.info("job.stale_recovered", requeued=getattr(recovered, "rowcount", 0),
                    stale_minutes=stale_minutes)
    except Exception as e:
        logger.warning("job.stale_recover_failed", error=str(e))


async def _claim_next_job() -> Optional[Dict[str, Any]]:
    async with AsyncSessionLocal() as session:
        row = (await session.execute(text("""
            UPDATE background_jobs
            SET status = 'running', attempts = attempts + 1,
                worker_id = :worker_id, started_at = NOW(), updated_at = NOW()
            WHERE id = (
                SELECT id FROM background_jobs
                WHERE status = 'pending'
                  AND (next_run_at IS NULL OR next_run_at <= NOW())
                ORDER BY created_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING id, kind, payload, tenant_id, operator_id, attempts, max_attempts, worker_id
        """), {"worker_id": _WORKER_ID})).mappings().fetchone()
        await session.commit()
    if not row:
        return None
    return {
        "id": str(row["id"]),
        "kind": row["kind"],
        "payload": _decode_payload(row["payload"]),
        "tenant_id": row["tenant_id"],
        "operator_id": row["operator_id"],
        "attempts": int(row["attempts"] or 1),
        "max_attempts": int(row["max_attempts"] or 1),
        "worker_id": row["worker_id"],
    }


async def _mark_job_result(job: Dict[str, Any], error: Optional[Exception]) -> None:
    async with AsyncSessionLocal() as session:
        if error is None:
            await session.execute(text("""
                UPDATE background_jobs
                SET status = 'done', error_msg = NULL, next_run_at = NULL,
                    finished_at = NOW(), updated_at = NOW()
                WHERE id = :id
            """), {"id": job["id"]})
            try:
                JOB_FINISHED_TOTAL.inc({"kind": job.get("kind", ""), "status": "done"})
            except Exception:
                pass
        elif job["attempts"] >= job["max_attempts"]:
            await session.execute(text("""
                UPDATE background_jobs
                SET status = 'failed', error_msg = :err, next_run_at = NULL,
                    finished_at = NOW(), updated_at = NOW()
                WHERE id = :id
            """), {"id": job["id"], "err": str(error)[:1000]})
            try:
                JOB_FINISHED_TOTAL.inc({"kind": job.get("kind", ""), "status": "failed"})
            except Exception:
                pass
        else:
            # 失败重试：指数退避（5s, 10s, 20s... 上限 300s），避免两个 worker 间热循环重试
            delay = min(300, 5 * (2 ** max(0, int(job["attempts"]) - 1)))
            await session.execute(text("""
                UPDATE background_jobs
                SET status = 'pending', worker_id = NULL, error_msg = :err,
                    next_run_at = NOW() + make_interval(secs => :delay), updated_at = NOW()
                WHERE id = :id
            """), {"id": job["id"], "err": str(error)[:1000], "delay": float(delay)})
        await session.commit()


async def _execute_claimed_job(job: Dict[str, Any]) -> None:
    kind = job["kind"]
    handler = _HANDLERS.get(kind)
    agent_name = kind.split(".")[0] if kind else "default"
    agent_token = set_current_agent(agent_name)
    tenant_token = set_current_tenant(job["tenant_id"] or "tenant_default")
    meta = {
        "job_id": job["id"], "kind": kind, "tenant_id": job["tenant_id"],
        "operator_id": job["operator_id"], "attempts": job["attempts"],
        "max_attempts": job["max_attempts"],
    }
    error: Optional[Exception] = None

    async def _heartbeat():
        """定期刷新 started_at，让长任务（> stale_minutes）不被误判为崩溃遗留而重排。"""
        try:
            while True:
                await asyncio.sleep(60)
                try:
                    async with AsyncSessionLocal() as hb_sess:
                        await hb_sess.execute(
                            text("UPDATE background_jobs SET started_at = NOW(), updated_at = NOW() "
                                 "WHERE id = :id AND status = 'running'"),
                            {"id": job["id"]},
                        )
                        await hb_sess.commit()
                except Exception:
                    pass
        except asyncio.CancelledError:
            return

    hb_task = asyncio.create_task(_heartbeat())
    try:
        with trace_span(f"job.{kind}", agent=agent_name, job_id=job["id"],
                        tenant_id=job.get("tenant_id", "tenant_default")):
            if handler is None:
                raise RuntimeError(f"no job handler registered for kind={kind}")
            await handler(job["payload"], meta)
    except asyncio.CancelledError:
        # worker 被取消：把任务记成失败原因并交给 finally 退回 pending（下次启动恢复）
        error = RuntimeError("worker cancelled")
        raise
    except Exception as e:
        error = e
        logger.error("job.failed", job_id=job["id"], kind=kind, attempts=job["attempts"],
                     max_attempts=job["max_attempts"], error=str(e), exc_info=True)
    finally:
        hb_task.cancel()
        try:
            await _mark_job_result(job, error)
        except Exception as e:
            logger.error("job.mark_result_failed", job_id=job["id"], error=str(e))
        reset_current_agent(agent_token)
        reset_current_tenant(tenant_token)


async def _cleanup_old_jobs(retention_days: int = 30) -> None:
    """清理已结束且超过保留期的 job 记录 + 过期/已吊销的 refresh token（防止表无限增长）。"""
    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                text("""
                    DELETE FROM background_jobs
                    WHERE status IN ('done', 'failed')
                      AND finished_at < NOW() - make_interval(days => :days)
                """),
                {"days": int(retention_days)},
            )
            try:
                await session.execute(text("""
                    DELETE FROM refresh_tokens
                    WHERE expires_at < NOW() - INTERVAL '1 day'
                       OR (revoked_at IS NOT NULL AND revoked_at < NOW() - INTERVAL '7 days')
                """))
            except Exception as te:
                logger.warning("job.refresh_token_cleanup_failed", error=str(te))
            await session.commit()
        logger.info("job.cleanup_done", deleted=getattr(result, "rowcount", 0))
    except Exception as e:
        logger.warning("job.cleanup_failed", error=str(e))


async def _worker_loop(interval: float, concurrency: int = 2) -> None:
    """并发消费循环：同时最多跑 concurrency 个 job（每个 job 一个 asyncio task）。"""
    concurrency = max(1, int(concurrency))
    logger.info("job.worker_started", interval=interval, concurrency=concurrency)
    last_cleanup = time.monotonic()
    while True:
        # 清理已完成的 job task
        for t in list(_active_job_tasks):
            if t.done():
                _active_job_tasks.discard(t)

        claimed_any = False
        try:
            while len(_active_job_tasks) < concurrency:
                job = await _claim_next_job()
                if job is None:
                    break
                claimed_any = True
                task = asyncio.create_task(_execute_claimed_job(job))
                _active_job_tasks.add(task)
                task.add_done_callback(_active_job_tasks.discard)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("job.claim_failed", error=str(e))

        if time.monotonic() - last_cleanup >= 3600:
            await _cleanup_old_jobs()
            await _recover_stale_jobs()
            last_cleanup = time.monotonic()

        if not claimed_any:
            await asyncio.sleep(interval)
        else:
            await asyncio.sleep(0)   # 让出事件循环；还有空位则在下一轮继续抢占


async def start_job_worker() -> bool:
    """启动后台 job worker（幂等）。返回是否已运行。"""
    global _worker_task
    if is_job_worker_running():
        return True
    from backend.config import get_settings
    settings = get_settings()
    if not settings.job_worker_enabled:
        logger.info("job.worker_disabled")
        return False
    await _recover_stale_jobs()
    concurrency = int(getattr(settings, "job_worker_concurrency", 2) or 2)
    _worker_task = asyncio.create_task(_worker_loop(float(settings.job_poll_interval), concurrency))
    return True


async def stop_job_worker() -> None:
    """停止 worker：取消消费循环与在跑 job（被取消的 job 会退回 pending，下次启动恢复）。"""
    global _worker_task
    task = _worker_task
    _worker_task = None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    for t in list(_active_job_tasks):
        if not t.done():
            t.cancel()
    if _active_job_tasks:
        await asyncio.gather(*list(_active_job_tasks), return_exceptions=True)
        _active_job_tasks.clear()
    logger.info("job.worker_stopped")
