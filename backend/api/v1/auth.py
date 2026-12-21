import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
import uvicorn
from fastapi import APIRouter, HTTPException, status, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from jose import JWTError, jwt

from backend.config import get_settings
from backend.dependencies import get_db, get_current_user, AsyncSessionLocal
from backend.core.logger import get_logger
from backend.core.audit import write_audit

router = APIRouter()                                          # 本模块的路由集合
logger = get_logger(__name__)


def _verify_password(plain: str, hashed: str) -> bool:
    """直接用 bcrypt 校验密码（不再依赖已停更的 passlib）。bcrypt 哈希格式标准兼容旧数据。"""
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


class LoginRequest(BaseModel):
    """登录请求体。"""
    username: str = Field(..., min_length=1, max_length=128, description="用户名或邮箱")
    password: str = Field(..., min_length=1, max_length=128, description="密码")
    tenant_id: str | None = Field(None, max_length=64, description="可选：多租户登录时指定租户")


class RefreshRequest(BaseModel):
    """刷新令牌请求体。"""
    refresh_token: str = Field(..., min_length=10, max_length=4096)


class TokenResponse(BaseModel):
    """登录/刷新成功的响应体。"""
    access_token: str                 # JWT 访问令牌
    token_type:   str = "bearer"      # 令牌类型，固定 bearer
    expires_in:   int                 # 访问令牌有效期（秒）
    role:         str                 # 用户角色
    user_id:      str                 # 用户ID
    refresh_token: str = ""           # 刷新令牌（用于换取新的访问令牌）


# ── Token 签发 ─────────────────────────────────────────────────
def _create_token(data: dict, expires_delta: timedelta, token_type: str = "access",
                  jti: str | None = None) -> str:
    """签发 JWT：带 type(access/refresh) / jti / iat / ver(吊销版本)。"""
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload = data.copy()
    payload.update({
        "type": token_type,
        "jti":  jti or uuid.uuid4().hex,
        "iat":  now,
        "exp":  now + expires_delta,
    })
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def _create_access_token(data: dict, expires_minutes: int) -> str:
    """兼容旧调用：只签发 access token。"""
    return _create_token(data, timedelta(minutes=expires_minutes), "access")


def _issue_tokens(row) -> tuple[TokenResponse, str, datetime]:
    """为用户行签发 access + refresh 令牌（含当前 token_version）。
    返回 (TokenResponse, refresh_jti, refresh_expires_at)——refresh_jti 写入 refresh_tokens 表用于轮换/复用检测。"""
    settings = get_settings()
    now = datetime.now(timezone.utc)
    base = {
        "sub":       str(row.id),
        "role":      row.role,
        "tenant_id": row.tenant_id,
        "ver":       int(row.token_version or 0),
    }
    refresh_jti = uuid.uuid4().hex
    refresh_expires = now + timedelta(days=settings.jwt_refresh_token_expire_days)
    access = _create_token(
        base, timedelta(minutes=settings.jwt_access_token_expire_minutes), "access"
    )
    refresh = _create_token(
        base, timedelta(days=settings.jwt_refresh_token_expire_days), "refresh", jti=refresh_jti
    )
    return TokenResponse(
        access_token=access,
        refresh_token=refresh,
        expires_in=settings.jwt_access_token_expire_minutes * 60,   # 分钟转秒
        role=row.role,
        user_id=str(row.id),
    ), refresh_jti, refresh_expires


@router.post("/login", response_model=TokenResponse)
async def login(
    req: LoginRequest,                            # 请求体自动解析为 LoginRequest
    request: Request,                             # 取客户端 IP 做登录限流
    db: AsyncSession = Depends(get_db),           # 注入数据库会话
):
    """用户登录，返回 JWT Access Token + Refresh Token（支持用户名或邮箱登录）。"""
    # ── 防暴力破解：IP 维度 + IP+用户名 维度双令牌桶限流 ──────────────
    from backend.core.distributed import check_rate_limit
    client_ip = request.client.host if request.client else "unknown"
    ip_allowed, ip_retry = await check_rate_limit(f"login:ip:{client_ip}")
    if not ip_allowed:
        await write_audit("auth.login_failed", resource=req.username[:64],
                          detail={"reason": "ip_rate_limited", "ip": client_ip})
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"登录尝试过于频繁，请 {max(1, int(ip_retry))} 秒后再试",
        )
    allowed, retry_after = await check_rate_limit(f"login:{client_ip}:{req.username}")
    if not allowed:
        await write_audit("auth.login_failed", resource=req.username[:64],
                          detail={"reason": "rate_limited", "ip": client_ip})
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"登录尝试过于频繁，请 {max(1, int(retry_after))} 秒后再试",
        )

    # 查用户：用户名或邮箱都行；可选按租户限定（多租户同名账号不再串号）
    result = await db.execute(
        text(
            "SELECT id, password_hash, role, tenant_id, is_active, token_version "
            "FROM users "
            "WHERE (username = :val OR email = :val) "
            "  AND (:tid = '' OR tenant_id = :tid) "
            "ORDER BY created_at ASC LIMIT 1"
        ),
        {"val": req.username, "tid": req.tenant_id or ""},
    )
    row = result.fetchone()
    if not row:                                   # 用户不存在
        await write_audit("auth.login_failed", user_id="", resource=req.username[:64],
                          detail={"reason": "user_not_found", "ip": client_ip})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

    if not row.is_active:                         # 账号被禁用（对调用方统一返回 401，避免枚举账号状态）
        await write_audit("auth.login_failed", user_id=str(row.id), tenant_id=row.tenant_id,
                          resource=req.username[:64], detail={"reason": "inactive", "ip": client_ip})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")
    # 密码校验是 CPU 密集型（~100ms），用线程池避免阻塞事件循环
    loop = asyncio.get_running_loop()
    password_ok = await loop.run_in_executor(
        None, _verify_password, req.password, row.password_hash
    )
    if not password_ok:                           # 密码不对
        await write_audit("auth.login_failed", user_id=str(row.id), tenant_id=row.tenant_id,
                          resource=req.username[:64], detail={"reason": "bad_password", "ip": client_ip})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

    tokens, refresh_jti, refresh_expires = _issue_tokens(row)
    # 记录 refresh token jti（轮换 + 复用检测）
    await db.execute(
        text(
            "INSERT INTO refresh_tokens (jti, user_id, tenant_id, expires_at) "
            "VALUES (:jti, :uid, :tid, :exp)"
        ),
        {"jti": refresh_jti, "uid": str(row.id), "tid": row.tenant_id, "exp": refresh_expires},
    )
    await write_audit("auth.login_ok", user_id=str(row.id), tenant_id=row.tenant_id,
                      resource=req.username[:64], detail={"role": row.role, "ip": client_ip})
    logger.info("auth.login_success", user_id=str(row.id), role=row.role)
    return tokens


@router.post("/refresh", response_model=TokenResponse)
async def refresh_tokens(req: RefreshRequest):
    """用 Refresh Token 换取新的 Access Token（轮换 + 复用检测）。

    - 每次 refresh 都签发新的 refresh token 并把旧的标记 revoked（一次性使用）
    - 已轮换/未知的 refresh token 再次出现 → 判定泄露，吊销该用户全部令牌（token_version+1）
    """
    settings = get_settings()
    try:
        payload = jwt.decode(
            req.refresh_token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm]
        )
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效的刷新令牌")

    if payload.get("type") != "refresh" or not payload.get("sub") or not payload.get("jti"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效的刷新令牌")

    try:
        uid = str(uuid.UUID(str(payload["sub"])))
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效的刷新令牌")
    jti = str(payload.get("jti"))

    async with AsyncSessionLocal() as db:
        row = (await db.execute(
            text("SELECT id, role, tenant_id, is_active, token_version FROM users WHERE id = :uid"),
            {"uid": uid},
        )).fetchone()
        if (
            not row
            or not row.is_active
            or int(payload.get("ver", 0)) != int(row.token_version or 0)
        ):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="刷新令牌已失效，请重新登录")

        rt = (await db.execute(
            text("SELECT user_id, revoked_at, replaced_by, expires_at FROM refresh_tokens "
                 "WHERE jti = :jti FOR UPDATE"),
            {"jti": jti},
        )).mappings().fetchone()

        if not rt or str(rt["user_id"]) != uid:
            # 未知 jti：保守吊销该用户全部令牌
            await db.execute(
                text("UPDATE users SET token_version = token_version + 1 WHERE id = :uid"),
                {"uid": uid},
            )
            await db.commit()
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="刷新令牌已失效，请重新登录")

        expires_at = rt["expires_at"]
        now = datetime.now(timezone.utc)
        try:
            expired = expires_at is not None and expires_at <= now
        except TypeError:
            expired = expires_at is not None and expires_at <= now.replace(tzinfo=None)
        if expired:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="刷新令牌已过期，请重新登录")

        if rt["revoked_at"] is not None:
            # 轮换宽限期：多标签页/多端同时 401 刷新时，另一个请求刚把旧 token 轮换掉 →
            # 在宽限期内允许旧 token 再换一对新令牌，不判定为泄露（避免并发刷新把用户踢下线）
            grace = int(getattr(settings, "refresh_rotation_grace_seconds", 30) or 0)
            revoked_age = None
            try:
                revoked_age = (now - rt["revoked_at"]).total_seconds()
            except TypeError:
                revoked_age = (now.replace(tzinfo=None) - rt["revoked_at"]).total_seconds()
            if rt.get("replaced_by") and revoked_age is not None and 0 <= revoked_age <= grace:
                tokens, grace_jti, grace_expires = _issue_tokens(row)
                await db.execute(
                    text("INSERT INTO refresh_tokens (jti, user_id, tenant_id, expires_at) "
                         "VALUES (:jti, :uid, :tid, :exp)"),
                    {"jti": grace_jti, "uid": uid, "tid": row.tenant_id, "exp": grace_expires},
                )
                await db.commit()
                return tokens

            # 宽限期外复用已被轮换的 refresh token → 泄露信号：吊销全部令牌并审计
            await db.execute(
                text("UPDATE users SET token_version = token_version + 1 WHERE id = :uid"),
                {"uid": uid},
            )
            await db.execute(
                text("UPDATE refresh_tokens SET revoked_at = NOW() "
                     "WHERE user_id = :uid AND revoked_at IS NULL"),
                {"uid": uid},
            )
            await db.commit()
            await write_audit("auth.refresh_reuse_detected", user_id=uid,
                              tenant_id=row.tenant_id, resource=jti[:64])
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="刷新令牌已被使用，请重新登录")

        tokens, new_jti, new_expires = _issue_tokens(row)
        upd = await db.execute(
            text("UPDATE refresh_tokens SET revoked_at = NOW(), replaced_by = :new "
                 "WHERE jti = :jti AND revoked_at IS NULL"),
            {"new": new_jti, "jti": jti},
        )
        if getattr(upd, "rowcount", 0) == 0:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="刷新令牌已失效，请重新登录")
        await db.execute(
            text("INSERT INTO refresh_tokens (jti, user_id, tenant_id, expires_at) "
                 "VALUES (:jti, :uid, :tid, :exp)"),
            {"jti": new_jti, "uid": uid, "tid": row.tenant_id, "exp": new_expires},
        )
        await db.commit()
    return tokens


@router.post("/logout")
async def logout(current_user: dict = Depends(get_current_user)):
    """退出登录：token_version + 1 + 吊销该用户全部 refresh token。"""
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("UPDATE users SET token_version = token_version + 1, updated_at = NOW() "
                 "WHERE id = :uid AND tenant_id = :tid"),
            {"uid": current_user["user_id"], "tid": current_user["tenant_id"]},
        )
        await db.execute(
            text("UPDATE refresh_tokens SET revoked_at = NOW() "
                 "WHERE user_id = :uid AND revoked_at IS NULL"),
            {"uid": current_user["user_id"]},
        )
        await db.commit()
    await write_audit("auth.logout", user_id=current_user["user_id"],
                      tenant_id=current_user["tenant_id"], resource=current_user["user_id"])
    return {"ok": True, "message": "已退出登录，所有令牌立即失效"}


@router.get("/me")
async def get_me(
    current_user: dict = Depends(get_current_user),   # 注入当前用户（顺带完成鉴权）
):
    """获取当前登录用户信息（用于验证 Token 是否有效）。"""
    return current_user


if __name__ == '__main__':
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)
    uvicorn.run(app, host="0.0.0.0", port=8000)
