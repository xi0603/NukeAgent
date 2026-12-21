"""LLM 成本治理单元测试"""
import sys
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core.cost_guard import DailyTokenBudget  # noqa: E402


class TestDailyTokenBudget(unittest.TestCase):
    def test_under_limit(self):
        b = DailyTokenBudget(daily_limit=1000)
        ok, snap = b.check("t1")
        self.assertTrue(ok)
        self.assertEqual(snap["remaining"], 1000)
        b.record("t1", 400)
        ok, snap = b.check("t1")
        self.assertTrue(ok)
        self.assertEqual(snap["used"], 400)
        self.assertEqual(snap["remaining"], 600)

    def test_exhausted(self):
        b = DailyTokenBudget(daily_limit=100)
        b.record("t1", 100)
        ok, snap = b.check("t1")
        self.assertFalse(ok)
        self.assertEqual(snap["remaining"], 0)

    def test_tenant_isolation(self):
        b = DailyTokenBudget(daily_limit=100)
        b.record("t1", 100)
        self.assertFalse(b.check("t1")[0])
        self.assertTrue(b.check("t2")[0])

    def test_zero_means_unlimited(self):
        b = DailyTokenBudget(daily_limit=0)
        b.record("t1", 10 ** 9)
        self.assertTrue(b.check("t1")[0])

    def test_ignore_non_positive_record(self):
        b = DailyTokenBudget(daily_limit=10)
        b.record("t1", 0)
        b.record("t1", -5)
        ok, snap = b.check("t1")
        self.assertTrue(ok)
        self.assertEqual(snap["used"], 0)


if __name__ == "__main__":
    unittest.main()
