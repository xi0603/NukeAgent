#!/usr/bin/env python3
"""
演示：高并发治理 + 可观测性（离线可跑，无需 FastAPI / LLM / DB）

运行：
    python scripts/manual_tests/demo_observability_concurrency.py

演示内容：
    ① 30 个并发模拟请求打「并发闸门」（agent 限 8 / llm 限 12 / milvus 限 8）
       → 一部分成功、一部分被快速拒绝（背压），不会无限堆积
    ② 每个请求生成一条 trace（嵌套 span：agent.handle → node.retrieve / llm.chat）
    ③ 用户令牌桶限流（容量 3，快速连打 5 次）
    ④ TTL 缓存命中/未命中
    ⑤ 打印 Prometheus 文本指标片段
"""

import asyncio
import os
import sys
import time

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from backend.core.observability import (          # noqa: E402
    AGENT_REQUESTS_TOTAL,
    AGENT_REQUEST_DURATION,
    NODE_DURATION,
    get_tracer,
    render_prometheus,
    reset_trace_id,
    set_trace_id,
    trace_span,
)
from backend.core.concurrency import (            # noqa: E402
    ConcurrencyGuard,
    TTLCache,
    RateLimiter,
)
from backend.core.exceptions import ConcurrencyLimitError  # noqa: E402


async def simulate_request(idx: int, guard: ConcurrencyGuard) -> str:
    """模拟一次 QA 请求：过闸门 → 节点执行（span）→ 返回结果 / 被拒绝。"""
    trace_id = f"demo-{idx:03d}"
    token = set_trace_id(trace_id)
    started = time.perf_counter()
    try:
        async with guard.acquire("qa", ("llm", "milvus")):
            with trace_span("agent.handle", agent="qa", request_id=idx):
                with trace_span("node.retrieve", agent="qa", node="retrieve"):
                    await asyncio.sleep(0.02 + 0.01 * (idx % 3))
                with trace_span("llm.chat", agent="qa", model="deepseek-chat"):
                    await asyncio.sleep(0.02)
                AGENT_REQUESTS_TOTAL.inc({"agent": "qa", "status": "success"})
                AGENT_REQUEST_DURATION.observe({"agent": "qa"}, time.perf_counter() - started)
                return "ok"
    except ConcurrencyLimitError:
        AGENT_REQUESTS_TOTAL.inc({"agent": "qa", "status": "rejected"})
        return "rejected"
    finally:
        reset_trace_id(token)


async def main():
    print("═" * 70)
    print(" ① 30 个并发请求 → 并发闸门（agent.limit=8, llm=12, milvus=8, wait=0.08s）")
    print("═" * 70)

    guard = ConcurrencyGuard(
        agent_limits={"qa": 8, "default": 4},
        dependency_limits={"llm": 12, "milvus": 8},
        acquire_timeout=0.08,
    )
    t0 = time.perf_counter()
    results = await asyncio.gather(*[simulate_request(i, guard) for i in range(30)])
    elapsed = time.perf_counter() - t0

    ok = results.count("ok")
    rejected = results.count("rejected")
    print(f"  结果：成功 {ok} / 被闸门快速拒绝 {rejected} / 总耗时 {elapsed:.2f}s")
    print("  闸门快照：")
    for g in guard.snapshot():
        print(f"    {g['level']:10s} {g['name']:8s} limit={g['limit']} active={g['active']} available={g['available']}")

    print()
    print("═" * 70)
    print(" ② 单条 trace 示例（demo-000）")
    print("═" * 70)
    trace = get_tracer().get_trace("demo-000")
    if trace:
        print(f"  trace_id={trace['trace_id']} status={trace['status']} duration_ms={trace['duration_ms']} spans={trace['span_count']}")
        for s in trace["spans"]:
            print(f"    - [{s['status']}] {s['name']:<22s} {s['duration_ms']:>8.2f}ms  parent={s['parent_span_id']}")

    print()
    print("═" * 70)
    print(" ③ 令牌桶限流：同一用户快速连打 5 次（容量 3）")
    print("═" * 70)
    rl = RateLimiter(capacity=3, refill_per_sec=0.01, scope="demo_chat")
    for i in range(5):
        allowed, wait = rl.try_acquire("user-demo")
        print(f"    第 {i+1} 次: {'放行' if allowed else f'拒绝（需等 {wait:.0f}s）'}")

    print()
    print("═" * 70)
    print(" ④ TTL 缓存：写 3 个 key（maxsize=2, ttl=0.05s）")
    print("═" * 70)
    cache = TTLCache(maxsize=2, ttl=0.05, name="demo_cache")
    cache.set("q1", "答案1")
    cache.set("q2", "答案2")
    print("    get(q2) =", cache.get("q2"), "（命中，q2 变最近使用）")
    cache.set("q3", "答案3")          # 淘汰最久未用的 q1
    print("    set(q3) 后 get(q1) =", cache.get("q1"), "（LRU 淘汰）")
    print("    get(q2) =", cache.get("q2"), "（刚用过，保留）")
    time.sleep(0.06)
    print("    0.06s 后 get(q2) =", cache.get("q2"), "（TTL 过期）")

    print()
    print("═" * 70)
    print(" ⑤ Prometheus /metrics 文本片段（关键指标行）")
    print("═" * 70)
    text = render_prometheus()
    keep_keys = (
        "nuke_agent_requests_total",
        "nuke_agent_request_duration_seconds_count",
        "nuke_agent_node_duration_seconds_count",
        "nuke_concurrency_rejected_total",
        "nuke_concurrency_active",
        "nuke_rate_limited_total",
        "nuke_cache_requests_total",
    )
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        if any(k in line for k in keep_keys):
            print("   ", line)

    print()
    print("✅ demo 完成：并发闸门 / trace / 限流 / 缓存 / 指标 全部工作")


if __name__ == "__main__":
    asyncio.run(main())
