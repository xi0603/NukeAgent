# backend/dependencies.py（数据库部分）
import uuid
from typing import AsyncGenerator
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials  # 解析 Authorization: Bearer 头
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from jose import JWTError, jwt                       # python-jose：JWT 的编解码库
import os,sys
nukeagents_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(nukeagents_path)
from backend.config import get_settings

settings = get_settings()

# ── 创建异步引擎（连接池）──
engine = create_async_engine(
    settings.database_url,        # 来自 config.py，最终来自 .env.local
    pool_size=10,                 # 连接池基础大小
    max_overflow=20,              # 高峰时最多再额外开 20 个连接
    echo=False,                   # True 会打印所有 SQL，调试时可临时打开
)

# ── 会话工厂 ──
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖：获取异步数据库会话，自动提交 / 回滚 / 关闭"""
    async with AsyncSessionLocal() as session:
        try:
            yield session            # 把会话交给接口使用（回顾 2.1.6 / 2.5）
            await session.commit()   # 接口正常结束 → 自动提交
        except Exception:
            await session.rollback() # 出错 → 自动回滚
            raise

# ── JWT 鉴权 ───────────────────────────────────────────────────
bearer_scheme = HTTPBearer()   # FastAPI 安全方案：自动从请求头解析 "Authorization: Bearer <token>"


async def _load_auth_state(uid: str):
    """查库读取用户当前的鉴权状态：(role, tenant_id, is_active, token_version)。
    兼容尚未迁移 token_version 列的旧库（视为 0）。"""
    async with AsyncSessionLocal() as db:
        try:
            row = (await db.execute(
                text("SELECT role, tenant_id, is_active, token_version FROM users WHERE id = :uid"),
                {"uid": uid},
            )).fetchone()
            if row:
                return row[0], row[1], bool(row[2]), int(row[3] or 0)
            return None
        except Exception as e:
            if "token_version" not in str(e):
                raise
        # 旧库兼容：没有 token_version 列
        row = (await db.execute(
            text("SELECT role, tenant_id, is_active FROM users WHERE id = :uid"),
            {"uid": uid},
        )).fetchone()
        if not row:
            return None
        return row[0], row[1], bool(row[2]), 0


async def get_current_user(
    # Depends(bearer_scheme)：FastAPI 自动取出 Bearer Token；没带或格式错会直接 401
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    """FastAPI 依赖：验证 JWT Token，并查库确认账号启用 + 令牌未被吊销（token_version）。
    返回 {"user_id": str, "role": str, "tenant_id": str}；Token 无效则抛 401。"""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="无效的认证凭证",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        # 用密钥和算法解码 Token；若签名不对/过期，会抛 JWTError
        payload = jwt.decode(
            credentials.credentials,            # 实际的 token 字符串
            settings.jwt_secret_key,            # 验签密钥（和签发时同一个）
            algorithms=[settings.jwt_algorithm],
        )
    except JWTError:                            # 解码失败（签名错/过期等）
        raise credentials_exception

    # refresh token 不能当 access token 用
    if payload.get("type", "access") != "access":
        raise credentials_exception

    user_id = payload.get("sub")
    if not user_id:
        raise credentials_exception
    try:
        uid = str(uuid.UUID(str(user_id)))
    except Exception:
        raise credentials_exception

    # 查库：账号仍启用 + token_version 一致（logout / 改密后旧令牌立即失效）
    try:
        state = await _load_auth_state(uid)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="认证服务暂时不可用，请稍后重试",
        )
    if not state:
        raise credentials_exception
    role, tenant_id, is_active, token_version = state
    if not is_active:
        raise credentials_exception
    if int(payload.get("ver", 0)) != int(token_version):
        raise credentials_exception

    # 把租户/用户绑定到当前 trace（供 /observability 按租户过滤，防止跨租户看 trace）
    try:
        from backend.core.observability import set_trace_attribute
        set_trace_attribute("tenant_id", tenant_id)
        set_trace_attribute("user_id", uid)
    except Exception:
        pass

    return {"user_id": uid, "role": role, "tenant_id": tenant_id}


def require_roles(*allowed_roles: str):
    """
    角色鉴权依赖工厂（RBAC）：
        admin_user = Depends(require_roles("admin"))
    当前用户角色不在白名单 → 403 权限不足。
    """
    async def _checker(current_user: dict = Depends(get_current_user)) -> dict:
        if current_user.get("role") not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="权限不足")
        return current_user

    return _checker


# 常用快捷依赖
require_admin = require_roles("admin")
require_examiner_or_admin = require_roles("examiner", "admin")


if __name__ == '__main__':
    ...
    # test_get_db.py（项目根目录）
    import asyncio
    from sqlalchemy import text
    async def main():
        # 模拟 FastAPI 调用依赖：迭代一次拿到 session，跑一条查询
        async for db in get_db():
            r = await db.execute(text(
                "SELECT current_database(), "
                "count(*) FROM information_schema.tables WHERE table_schema = :s"
            ), {"s": "public"})
            row = r.fetchone()
            print("get_db 连到库:", row[0])
            print("public 下表数量:", row[1])


    asyncio.run(main())
    print("get_db 测试通过 ✅")
