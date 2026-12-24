# backend/core/concurrency.py
# 高并发治理三件套：
#   ① 两级并发闸门（舱壁隔离）—— 并发满了快速失败，不让请求无限堆积拖垮系统
#   ② 令牌桶限流（Rate Limiter）—— 按用户 / 接口限流，防刷防 LLM 费用失控
#   ③ TTL 缓存 + 单飞（SingleFlight）—— 热点查询缓存 + 同 key 并发只算一次
#
# 全部零第三方依赖（asyncio + threading + time），可离线自测：
#   python backend/core/concurrency.py

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Dict, Optional, Tuple

# 脚本直接运行时把项目根目录加进 sys.path（与项目其它文件同一套路）
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from backend.core.exceptions import ConcurrencyLimitError, RateLimitExceeded
from backend.core.observability import (
    CACHE_REQUESTS_TOTAL,
    CONCURRENCY_ACTIVE,
    CONCURRENCY_REJECTED_TOTAL,
    RATE_LIMITED_TOTAL,
)


# ══════════════════════════════════════════════════════════════
# 并发配置：两级舱壁的限额
# ══════════════════════════════════════════════════════════════
# Agent 层：防止某一个 Agent 被慢请求打满，连累其它 Agent
AGENT_LIMITS: Dict[str, int] = {
    "qa": 8,            # 问答：交互式，给最多并发
    "safety_exam": 2,   # 安全月考：批改任务重，并发压低保护 LLM
    "opreport": 2,      # 运行报告：六维评分很吃 token
    "critic": 3,        # 质疑评审：对上游结果做第二轮深度核查
    "summary": 4,       # 结果汇总：轻量汇总
    "default": 4,
}

# 依赖层：所有 Agent 共享的全局配额（防「四个 Agent 加起来打爆共享依赖」）
DEPENDENCY_LIMITS: Dict[str, int] = {
    "llm": 12,          # DeepSeek 全局并发上限
    "milvus": 8,        # 向量库
    "db": 20,           # PostgreSQL 连接池（与 pool 10+20 对齐）
    "web_search": 4,
}

# 每个 Agent 用过哪些共享依赖（拿闸门时按这个顺序申请）
AGENT_DEPENDENCIES: Dict[str, Tuple[str, ...]] = {
    "qa": ("llm", "milvus"),
    "safety_exam": ("llm", "db"),
    "opreport": ("llm", "db"),
    "critic": ("llm",),
    "summary": ("llm",),
}

# 等不到闸门时的默认超时（秒）——超时快速失败，而不是无限排队
ACQUIRE_TIMEOUT_SECONDS = 2.0


# ══════════════════════════════════════════════════════════════
# ① 两级并发闸门
# ══════════════════════════════════════════════════════════════
class Gate:
    """单个闸门：一个 asyncio.Semaphore + 活跃/等待计数 + 指标。"""

    def __init__(self, level: str, name: str, limit: int):
        self.level = level      # "agent" / "dependency"
        self.name = name
        self.limit = limit
        self._sem: Optional[asyncio.Semaphore] = None   # 首次 async 使用时才创建（绑定当前事件循环）
        self._active = 0
        self._waiting = 0
        self._lock = threading.Lock()

    def _ensure_sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.limit)
        return self._sem

    async def acquire(self, timeout: float) -> None:
        """申请一个名额；等超时就抛 ConcurrencyLimitError（快速失败）。"""
        sem = self._ensure_sem()
        with self._lock:
            self._waiting += 1
        try:
            await asyncio.wait_for(sem.acquire(), timeout=timeout)
        except asyncio.TimeoutError:
            CONCURRENCY_REJECTED_TOTAL.inc({"level": self.level, "name": self.name})
            raise ConcurrencyLimitError(
                f"并发闸门已满: {self.level}:{self.name} (limit={self.limit})",
                agent_type=self.name,
            )
        finally:
            with self._lock:
                self._waiting -= 1

        with self._lock:
            self._active += 1
            active = self._active
        CONCURRENCY_ACTIVE.set({"level": self.level, "name": self.name}, float(active))

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            active = self._active
        CONCURRENCY_ACTIVE.set({"level": self.level, "name": self.name}, float(active))
        if self._sem is not None:
            self._sem.release()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "level": self.level,
                "name": self.name,
                "limit": self.limit,
                "active": self._active,
                "waiting": self._waiting,
                "available": max(0, self.limit - self._active),
            }


class ConcurrencyGuard:
    """两级闸门：先拿依赖层（共享配额），再拿 Agent 层（防连坐）——释放时逆序归还。"""

    def __init__(
        self,
        agent_limits: Optional[Dict[str, int]] = None,
        dependency_limits: Optional[Dict[str, int]] = None,
        acquire_timeout: float = ACQUIRE_TIMEOUT_SECONDS,
    ):
        self._agent_limits = dict(agent_limits if agent_limits is not None else AGENT_LIMITS)
        self._dependency_limits = dict(
            dependency_limits if dependency_limits is not None else DEPENDENCY_LIMITS
        )
        self._acquire_timeout = acquire_timeout
        self._gates: Dict[Tuple[str, str], Gate] = {}
        self._lock = threading.RLock()

    def _get_gate(self, level: str, name: str, limit: int) -> Gate:
        key = (level, name)
        with self._lock:
            gate = self._gates.get(key)
            if gate is None:
                gate = Gate(level=level, name=name, limit=max(1, int(limit)))
                self._gates[key] = gate
            return gate

    def _agent_gate(self, agent: str) -> Gate:
        limit = self._agent_limits.get(agent, self._agent_limits.get("default", 4))
        return self._get_gate("agent", agent, limit)

    def _dependency_gate(self, dep: str) -> Gate:
        limit = self._dependency_limits.get(dep, 10)
        return self._get_gate("dependency", dep, limit)

    @asynccontextmanager
    async def acquire(
        self,
        agent: str,
        dependencies: Optional[Tuple[str, ...]] = None,
        timeout: Optional[float] = None,
    ) -> AsyncIterator[None]:
        """
        并发保护的上下文管理器：
            async with guard.acquire("qa"):     # 自动按 AGENT_DEPENDENCIES 拿依赖闸门
                await run_agent(...)
        任一层拿不到名额 → 抛 ConcurrencyLimitError（已拿到的闸门自动归还）。
        """
        deps = tuple(dependencies) if dependencies is not None else AGENT_DEPENDENCIES.get(agent, ())
        wait_seconds = self._acquire_timeout if timeout is None else timeout

        acquired: list = []   # 已拿到的 Gate（按申请顺序）
        try:
            for dep in deps:
                gate = self._dependency_gate(dep)
                await gate.acquire(wait_seconds)
                acquired.append(gate)
            agent_gate = self._agent_gate(agent)
            await agent_gate.acquire(wait_seconds)
            acquired.append(agent_gate)
            yield
        finally:
            for gate in reversed(acquired):
                gate.release()

    def snapshot(self) -> list:
        with self._lock:
            return [g.snapshot() for g in self._gates.values()]


_guard: Optional[ConcurrencyGuard] = None
_guard_lock = threading.Lock()


def get_concurrency_guard() -> ConcurrencyGuard:
    """全局并发闸门单例（超时可从 settings.concurrency_acquire_timeout 配置）。"""
    global _guard
    if _guard is None:
        with _guard_lock:
            if _guard is None:
                timeout = ACQUIRE_TIMEOUT_SECONDS
                try:
                    from backend.config import get_settings
                    timeout = float(getattr(get_settings(), "concurrency_acquire_timeout", timeout) or timeout)
                except Exception:
                    pass
                _guard = ConcurrencyGuard(acquire_timeout=timeout)
    return _guard


def reset_concurrency_guard(agent_limits=None, dependency_limits=None, timeout=None) -> None:
    """测试用：重建设置新限额的全局单例。"""
    global _guard
    _guard = ConcurrencyGuard(
        agent_limits=agent_limits,
        dependency_limits=dependency_limits,
        acquire_timeout=timeout if timeout is not None else ACQUIRE_TIMEOUT_SECONDS,
    )


def concurrency_snapshot() -> dict:
    """给 /observability/overview 用：当前所有闸门的占用快照。"""
    return {"gates": get_concurrency_guard().snapshot()}


# ══════════════════════════════════════════════════════════════
# ② 令牌桶限流（按 key）
# ══════════════════════════════════════════════════════════════
class _Bucket:
    __slots__ = ("capacity", "refill_per_sec", "tokens", "last_ts")

    def __init__(self, capacity: int, refill_per_sec: float):
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)
        self.tokens = float(capacity)
        self.last_ts = time.monotonic()

    def try_take(self, cost: float = 1.0) -> Tuple[bool, float]:
        """尝试取走 cost 个令牌。返回 (是否成功, 若失败需等待秒数)。"""
        now = time.monotonic()
        elapsed = now - self.last_ts
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)
            self.last_ts = now
        if self.tokens >= cost:
            self.tokens -= cost
            return True, 0.0
        deficit = cost - self.tokens
        wait = deficit / self.refill_per_sec if self.refill_per_sec > 0 else float("inf")
        return False, wait


class RateLimiter:
    """
    按 key（用户 / 租户 / 接口）限流的令牌桶限流器。
    默认：容量 30（可瞬时突发 30 次），之后每秒补 0.5 个 → 长期 30 次/分钟。
    内存有界：桶数量超过 max_buckets 或每 60s 触发一次淘汰——
        优先删除空闲超过 idle_ttl 且已自然补满的桶；仍超限时按最久未活跃淘汰。
    """

    def __init__(
        self,
        capacity: int = 30,
        refill_per_sec: float = 0.5,
        scope: str = "default",
        max_buckets: int = 10000,
        idle_ttl: float = 3600.0,
    ):
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec
        self.scope = scope
        self.max_buckets = max(1, int(max_buckets))
        self.idle_ttl = float(idle_ttl)
        self._buckets: Dict[str, _Bucket] = {}
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()

    def _evict_locked(self, now: float) -> None:
        """调用方需持有 self._lock。有界淘汰：先清长期空闲且已补满的桶，再按最久未活跃兜底。"""
        if len(self._buckets) < self.max_buckets and (now - self._last_sweep) < 60.0:
            return
        self._last_sweep = now
        # 1) 空闲超过 idle_ttl 且令牌已补满（等同于新桶）→ 直接删
        stale = [
            k for k, b in self._buckets.items()
            if (now - b.last_ts) > self.idle_ttl
            and b.tokens >= b.capacity - 1e-6
        ]
        for k in stale:
            self._buckets.pop(k, None)
        # 2) 仍然超过上限 → 按最久未活跃淘汰到 80%
        if len(self._buckets) >= self.max_buckets:
            target = max(1, int(self.max_buckets * 0.8))
            ordered = sorted(self._buckets.items(), key=lambda kv: kv[1].last_ts)
            for k, _ in ordered[: max(0, len(ordered) - target)]:
                self._buckets.pop(k, None)

    def try_acquire(self, key: str, cost: float = 1.0) -> Tuple[bool, float]:
        """尝试放行一个请求。返回 (是否放行, 若被拒需等待秒数)。"""
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                self._evict_locked(time.monotonic())
                bucket = _Bucket(self.capacity, self.refill_per_sec)
                self._buckets[key] = bucket
            ok, wait = bucket.try_take(cost)
        if not ok:
            RATE_LIMITED_TOTAL.inc({"scope": self.scope})
        return ok, wait

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "scope": self.scope,
                "capacity": self.capacity,
                "refill_per_sec": self.refill_per_sec,
                "keys": len(self._buckets),
                "max_buckets": self.max_buckets,
            }


_rate_limiter: Optional[RateLimiter] = None
_rate_limiter_lock = threading.Lock()


def get_rate_limiter() -> RateLimiter:
    """全局限流器单例（用于对话入口：按用户限流；容量/补充速度可配置）。"""
    global _rate_limiter
    if _rate_limiter is None:
        with _rate_limiter_lock:
            if _rate_limiter is None:
                capacity, refill = 30, 0.5
                try:
                    from backend.config import get_settings
                    settings = get_settings()
                    capacity = int(getattr(settings, "rate_limit_chat_capacity", capacity) or capacity)
                    refill = float(getattr(settings, "rate_limit_chat_refill_per_sec", refill) or refill)
                except Exception:
                    pass
                _rate_limiter = RateLimiter(capacity=capacity, refill_per_sec=refill, scope="chat")
    return _rate_limiter


# ══════════════════════════════════════════════════════════════
# ③ TTL 缓存 + 单飞（SingleFlight）
# ══════════════════════════════════════════════════════════════
class TTLCache:
    """
    线程安全的小型 LRU + TTL 缓存。
    用于：检索结果缓存、embedding 缓存等读多写少的热点数据。
    命中/未命中都会写 CACHE_REQUESTS_TOTAL 指标。
    """

    def __init__(self, maxsize: int = 512, ttl: float = 300.0, name: str = "cache"):
        self._data: "OrderedDict[Any, Tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self._maxsize = maxsize
        self._ttl = ttl
        self._name = name
        self._hits = 0
        self._misses = 0

    def get(self, key: Any) -> Any:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                self._misses += 1
                hit = False
                value = None
            else:
                expires_at, value = item
                if now >= expires_at:
                    del self._data[key]
                    self._misses += 1
                    hit = False
                    value = None
                else:
                    self._data.move_to_end(key)
                    self._hits += 1
                    hit = True
        CACHE_REQUESTS_TOTAL.inc({"name": self._name, "result": "hit" if hit else "miss"})
        return value

    def set(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        expires_at = time.monotonic() + (self._ttl if ttl is None else ttl)
        with self._lock:
            self._data[key] = (expires_at, value)
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> dict:
        with self._lock:
            return {
                "name": self._name,
                "size": len(self._data),
                "maxsize": self._maxsize,
                "ttl": self._ttl,
                "hits": self._hits,
                "misses": self._misses,
            }


# 项目级检索缓存：tenant/course/query/参数 → (docs, confidence)
retrieval_cache = TTLCache(maxsize=256, ttl=300.0, name="retrieval")


class SingleFlight:
    """
    并发请求合并（单飞）：同一 key 的并发调用只执行一次，其余协程等待同一结果。
    场景：热点问题同时被 100 个人问 → 只跑一次检索，100 份共享结果。
    """

    def __init__(self):
        self._inflight: Dict[Any, asyncio.Future] = {}

    async def do(self, key: Any, factory: Callable[[], Any]) -> Any:
        loop = asyncio.get_running_loop()
        fut = self._inflight.get(key)
        if fut is not None:
            # 已有在途请求：等待它的结果（shield 防止等待方被取消时误伤共享 Future）
            return await asyncio.shield(fut)

        fut = loop.create_future()
        self._inflight[key] = fut
        try:
            result = await factory()
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        else:
            if not fut.done():
                fut.set_result(result)
            return result
        finally:
            self._inflight.pop(key, None)


class AsyncTTLCache:
    """TTL 缓存 + 单飞组合：并发踩到同一个未命中的 key 时只算一次（防缓存击穿）。"""

    def __init__(self, maxsize: int = 512, ttl: float = 300.0, name: str = "async_cache"):
        self._cache = TTLCache(maxsize=maxsize, ttl=ttl, name=name)
        self._flight = SingleFlight()
        self._name = name

    async def get_or_create(self, key: Any, factory: Callable[[], Any]) -> Any:
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        async def _load():
            again = self._cache.get(key)     # 双检：等锁期间可能已被别人填好
            if again is not None:
                return again
            value = await factory()
            self._cache.set(key, value)
            return value

        return await self._flight.do(key, _load)


# ══════════════════════════════════════════════════════════════
# 离线自测：python backend/core/concurrency.py
# ══════════════════════════════════════════════════════════════
if __name__ == "__main__":
    import logging as _logging
    _logging.basicConfig(level=_logging.INFO, format="%(message)s")

    async def main():
        # ① 两级闸门：agent 限 2 → 3 个并发里 2 个通过、1 个快速失败
        guard = ConcurrencyGuard(
            agent_limits={"demo": 2, "default": 2},
            dependency_limits={"dep": 5},
            acquire_timeout=0.05,
        )
        active_at_peak = 0

        async def work():
            nonlocal active_at_peak
            async with guard.acquire("demo", ("dep",)):
                active_at_peak = max(active_at_peak, guard._agent_gate("demo").snapshot()["active"])
                await asyncio.sleep(0.15)
                return "ok"

        results = await asyncio.gather(*[work() for _ in range(3)], return_exceptions=True)
        ok = sum(1 for r in results if r == "ok")
        errs = [r for r in results if isinstance(r, ConcurrencyLimitError)]
        assert ok == 2 and len(errs) == 1, results
        assert active_at_peak == 2, active_at_peak
        snap = guard.snapshot()
        assert all(g["active"] == 0 for g in snap), snap
        print(f"① 两级并发闸门正常：通过 {ok} / 拒绝 {len(errs)}，峰值占用 {active_at_peak}，释放后 active=0")

        # ② 令牌桶限流：容量 2 → 前两次放行，第三次拒绝
        rl = RateLimiter(capacity=2, refill_per_sec=0.01, scope="selftest")
        assert rl.try_acquire("u1")[0] is True
        assert rl.try_acquire("u1")[0] is True
        allowed, wait = rl.try_acquire("u1")
        assert allowed is False and wait > 0, (allowed, wait)
        assert rl.try_acquire("u2")[0] is True     # 不同 key 互不影响
        print(f"② 令牌桶限流正常：u1 第 3 次被拒（需等 {wait:.1f}s），u2 独立放行")

        # ③ TTL 缓存：LRU 淘汰 + 过期
        cache = TTLCache(maxsize=2, ttl=0.05, name="selftest_cache")
        cache.set("a", 1)
        assert cache.get("a") == 1
        cache.set("b", 2)
        cache.set("c", 3)                           # 淘汰最久未用的 a
        assert cache.get("a") is None
        assert cache.get("b") == 2
        time.sleep(0.06)
        assert cache.get("b") is None               # 过期
        print("③ TTL 缓存正常：LRU 淘汰 + TTL 过期")

        # ④ SingleFlight：5 个并发同 key → factory 只执行 1 次
        sf = SingleFlight()
        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            await asyncio.sleep(0.05)
            return 42

        res = await asyncio.gather(*[sf.do("hot-key", factory) for _ in range(5)])
        assert res == [42] * 5 and calls["n"] == 1, (res, calls)
        print(f"④ SingleFlight 正常：5 个并发请求 → factory 执行 {calls['n']} 次")

        # ⑤ AsyncTTLCache：并发未命中只算一次，之后命中缓存
        ac = AsyncTTLCache(maxsize=8, ttl=1.0, name="selftest_async_cache")
        calls2 = {"n": 0}

        async def make():
            calls2["n"] += 1
            await asyncio.sleep(0.03)
            return "hot-value"

        got = await asyncio.gather(*[ac.get_or_create("k", make) for _ in range(3)])
        assert got == ["hot-value"] * 3 and calls2["n"] == 1, (got, calls2)
        assert await ac.get_or_create("k", make) == "hot-value"
        assert calls2["n"] == 1
        print("⑤ AsyncTTLCache 正常：并发未命中只算 1 次，二次命中缓存")

        # ⑥ 指标有数据
        from backend.core.observability import render_prometheus
        text = render_prometheus()
        assert "nuke_concurrency_rejected_total" in text
        assert "nuke_rate_limited_total" in text
        assert "nuke_cache_requests_total" in text
        print("⑥ 指标已记录到 Prometheus 注册表")
        print("\n✅ concurrency 离线自测全部通过")

    asyncio.run(main())
