"""v4 稳定性加固单测：熔断器 / 预算预扣并发安全 / 限流桶有界 / JSON 日志字段化。

纯标准库部分（熔断器、预算、限流）必跑；JSON 日志测试依赖 pydantic-settings，缺依赖自动跳过。
"""
import asyncio
import json
import logging
import os
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("DB_USER", "ci")
os.environ.setdefault("DB_PASSWORD", "ci")
os.environ.setdefault("DEEPSEEK_API_KEY", "ci")
os.environ.setdefault("JWT_SECRET_KEY", "ci-test-secret")

from backend.core.circuit_breaker import (  # noqa: E402
    CircuitBreaker,
    CircuitState,
    circuit_breakers_snapshot,
    get_circuit_breaker,
    reset_circuit_breakers,
)
from backend.core.concurrency import RateLimiter  # noqa: E402
from backend.core.cost_guard import DailyTokenBudget  # noqa: E402


class TestCircuitBreaker(unittest.TestCase):
    def setUp(self):
        reset_circuit_breakers()

    def test_closed_open_half_open_closed(self):
        b = CircuitBreaker("t", failure_threshold=2, recovery_timeout=0.03)
        self.assertTrue(b.allow_request())
        b.record_failure()
        self.assertEqual(b.state, CircuitState.CLOSED)
        b.record_failure()
        self.assertEqual(b.state, CircuitState.OPEN)
        self.assertFalse(b.allow_request(), "OPEN 必须快速拒绝")

        time.sleep(0.04)
        self.assertTrue(b.allow_request(), "恢复窗口后进入 HALF_OPEN 并放行探测")
        self.assertEqual(b.state, CircuitState.HALF_OPEN)
        self.assertFalse(b.allow_request(), "HALF_OPEN 只放行一个探测")
        b.record_success()
        self.assertEqual(b.state, CircuitState.CLOSED)

    def test_half_open_failure_reopens_and_neutral_releases_probe(self):
        b = CircuitBreaker("t2", failure_threshold=1, recovery_timeout=0.02)
        b.record_failure()
        self.assertEqual(b.state, CircuitState.OPEN)
        time.sleep(0.03)
        self.assertTrue(b.allow_request())
        b.record_neutral()                      # 探测被取消/非下游错误 → 归还名额
        self.assertEqual(b.state, CircuitState.HALF_OPEN)
        self.assertTrue(b.allow_request(), "归还后应允许新的探测")
        b.record_failure()
        self.assertEqual(b.state, CircuitState.OPEN)

    def test_registry_and_snapshot(self):
        b1 = get_circuit_breaker("agent:qa")
        b2 = get_circuit_breaker("agent:qa")
        self.assertIs(b1, b2)
        b1.record_failure()
        snap = circuit_breakers_snapshot()
        self.assertTrue(any(s["name"] == "agent:qa" for s in snap))


class TestBudgetReservation(unittest.TestCase):
    def test_reserve_blocks_concurrent_overspend(self):
        budget = DailyTokenBudget(daily_limit=1000)
        results = []
        lock = threading.Lock()

        def worker():
            ok = budget.reserve("t1", 200)
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sum(1 for r in results if r), 5, "1000 额度最多只允许 5 个 200 预扣")
        self.assertEqual(budget.check("t1")[1]["remaining"], 0)

    def test_release_returns_capacity(self):
        budget = DailyTokenBudget(daily_limit=500)
        self.assertTrue(budget.reserve("t1", 400))
        self.assertFalse(budget.reserve("t1", 200))
        budget.release("t1", 400)
        self.assertTrue(budget.reserve("t1", 200))
        budget.record("t1", 600)                # 实际消耗超过额度
        self.assertFalse(budget.reserve("t1", 1))


class TestFileStore(unittest.TestCase):
    def test_save_path_delete_deterministic(self):
        import tempfile
        from backend.core import file_store

        old_root = file_store.upload_root
        with tempfile.TemporaryDirectory() as tmp:
            file_store.upload_root = lambda: tmp  # type: ignore[assignment]
            try:
                path = file_store.save_upload("opreport", "r1", b"%PDF-data", ".pdf")
                self.assertTrue(os.path.exists(path))
                self.assertEqual(file_store.path_for("opreport", "r1", ".pdf"), path)
                file_store.delete_upload("opreport", "r1", ".pdf")
                self.assertFalse(os.path.exists(path))
            finally:
                file_store.upload_root = old_root  # type: ignore[assignment]


class TestRateLimiterBounded(unittest.TestCase):
    def test_bucket_map_is_bounded(self):
        rl = RateLimiter(capacity=2, refill_per_sec=0.0, scope="ut", max_buckets=5, idle_ttl=60.0)
        for i in range(40):
            rl.try_acquire(f"user-{i}")
        self.assertLessEqual(rl.snapshot()["keys"], 5, "限流桶数量必须有上界")

    def test_stale_full_buckets_evicted(self):
        rl = RateLimiter(capacity=2, refill_per_sec=0.0, scope="ut", max_buckets=100, idle_ttl=0.01)
        rl.try_acquire("a")
        time.sleep(0.02)
        b = rl._buckets["a"]
        b.tokens = b.capacity                   # 已自然补满（等价新桶）
        rl._last_sweep = -1e6
        with rl._lock:
            rl._evict_locked(time.monotonic())
        self.assertNotIn("a", rl._buckets)


LOGGER_IMPORT_ERROR = None
try:
    from backend.core.logger import _JsonFormatter, _Logger
except Exception as exc:
    LOGGER_IMPORT_ERROR = exc
    HAS_LOGGER = False
else:
    HAS_LOGGER = True


@unittest.skipUnless(HAS_LOGGER, f"logger deps not installed: {LOGGER_IMPORT_ERROR}")
class TestJsonLogging(unittest.TestCase):
    def _make_record(self):
        rec = logging.LogRecord("demo", logging.INFO, __file__, 1, "qa.done | agent='qa'", (), None)
        rec.event = "qa.done"
        rec.fields = {"agent_type": "qa", "confidence": 0.91, "trace_id": "tid-1"}
        rec.trace_id = "tid-1"
        return rec

    def test_json_formatter_emits_structured_fields(self):
        out = json.loads(_JsonFormatter().format(self._make_record()))
        self.assertEqual(out["event"], "qa.done")
        self.assertEqual(out["agent_type"], "qa")
        self.assertAlmostEqual(out["confidence"], 0.91)
        self.assertEqual(out["trace_id"], "tid-1")

    def test_logger_passes_fields_via_extra(self):
        captured = []

        class Handler(logging.Handler):
            def emit(self, record):
                captured.append(record)

        std = logging.getLogger("test.v4.logger")
        std.setLevel(logging.INFO)
        h = Handler()
        std.addHandler(h)
        try:
            log = _Logger("test.v4.logger")
            log.info("unit.event", user_id="u1", count=3)
        finally:
            std.removeHandler(h)

        self.assertEqual(len(captured), 1)
        rec = captured[0]
        self.assertEqual(rec.event, "unit.event")
        self.assertEqual(rec.fields["user_id"], "u1")
        self.assertEqual(rec.fields["count"], 3)


if __name__ == "__main__":
    unittest.main()
