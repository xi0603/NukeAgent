# backend/db/migrations.py
#
# 启动时自动执行的 Schema 补丁（全部幂等，可重复运行）。
# 规则：
#   - 只写 ADD COLUMN IF NOT EXISTS / CREATE INDEX IF NOT EXISTS 等幂等 DDL
#   - 禁止写 DROP / TRUNCATE 等破坏性变更
#   - 每次 init_db.sql 新增字段，同步在 _MIGRATIONS 里追加一条

from sqlalchemy import text
from backend.dependencies import AsyncSessionLocal
from backend.core.logger import get_logger

logger = get_logger(__name__)

# ── 所有需要补丁的 DDL，按时间顺序追加。SQL 必须幂等（IF NOT EXISTS）──
_MIGRATIONS: list[tuple[str, str]] = [
    (
        "safety_exam_submissions.weak_points",
        "ALTER TABLE safety_exam_submissions ADD COLUMN IF NOT EXISTS weak_points JSONB",
    ),
    (
        "safety_exam_reviews.knowledge_tag",
        "ALTER TABLE safety_exam_reviews ADD COLUMN IF NOT EXISTS knowledge_tag VARCHAR(128)",
    ),
    (
        "safety_exam_submissions.weak_points_summary",
        "ALTER TABLE safety_exam_submissions ADD COLUMN IF NOT EXISTS weak_points_summary TEXT",
    ),
    (
        "idx_safety_exam_submissions_operator_created",
        "CREATE INDEX IF NOT EXISTS idx_safety_exam_submissions_operator_created "
        "ON safety_exam_submissions (operator_id, created_at DESC)",
    ),
    (
        "idx_opreport_reviews_operator_created",
        "CREATE INDEX IF NOT EXISTS idx_opreport_reviews_operator_created "
        "ON opreport_reviews (operator_id, created_at DESC)",
    ),
    (
        "audit_logs.table",
        "CREATE TABLE IF NOT EXISTS audit_logs ("
        "id UUID PRIMARY KEY DEFAULT uuid_generate_v4(), "
        "tenant_id VARCHAR(64) NOT NULL DEFAULT 'tenant_default', "
        "user_id VARCHAR(64) NOT NULL DEFAULT '', "
        "event VARCHAR(64) NOT NULL, "
        "resource VARCHAR(128) NOT NULL DEFAULT '', "
        "detail JSONB, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
    ),
    (
        "idx_audit_logs_tenant_created",
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_created "
        "ON audit_logs (tenant_id, created_at DESC)",
    ),
    (
        "users.token_version",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INT NOT NULL DEFAULT 0",
    ),
    (
        "background_jobs.table",
        "CREATE TABLE IF NOT EXISTS background_jobs ("
        "id UUID PRIMARY KEY DEFAULT uuid_generate_v4(), "
        "tenant_id VARCHAR(64) NOT NULL DEFAULT 'tenant_default', "
        "operator_id VARCHAR(64) NOT NULL DEFAULT '', "
        "kind VARCHAR(64) NOT NULL, "
        "payload JSONB NOT NULL DEFAULT '{}'::jsonb, "
        "status VARCHAR(16) NOT NULL DEFAULT 'pending', "
        "worker_id VARCHAR(64), "
        "attempts INT NOT NULL DEFAULT 0, "
        "max_attempts INT NOT NULL DEFAULT 2, "
        "error_msg TEXT, "
        "next_run_at TIMESTAMPTZ, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
        "started_at TIMESTAMPTZ, "
        "finished_at TIMESTAMPTZ, "
        "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
    ),
    (
        "idx_background_jobs_status_created",
        "CREATE INDEX IF NOT EXISTS idx_background_jobs_status_created "
        "ON background_jobs (status, created_at)",
    ),
    (
        "background_jobs.worker_id",
        "ALTER TABLE background_jobs ADD COLUMN IF NOT EXISTS worker_id VARCHAR(64)",
    ),
    (
        "refresh_tokens.table",
        "CREATE TABLE IF NOT EXISTS refresh_tokens ("
        "jti VARCHAR(64) PRIMARY KEY, "
        "user_id UUID NOT NULL, "
        "tenant_id VARCHAR(64) NOT NULL DEFAULT 'tenant_default', "
        "expires_at TIMESTAMPTZ NOT NULL, "
        "revoked_at TIMESTAMPTZ, "
        "replaced_by VARCHAR(64), "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
    ),
    (
        "idx_refresh_tokens_user_id",
        "CREATE INDEX IF NOT EXISTS idx_refresh_tokens_user_id ON refresh_tokens (user_id)",
    ),
    (
        "uq_users_tenant_username",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_tenant_username ON users (tenant_id, username)",
    ),
    (
        "background_jobs.next_run_at",
        "ALTER TABLE background_jobs ADD COLUMN IF NOT EXISTS next_run_at TIMESTAMPTZ",
    ),
    (
        "quality_audits.table",
        "CREATE TABLE IF NOT EXISTS quality_audits ("
        "id UUID PRIMARY KEY DEFAULT uuid_generate_v4(), "
        "tenant_id VARCHAR(64) NOT NULL DEFAULT 'tenant_default', "
        "operator_id VARCHAR(64) NOT NULL DEFAULT '', "
        "target_type VARCHAR(32) NOT NULL, "
        "target_id VARCHAR(128) NOT NULL, "
        "status VARCHAR(24) NOT NULL DEFAULT 'pending_human' "
        "CHECK (status IN ('passed', 'pending_human', 'resolving', 'human_resolved')), "
        "verdict VARCHAR(16) NOT NULL DEFAULT 'reject', "
        "reasonableness_score INT NOT NULL DEFAULT 0, "
        "confidence DOUBLE PRECISION NOT NULL DEFAULT 0, "
        "target_payload JSONB, "
        "critic_output JSONB, "
        "human_decision JSONB, "
        "human_handler_id VARCHAR(64), "
        "human_handled_at TIMESTAMPTZ, "
        "final_result JSONB, "
        "error_msg TEXT, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
        "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
    ),
    (
        "uq_quality_audits_target",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_quality_audits_target "
        "ON quality_audits (target_type, target_id)",
    ),
    (
        "idx_quality_audits_status_updated",
        "CREATE INDEX IF NOT EXISTS idx_quality_audits_status_updated "
        "ON quality_audits (tenant_id, status, updated_at DESC)",
    ),
]


async def run_migrations() -> None:
    """
    在应用启动时执行所有 Schema 补丁。
    Fail-fast：任何一条迁移失败都会抛 RuntimeError 阻止应用启动——
    避免「Schema 不对但服务健康地跑起来，然后所有请求 500」。
    """
    failed: list[tuple[str, str]] = []
    async with AsyncSessionLocal() as session:
        for desc, sql in _MIGRATIONS:
            try:
                await session.execute(text(sql))
                await session.commit()
                logger.debug("db.migration_applied", column=desc)
            except Exception as e:
                await session.rollback()
                err = str(e)
                if "already exists" in err:
                    continue
                logger.error("db.migration_failed", column=desc, error=err)
                failed.append((desc, err))

    if failed:
        names = ", ".join(d for d, _ in failed)
        raise RuntimeError(f"数据库迁移失败（{len(failed)} 项）: {names}")

    logger.info("db.migrations_done", count=len(_MIGRATIONS))
