# backend/core/audit.py
# 审计日志：关键写操作/敏感读取 → 追加写入 audit_logs 表（append-only + 哈希链）
#
# 用途：谁改了分、谁发布了结果、谁查了标准答案（预批改详情）、谁看了报告——可追溯
#
# 防篡改（哈希链）：
#   每条审计记录 entry_hash = sha256(canonical(prev_hash + 业务字段))，
#   prev_hash 指向上一条记录的 entry_hash（第一条为 "GENESIS"）。
#   写入用 pg_advisory_xact_lock 串行化，保证并发下链不分叉；
#   verify_audit_chain() 可重算整条链，发现任何一条被删/改/插队都会定位到断点。
#   旧库未迁移出新列时自动退回普通写入（只告警、不阻断业务）；verify 会把这类记录计为 unchained。
#
# 原则：审计失败只告警、不影响主业务（但不能静默：写 logger.warning）

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

from backend.core.logger import get_logger

logger = get_logger(__name__)

GENESIS_HASH = "GENESIS"
_ADVISORY_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('nuke_audit_chain'))"


def compute_entry_hash(
    prev_hash: str,
    *,
    tenant_id: str = "tenant_default",
    user_id: str = "",
    event: str = "",
    resource: str = "",
    detail: Optional[Dict[str, Any]] = None,
) -> str:
    """计算一条审计记录的哈希（与存储格式解耦的纯函数，可离线单测）。

    规范化 JSON（sort_keys + 紧凑分隔符）→ sha256(prev_hash | 业务字段)。
    """
    canonical = json.dumps(
        {
            "prev": prev_hash or GENESIS_HASH,
            "tenant_id": tenant_id or "tenant_default",
            "user_id": str(user_id or ""),
            "event": event or "",
            "resource": str(resource or ""),
            "detail": detail or {},
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def write_audit(
    event: str,
    *,
    user_id: str = "",
    tenant_id: str = "tenant_default",
    resource: str = "",
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """写一条审计记录（带哈希链）。失败不阻断业务，但必须留痕。"""
    detail = detail or {}
    try:
        from sqlalchemy import text
        from backend.dependencies import AsyncSessionLocal
    except Exception as e:                       # 离线/缺依赖环境：只告警
        logger.warning("audit.write_failed", event=event, resource=str(resource), error=str(e))
        return

    # ① 优先：哈希链写入（咨询锁串行化，避免并发写入链分叉）
    try:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(text(_ADVISORY_LOCK_SQL))
                row = (await session.execute(text(
                    "SELECT entry_hash FROM audit_logs "
                    "WHERE entry_hash IS NOT NULL ORDER BY seq DESC LIMIT 1"
                ))).fetchone()
                prev_hash = row[0] if row and row[0] else GENESIS_HASH
                entry_hash = compute_entry_hash(
                    prev_hash, tenant_id=tenant_id, user_id=user_id,
                    event=event, resource=resource, detail=detail,
                )
                await session.execute(
                    text("""
                        INSERT INTO audit_logs
                            (tenant_id, user_id, event, resource, detail, prev_hash, entry_hash)
                        VALUES
                            (:tenant_id, :user_id, :event, :resource,
                             CAST(:detail AS JSONB), :prev_hash, :entry_hash)
                    """),
                    {
                        "tenant_id": tenant_id or "tenant_default",
                        "user_id": str(user_id or ""),
                        "event": event,
                        "resource": str(resource or ""),
                        "detail": json.dumps(detail, ensure_ascii=False),
                        "prev_hash": prev_hash,
                        "entry_hash": entry_hash,
                    },
                )
        logger.info("audit.event", event=event, user_id=str(user_id), resource=str(resource))
        return
    except Exception as e:
        logger.warning("audit.chain_write_failed", event=event, resource=str(resource), error=str(e))

    # ② 降级：旧库尚未迁移出 seq/prev_hash/entry_hash 列 → 退回普通写入（不阻断业务）
    try:
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    text("""
                        INSERT INTO audit_logs (tenant_id, user_id, event, resource, detail)
                        VALUES (:tenant_id, :user_id, :event, :resource, CAST(:detail AS JSONB))
                    """),
                    {
                        "tenant_id": tenant_id or "tenant_default",
                        "user_id": str(user_id or ""),
                        "event": event,
                        "resource": str(resource or ""),
                        "detail": json.dumps(detail, ensure_ascii=False),
                    },
                )
        logger.warning("audit.event_unchained", event=event, resource=str(resource))
    except Exception as e:
        logger.warning("audit.write_failed", event=event, resource=str(resource), error=str(e))


async def verify_audit_chain() -> dict:
    """重算审计哈希链，返回 {ok, checked, unchained, broken_at, reason}。"""
    from sqlalchemy import text
    from backend.dependencies import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        unchained = (await session.execute(
            text("SELECT COUNT(*) FROM audit_logs WHERE entry_hash IS NULL")
        )).scalar() or 0
        rows = (await session.execute(text(
            "SELECT seq, tenant_id, user_id, event, resource, detail, prev_hash, entry_hash "
            "FROM audit_logs WHERE entry_hash IS NOT NULL ORDER BY seq ASC"
        ))).mappings().all()

    prev = GENESIS_HASH
    checked = 0
    for row in rows:
        detail = row["detail"]
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except Exception:
                detail = {}
        stored_prev = row["prev_hash"] or GENESIS_HASH
        broken_at = str(row["seq"]) if row["seq"] is not None else None
        if stored_prev != prev:
            return {"ok": False, "checked": checked, "unchained": int(unchained),
                    "broken_at": broken_at, "reason": "prev_hash_mismatch"}
        expected = compute_entry_hash(
            prev, tenant_id=row["tenant_id"], user_id=row["user_id"],
            event=row["event"], resource=row["resource"], detail=detail or {},
        )
        if expected != row["entry_hash"]:
            return {"ok": False, "checked": checked, "unchained": int(unchained),
                    "broken_at": broken_at, "reason": "entry_hash_mismatch"}
        prev = row["entry_hash"]
        checked += 1

    return {"ok": True, "checked": checked, "unchained": int(unchained),
            "broken_at": None, "reason": "ok"}


if __name__ == "__main__":
    h0 = compute_entry_hash(GENESIS_HASH, tenant_id="t1", user_id="u1", event="auth.login_ok",
                            resource="alice", detail={"role": "operator"})
    h1 = compute_entry_hash(h0, tenant_id="t1", user_id="u1", event="opreport.upload",
                            resource="r1", detail={"size_bytes": 1024})
    # 任何字段变化都会改变哈希
    h1_tampered = compute_entry_hash(h0, tenant_id="t1", user_id="u1", event="opreport.upload",
                                     resource="r1", detail={"size_bytes": 1025})
    assert h1 != h1_tampered and len(h0) == 64 and len(h1) == 64
    # 稳定可复现
    assert h0 == compute_entry_hash(GENESIS_HASH, tenant_id="t1", user_id="u1", event="auth.login_ok",
                                    resource="alice", detail={"role": "operator"})
    print("✅ audit 哈希链离线自测通过")
