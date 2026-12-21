# scripts/seed_data.py
# 执行：python scripts/seed_data.py
# 用途：灌入本地开发测试账号

import asyncio
import uuid
import os
import bcrypt
import asyncpg                       # PostgreSQL 异步驱动（脚本直接用它，简单直接）
from backend.config import get_settings

s = get_settings()
# 用环境变量拼出 asyncpg 的连接串（注意 asyncpg 用的是 postgresql:// 而非 +asyncpg）
DB_DSN = (
    f"postgresql://{s.db_user}:{s.db_password}"
    f"@{s.db_host}:{s.db_port}"
    f"/{s.db_name}"
)

TENANT_ID = "tenant_default"


def _hash_password(plain: str) -> str:
    """bcrypt 直接哈希（不依赖已停更的 passlib）。"""
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


async def seed_users():
    """灌入 4 个测试账号（已存在则跳过）。"""
    conn = await asyncpg.connect(DB_DSN)             # 连接数据库
    print("✅ 数据库连接成功，开始灌入测试账号...")
    try:
        users = [
            {"username": "admin",     "email": "admin@nukeagent.local",     "pwd": "Admin@123456",   "role": "admin"},
            {"username": "examiner01", "email": "examiner01@nukeagent.local", "pwd": "Examiner@123456", "role": "examiner"},
            {"username": "operator01", "email": "operator01@nukeagent.local", "pwd": "Operator@123456", "role": "operator"},
            {"username": "operator02", "email": "operator02@nukeagent.local", "pwd": "Operator@123456", "role": "operator"},
        ]
        for u in users:
            await conn.execute(
                """
                INSERT INTO users (id, tenant_id, username, email, password_hash, role)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (tenant_id, email) DO NOTHING
                """,
                str(uuid.uuid4()), TENANT_ID, u["username"], u["email"],
                _hash_password(u["pwd"]),            # 存哈希，绝不存明文
                u["role"],
            )
        print(f"✅ 测试账号灌入完成（{len(users)} 个，已存在则跳过）：")
        print("   admin@nukeagent.local      / Admin@123456")
        print("   examiner01@nukeagent.local  / Examiner@123456")
        print("   operator01@nukeagent.local  / Operator@123456")
        print("   operator02@nukeagent.local  / Operator@123456")
    finally:
        await conn.close()                           # 无论成败都关闭连接


if __name__ == "__main__":
    asyncio.run(seed_users())
    ...