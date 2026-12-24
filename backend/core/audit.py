# backend/core/audit.py
# 审计日志：关键写操作/敏感读取 → 追加写入 audit_logs 表（append-only）
#
# 用途：谁改了分、谁发布了结果、谁查了标准答案（预批改详情）、谁看了报告——可追溯
# 原则：审计失败只告警、不影响主业务（但不能静默：写 logger.warning）

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from backend.core.logger import get_logger

logger = get_logger(__name__)


async def write_audit(
    event: str,
    *,
    user_id: str = "",
    tenant_id: str = "tenant_default",
    resource: str = "",
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """写一条审计记录。event 例：safety_exam.confirm / opreport.view / auth.login_ok"""
    try:
        from sqlalchemy import text
        from backend.dependencies import AsyncSessionLocal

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
                        "detail": json.dumps(detail or {}, ensure_ascii=False),
                    },
                )
        logger.info("audit.event", event=event, user_id=str(user_id), resource=str(resource))
    except Exception as e:
        # 审计失败不阻断业务，但必须留痕
        logger.warning("audit.write_failed", event=event, resource=str(resource), error=str(e))
