# backend/core/cost_guard.py
# LLM 成本治理：按租户的每日 token 预算（0 = 不限制）
#
# 设计：
#   · LLMObserver 每收到一次 LLM 调用的 usage，就 record(tenant, tokens) 记账
#   · orchestrator / 对话入口 在开始前 check(tenant)：额度用完 → 快速拒绝，不再烧钱
#   · 进程内字典（单机）；多实例部署时把 _usage 换成 Redis INCRBY（接口不变）
#
# 离线自测：python backend/core/cost_guard.py

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Dict, Optional, Tuple

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


class DailyTokenBudget:
    """按 (tenant, 日期) 记账的每日 token 预算。

    并发安全：check+record 是 TOCTOU 的（多个并发请求可同时通过检查后一起超支）。
    因此增加「预扣（reserve）→ 完成后释放（release）」：
        reserve(tenant, estimate) 在锁内同时检查 used+reserved+estimate，
        请求结束（成功或失败）后 release；实际 token 由 LLMObserver.record 记账。
    """

    def __init__(self, daily_limit: int = 0):
        self.daily_limit = max(0, int(daily_limit))     # 0 = 不限制
        self._usage: Dict[Tuple[str, str], int] = {}      # 已记账的实际 token
        self._reserved: Dict[Tuple[str, str], int] = {}   # 进行中请求的预扣额度
        self._lock = threading.Lock()

    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    @staticmethod
    def _key(tenant_id: str) -> Tuple[str, str]:
        return (tenant_id or "tenant_default", DailyTokenBudget._today())

    def check(self, tenant_id: str) -> Tuple[bool, dict]:
        """返回 (是否还有额度, 用量快照)。剩余额度已扣除进行中的预扣。"""
        key = self._key(tenant_id)
        with self._lock:
            used = self._usage.get(key, 0)
            reserved = self._reserved.get(key, 0)
        if self.daily_limit <= 0:
            return True, {"limit": 0, "used": used, "reserved": reserved, "remaining": None}
        remaining = max(0, self.daily_limit - used - reserved)
        return remaining > 0, {
            "limit": self.daily_limit, "used": used, "reserved": reserved, "remaining": remaining,
        }

    def reserve(self, tenant_id: str, estimated_tokens: int) -> bool:
        """原子预扣：额度足够则占用 estimated_tokens 并返回 True，否则 False。0 限制时直接放行。"""
        amount = max(0, int(estimated_tokens or 0))
        if self.daily_limit <= 0 or amount == 0:
            return True
        key = self._key(tenant_id)
        with self._lock:
            used = self._usage.get(key, 0)
            reserved = self._reserved.get(key, 0)
            if used + reserved + amount > self.daily_limit:
                return False
            self._reserved[key] = reserved + amount
            return True

    def release(self, tenant_id: str, reserved_tokens: int) -> None:
        """归还预扣（请求结束/失败时调用）。"""
        amount = max(0, int(reserved_tokens or 0))
        if amount == 0:
            return
        key = self._key(tenant_id)
        with self._lock:
            current = self._reserved.get(key, 0)
            remaining = current - amount
            if remaining > 0:
                self._reserved[key] = remaining
            else:
                self._reserved.pop(key, None)

    def record(self, tenant_id: str, tokens: int) -> None:
        if tokens <= 0:
            return
        key = self._key(tenant_id)
        with self._lock:
            self._usage[key] = self._usage.get(key, 0) + int(tokens)

    def snapshot(self, tenant_id: Optional[str] = None) -> dict:
        today = self._today()
        with self._lock:
            usage = {t: u for (t, d), u in self._usage.items() if d == today}
            reserved = {t: r for (t, d), r in self._reserved.items() if d == today}
        if tenant_id is not None:
            usage = {k: v for k, v in usage.items() if k == tenant_id}
            reserved = {k: v for k, v in reserved.items() if k == tenant_id}
        return {"daily_limit": self.daily_limit, "usage": usage, "reserved": reserved}

    def reset(self) -> None:
        with self._lock:
            self._usage.clear()
            self._reserved.clear()


_budget: Optional[DailyTokenBudget] = None
_budget_lock = threading.Lock()


def get_token_budget() -> DailyTokenBudget:
    """全局预算器单例（读取 settings.llm_daily_token_budget；读不到默认 0=不限制）。"""
    global _budget
    if _budget is None:
        with _budget_lock:
            if _budget is None:
                limit = 0
                try:
                    from backend.config import get_settings
                    limit = int(getattr(get_settings(), "llm_daily_token_budget", 0) or 0)
                except Exception:
                    pass
                _budget = DailyTokenBudget(daily_limit=limit)
    return _budget


def reset_token_budget(daily_limit: int) -> None:
    """测试用：重建预算器并设定额度。"""
    global _budget
    _budget = DailyTokenBudget(daily_limit=daily_limit)


if __name__ == "__main__":
    # 离线自测
    b = DailyTokenBudget(daily_limit=1000)
    ok, snap = b.check("t1")
    assert ok is True and snap["remaining"] == 1000
    b.record("t1", 600)
    ok, snap = b.check("t1")
    assert ok is True and snap["used"] == 600 and snap["remaining"] == 400
    b.record("t1", 500)
    ok, snap = b.check("t1")
    assert ok is False and snap["remaining"] == 0
    ok2, _ = b.check("t2")
    assert ok2 is True, "预算按租户隔离，t1 用完不影响 t2"
    unlimited = DailyTokenBudget(daily_limit=0)
    unlimited.record("t1", 10 ** 9)
    assert unlimited.check("t1")[0] is True, "0 = 不限制"

    # 预扣（防并发 TOCTOU）：额度 1000，并发两次各预扣 600 → 第二次拒绝
    r = DailyTokenBudget(daily_limit=1000)
    assert r.reserve("t1", 600) is True
    assert r.reserve("t1", 600) is False, "预扣后剩余 400，不能再预扣 600"
    assert r.check("t1")[1]["remaining"] == 400
    r.release("t1", 600)
    assert r.check("t1")[1]["remaining"] == 1000
    assert r.reserve("t1", 600) is True and r.reserve("t1", 400) is True
    assert r.reserve("t1", 1) is False
    print("✅ cost_guard 离线自测通过")
