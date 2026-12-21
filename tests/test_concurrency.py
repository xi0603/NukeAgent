"""高并发治理单元测试（stdlib unittest，可离线跑）"""
import asyncio
import sys
import time
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core.concurrency import (  # noqa: E402
    AsyncTTLCache,
    ConcurrencyGuard,
    RateLimiter,
    SingleFlight,
    TTLCache,
)
from backend.core.exceptions import ConcurrencyLimitError  # noqa: E402


class TestConcurrencyGuard(unittest.IsolatedAsyncioTestCase):
    async def test_agent_limit_rejects_over_limit(self):
        guard = ConcurrencyGuard(
            agent_limits={"demo": 2, "default": 2},
            dependency_limits={"dep": 5},
            acquire_timeout=0.05,
        )

        async def work():
            async with guard.acquire("demo", ("dep",)):
                await asyncio.sleep(0.12)
                return "ok"

        results = await asyncio.gather(*[work() for _ in range(3)], return_exceptions=True)
        ok = sum(1 for r in results if r == "ok")
        rejected = sum(1 for r in results if isinstance(r, ConcurrencyLimitError))
        self.assertEqual(ok, 2)
        self.assertEqual(rejected, 1)
        # 释放后所有闸门归零
        for g in guard.snapshot():
            self.assertEqual(g["active"], 0)

    async def test_dependency_limit_is_global(self):
        guard = ConcurrencyGuard(
            agent_limits={"a": 10, "b": 10},
            dependency_limits={"llm": 1},
            acquire_timeout=0.05,
        )

        async def work(agent):
            async with guard.acquire(agent, ("llm",)):
                await asyncio.sleep(0.1)
                return agent

        results = await asyncio.gather(work("a"), work("b"), return_exceptions=True)
        self.assertEqual(sum(1 for r in results if isinstance(r, ConcurrencyLimitError)), 1)

    async def test_release_on_exception(self):
        guard = ConcurrencyGuard(
            agent_limits={"demo": 1, "default": 1}, dependency_limits={}, acquire_timeout=0.05
        )
        with self.assertRaises(RuntimeError):
            async with guard.acquire("demo", ()):
                raise RuntimeError("boom")
        self.assertEqual(guard._agent_gate("demo").snapshot()["active"], 0)


class TestRateLimiter(unittest.TestCase):
    def test_bucket_capacity_and_isolation(self):
        rl = RateLimiter(capacity=2, refill_per_sec=0.01, scope="ut")
        self.assertTrue(rl.try_acquire("u1")[0])
        self.assertTrue(rl.try_acquire("u1")[0])
        allowed, wait = rl.try_acquire("u1")
        self.assertFalse(allowed)
        self.assertGreater(wait, 0)
        # 不同 key 互不影响
        self.assertTrue(rl.try_acquire("u2")[0])

    def test_refill(self):
        rl = RateLimiter(capacity=1, refill_per_sec=100.0, scope="ut")
        self.assertTrue(rl.try_acquire("u")[0])
        self.assertFalse(rl.try_acquire("u")[0])
        time.sleep(0.02)  # 补到 >1 个
        self.assertTrue(rl.try_acquire("u")[0])


class TestTTLCache(unittest.TestCase):
    def test_lru_eviction(self):
        cache = TTLCache(maxsize=2, ttl=60, name="ut")
        cache.set("a", 1)
        cache.set("b", 2)
        cache.get("a")            # a 变最近使用 → 被淘汰的是 b
        cache.set("c", 3)
        self.assertEqual(cache.get("a"), 1)
        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("c"), 3)

    def test_ttl_expiry(self):
        cache = TTLCache(maxsize=8, ttl=0.05, name="ut")
        cache.set("k", "v")
        self.assertEqual(cache.get("k"), "v")
        time.sleep(0.06)
        self.assertIsNone(cache.get("k"))


class TestSingleFlight(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_same_key_runs_once(self):
        sf = SingleFlight()
        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            await asyncio.sleep(0.05)
            return 42

        results = await asyncio.gather(*[sf.do("hot", factory) for _ in range(5)])
        self.assertEqual(results, [42] * 5)
        self.assertEqual(calls["n"], 1)

    async def test_async_ttl_cache(self):
        cache = AsyncTTLCache(maxsize=8, ttl=1.0, name="ut")
        calls = {"n": 0}

        async def make():
            calls["n"] += 1
            await asyncio.sleep(0.03)
            return "v"

        got = await asyncio.gather(*[cache.get_or_create("k", make) for _ in range(3)])
        self.assertEqual(got, ["v"] * 3)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(await cache.get_or_create("k", make), "v")
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
