"""API 幂等鉴权 / RBAC / Token 生命周期单元测试。

说明：依赖 FastAPI/SQLAlchemy/python-jose（见 requirements-ci.txt）。
本机解释器缺少这些包时自动跳过（不阻塞纯标准库测试）。
"""
import asyncio
import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# config.py 有必填字段：提供最小测试环境变量
os.environ.setdefault("DB_USER", "ci")
os.environ.setdefault("DB_PASSWORD", "ci")
os.environ.setdefault("DEEPSEEK_API_KEY", "ci")
os.environ.setdefault("JWT_SECRET_KEY", "ci-test-secret")

API_DEPS_ERROR = None
try:
    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials
    from jose import jwt

    from backend.config import get_settings
    from backend.dependencies import (
        get_current_user,
        require_admin,
        require_examiner_or_admin,
        require_roles,
    )
    from backend.api.v1 import auth as auth_module
except Exception as exc:                                # 缺依赖 → 跳过
    API_DEPS_ERROR = exc
    HAS_API_DEPS = False
else:
    HAS_API_DEPS = True


def _creds(token: str):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


@unittest.skipUnless(HAS_API_DEPS, f"API deps not installed: {API_DEPS_ERROR}")
class TestRBAC(unittest.TestCase):
    def test_require_roles_allows_and_forbids(self):
        checker = require_roles("examiner", "admin")
        user = {"user_id": "u1", "role": "examiner", "tenant_id": "t1"}
        self.assertEqual(asyncio.run(checker(user)), user)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(checker({"user_id": "u2", "role": "operator", "tenant_id": "t1"}))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_admin_and_examiner_shortcuts(self):
        admin = {"user_id": "a", "role": "admin", "tenant_id": "t"}
        examiner = {"user_id": "e", "role": "examiner", "tenant_id": "t"}
        operator = {"user_id": "o", "role": "operator", "tenant_id": "t"}
        self.assertEqual(asyncio.run(require_admin(admin)), admin)
        self.assertEqual(asyncio.run(require_examiner_or_admin(examiner)), examiner)
        with self.assertRaises(HTTPException):
            asyncio.run(require_admin(examiner))
        with self.assertRaises(HTTPException):
            asyncio.run(require_examiner_or_admin(operator))


@unittest.skipUnless(HAS_API_DEPS, f"API deps not installed: {API_DEPS_ERROR}")
class TestTokenLifecycle(unittest.TestCase):
    def test_access_token_has_type_jti_ver(self):
        settings = get_settings()
        token = auth_module._create_token(
            {"sub": "u1", "role": "operator", "tenant_id": "t1", "ver": 3},
            timedelta(minutes=5), "access",
        )
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
        self.assertEqual(payload["type"], "access")
        self.assertTrue(payload.get("jti"))
        self.assertEqual(payload["ver"], 3)

    def test_refresh_token_rejected_as_access_token(self):
        refresh = auth_module._create_token(
            {"sub": "u1", "role": "operator", "tenant_id": "t1", "ver": 0},
            timedelta(days=1), "refresh",
        )
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(get_current_user(_creds(refresh)))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_invalid_token_and_invalid_uuid_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(get_current_user(_creds("not-a-jwt")))
        self.assertEqual(ctx.exception.status_code, 401)

        bad_sub = auth_module._create_token(
            {"sub": "not-a-uuid", "role": "operator", "tenant_id": "t1", "ver": 0},
            timedelta(minutes=5), "access",
        )
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(get_current_user(_creds(bad_sub)))
        self.assertEqual(ctx.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
