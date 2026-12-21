"""分布式状态回退路径测试（无 Redis 环境 → 自动走本地实现）"""
import os
import sys
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core.distributed import (  # noqa: E402
    check_rate_limit,
    concurrency_slot,
    get_redis_client,
    reset_redis_client,
)


class TestDistributedFallback(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        os.environ.pop("REDIS_URL", None)
        reset_redis_client()

    async def asyncTearDown(self):
        os.environ.pop("REDIS_URL", None)
        reset_redis_client()

    async def test_no_redis_url_returns_none(self):
        self.assertIsNone(await get_redis_client())

    async def test_rate_limit_falls_back_to_local(self):
        ok, wait = await check_rate_limit("ut:fallback:user")
        self.assertTrue(ok)
        self.assertEqual(wait, 0.0)

    async def test_concurrency_slot_falls_back_to_local(self):
        async with concurrency_slot("qa", ("llm", "milvus"), timeout=1.0):
            pass  # 正常进出

    async def test_concurrency_slot_body_exception_propagates(self):
        """回退路径绝不能吞掉业务异常，也不能重复 yield。"""
        with self.assertRaises(ValueError):
            async with concurrency_slot("qa", ("llm", "milvus"), timeout=1.0):
                raise ValueError("body error")

    async def test_bogus_redis_url_gracefully_falls_back(self):
        os.environ["REDIS_URL"] = "redis://127.0.0.1:6399/0"
        reset_redis_client()
        # 本环境没装 redis 库 / 连不上 → 必须返回 None 而不是抛异常
        self.assertIsNone(await get_redis_client())


if __name__ == "__main__":
    unittest.main()
