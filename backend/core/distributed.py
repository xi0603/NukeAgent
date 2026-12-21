# backend/core/distributed.py
# 多实例部署的共享状态（可选）：Redis 版令牌桶限流 + 租约式并发闸门
#
#   · 配置 REDIS_URL=redis://localhost:6380/0 即启用；留空 / redis 不可用 → 自动回退本地实现
#   · 令牌桶：Lua 脚本在 Redis 端原子执行（多 worker 共享同一份配额）
#   · 并发闸门：ZSET 租约（每个持有点记一条带过期时间的记录，进程崩溃自动过期）
#   · 依赖 redis（异步客户端）：pip install redis
#
# 调用方统一用这两个入口（自动选 Redis/本地）：
#     ok, wait = await check_rate_limit(f"chat:{user_id}")
#     async with concurrency_slot("qa"):
#         ...
#
# 离线自测（无 Redis 时验证回退逻辑）：python backend/core/distributed.py

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional, Tuple

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from backend.core.exceptions import ConcurrencyLimitError
from backend.core.observability import (
    CONCURRENCY_ACTIVE,
    CONCURRENCY_REJECTED_TOTAL,
    RATE_LIMITED_TOTAL,
)

# ══════════════════════════════════════════════════════════════
# Lua 脚本（原子）
# ══════════════════════════════════════════════════════════════
# 令牌桶：KEYS[1] bucket；ARGV: capacity, refill_per_sec, cost, ttl_sec
# 时间统一用 Redis 服务器 TIME（多实例时钟漂移不会导致配额算错）
# 返回 {allowed, tokens_remaining}
_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then tokens = capacity end
if ts == nil then ts = now end
local elapsed = math.max(0, now - ts) / 1000.0
tokens = math.min(capacity, tokens + elapsed * refill)
local allowed = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, ttl)
return {allowed, tokens}
"""

# 租约式并发闸门：
# KEYS[1] gate；ARGV: limit, lease_ms, ticket
# 时间统一用 Redis 服务器 TIME（客户端时钟漂移不会误清他人租约）
# 返回 1 = 拿到名额；0 = 已满
_GATE_ACQUIRE_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local lease = tonumber(ARGV[2])
local ticket = ARGV[3]
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - lease)
local n = redis.call('ZCARD', key)
if n >= limit then
  return 0
end
redis.call('ZADD', key, now, ticket)
redis.call('PEXPIRE', key, lease * 2)
return 1
"""


# ══════════════════════════════════════════════════════════════
# Redis 连接（惰性、失败回退）
# ══════════════════════════════════════════════════════════════
_redis_client: Any = None
_redis_url_seen: Optional[str] = None
_redis_disabled_until: float = 0.0            # Redis 故障后的冷却截止时间（monotonic），期间直接走本地
REDIS_RETRY_BACKOFF_SECONDS = 30.0            # 连接失败后 30 秒内不再重试 ping（避免每个请求都卡一次）


def _configured_redis_url() -> str:
    try:
        from backend.config import get_settings
        url = getattr(get_settings(), "redis_url", "") or ""
    except Exception:
        url = ""
    return url or os.environ.get("REDIS_URL", "")


async def get_redis_client():
    """返回可用的异步 Redis 客户端；未配置 / 没装 redis / ping 失败 → None（自动回退本地）。

    故障退避：连接失败后冷却 REDIS_RETRY_BACKOFF_SECONDS 秒，期间直接返回 None，
    不再每个请求都重新 ping（否则 Redis 宕机时所有接口都被拖慢）。
    """
    global _redis_client, _redis_url_seen, _redis_disabled_until
    url = _configured_redis_url()
    if not url:
        return None
    if _redis_client is not None and _redis_url_seen == url:
        return _redis_client
    now = time.monotonic()
    if now < _redis_disabled_until:
        return None
    try:
        from redis.asyncio import Redis  # type: ignore

        client = Redis.from_url(url, encoding="utf-8", decode_responses=True)
        await client.ping()
        _redis_client = client
        _redis_url_seen = url
        _redis_disabled_until = 0.0
        return client
    except Exception as e:
        _redis_client = None
        _redis_disabled_until = time.monotonic() + REDIS_RETRY_BACKOFF_SECONDS
        try:
            from backend.core.logger import get_logger
            get_logger(__name__).warning(
                "redis.connect_failed", error=str(e),
                backoff_seconds=REDIS_RETRY_BACKOFF_SECONDS,
            )
        except Exception:
            pass
        return None


def reset_redis_client() -> None:
    """测试用：清掉缓存的 Redis 客户端与故障冷却状态。"""
    global _redis_client, _redis_url_seen, _redis_disabled_until
    _redis_client = None
    _redis_url_seen = None
    _redis_disabled_until = 0.0


# ══════════════════════════════════════════════════════════════
# Redis 令牌桶限流
# ══════════════════════════════════════════════════════════════
class RedisRateLimiter:
    def __init__(self, client, capacity: int = 30, refill_per_sec: float = 0.5,
                 scope: str = "chat", prefix: str = "nuke:rl"):
        self.client = client
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec
        self.scope = scope
        self.prefix = prefix

    async def try_acquire(self, key: str, cost: float = 1.0) -> Tuple[bool, float]:
        bucket_key = f"{self.prefix}:{self.scope}:{key}"
        # 时间由 Lua 内部取 Redis TIME，不再信任客户端时钟
        res = await self.client.eval(
            _TOKEN_BUCKET_LUA, 1, bucket_key,
            self.capacity, self.refill_per_sec, cost, 3600,
        )
        allowed = bool(int(res[0]))
        if allowed:
            return True, 0.0
        RATE_LIMITED_TOTAL.inc({"scope": self.scope})
        remaining = float(res[1])
        deficit = max(0.0, cost - remaining)
        wait = deficit / self.refill_per_sec if self.refill_per_sec > 0 else 1.0
        return False, wait


# ══════════════════════════════════════════════════════════════
# Redis 租约式并发闸门
# ══════════════════════════════════════════════════════════════
class RedisConcurrencyGuard:
    def __init__(
        self,
        client,
        agent_limits: Optional[Dict[str, int]] = None,
        dependency_limits: Optional[Dict[str, int]] = None,
        acquire_timeout: float = 2.0,
        lease_ms: int = 600_000,
        prefix: str = "nuke:gate",
    ):
        from backend.core.concurrency import AGENT_LIMITS, DEPENDENCY_LIMITS, AGENT_DEPENDENCIES

        self.client = client
        self.agent_limits = dict(agent_limits if agent_limits is not None else AGENT_LIMITS)
        self.dependency_limits = dict(
            dependency_limits if dependency_limits is not None else DEPENDENCY_LIMITS)
        self.agent_deps = dict(AGENT_DEPENDENCIES)
        self.acquire_timeout = acquire_timeout
        self.lease_ms = lease_ms
        self.prefix = prefix

    async def _try_acquire_gate(self, level: str, name: str, limit: int) -> Optional[Tuple[str, str]]:
        key = f"{self.prefix}:{level}:{name}"
        ticket = uuid.uuid4().hex
        # 时间由 Lua 内部取 Redis TIME，多机时钟漂移不会误清他人租约
        res = await self.client.eval(
            _GATE_ACQUIRE_LUA, 1, key, int(limit), self.lease_ms, ticket,
        )
        if int(res) == 1:
            return key, ticket
        return None

    @asynccontextmanager
    async def acquire(self, agent: str, dependencies: Optional[Tuple[str, ...]] = None,
                      timeout: Optional[float] = None):
        deps = tuple(dependencies) if dependencies is not None else self.agent_deps.get(agent, ())
        wait_seconds = self.acquire_timeout if timeout is None else timeout
        deadline = time.monotonic() + wait_seconds

        acquired = []
        try:
            tasks = [("dependency", d, self.dependency_limits.get(d, 10)) for d in deps]
            tasks.append(("agent", agent, self.agent_limits.get(agent, self.agent_limits.get("default", 4))))

            for level, name, limit in tasks:
                got = None
                while True:
                    got = await self._try_acquire_gate(level, name, limit)
                    if got is not None:
                        break
                    if time.monotonic() >= deadline:
                        CONCURRENCY_REJECTED_TOTAL.inc({"level": level, "name": name})
                        raise ConcurrencyLimitError(
                            f"并发闸门已满(redis): {level}:{name} (limit={limit})",
                            agent_type=name,
                        )
                    await asyncio.sleep(0.05)
                acquired.append(got)
                # 记录当前占用水位（近似：ZSET 长度）
                try:
                    active = await self.client.zcard(got[0])
                    CONCURRENCY_ACTIVE.set({"level": level, "name": name}, float(active))
                except Exception:
                    pass
            yield
        finally:
            for key, ticket in reversed(acquired):
                try:
                    await self.client.zrem(key, ticket)
                    await self.client.pexpire(key, self.lease_ms * 2)
                except Exception:
                    pass


# ══════════════════════════════════════════════════════════════
# 对外统一入口（自动 Redis / 本地）
# ══════════════════════════════════════════════════════════════
async def check_rate_limit(key: str, cost: float = 1.0) -> Tuple[bool, float]:
    """统一限流入口：有 Redis 用 Redis 令牌桶，否则用进程内 RateLimiter。"""
    client = await get_redis_client()
    if client is not None:
        try:
            from backend.core.concurrency import get_rate_limiter
            local = get_rate_limiter()
            rl = RedisRateLimiter(
                client, capacity=local.capacity, refill_per_sec=local.refill_per_sec, scope=local.scope,
            )
            return await rl.try_acquire(key, cost)
        except Exception:
            pass  # Redis 故障 → 回退本地，不影响请求

    from backend.core.concurrency import get_rate_limiter
    return get_rate_limiter().try_acquire(key, cost)


@asynccontextmanager
async def concurrency_slot(agent: str, dependencies: Optional[Tuple[str, ...]] = None,
                           timeout: Optional[float] = None):
    """统一并发闸门入口：有 Redis 用 Redis 租约闸门，否则用进程内两级闸门。"""
    client = await get_redis_client()
    if client is not None:
        guard = RedisConcurrencyGuard(client)
        cm = guard.acquire(agent, dependencies, timeout)
        try:
            await cm.__aenter__()
        except ConcurrencyLimitError:
            raise
        except Exception:
            cm = None          # Redis 故障 → 回退本地（只回退「拿闸门」阶段）
        if cm is not None:
            try:
                yield
            except BaseException:
                exc_type, exc, tb = sys.exc_info()
                await cm.__aexit__(exc_type, exc, tb)
                raise
            else:
                await cm.__aexit__(None, None, None)
            return

    from backend.core.concurrency import get_concurrency_guard
    async with get_concurrency_guard().acquire(agent, dependencies, timeout):
        yield


# ══════════════════════════════════════════════════════════════
# 离线自测：无 Redis 时走回退本地路径
# ══════════════════════════════════════════════════════════════
if __name__ == "__main__":
    async def main():
        os.environ.pop("REDIS_URL", None)
        assert await get_redis_client() is None, "没配置 REDIS_URL 应该返回 None"
        ok, wait = await check_rate_limit("selftest:user")
        assert ok is True
        print("① 未配置 Redis → 限流回退本地 RateLimiter ✓")

        async with concurrency_slot("qa", ("llm", "milvus"), timeout=0.5):
            pass
        print("② 未配置 Redis → 并发闸门回退本地 ConcurrencyGuard ✓")

        # 本地限流容量验证
        from backend.core.concurrency import RateLimiter
        rl = RateLimiter(capacity=1, refill_per_sec=0.001, scope="ut")
        assert rl.try_acquire("u")[0] is True and rl.try_acquire("u")[0] is False
        print("③ 本地兜底逻辑正常")
        print("✅ distributed 离线自测通过（Redis 模式需在有 Redis 的环境验证）")

    asyncio.run(main())
