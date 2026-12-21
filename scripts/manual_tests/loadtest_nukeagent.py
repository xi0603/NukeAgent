#!/usr/bin/env python3
"""
离线并发压测：对比「无闸门」vs「有并发闸门（agent=8 / llm=12 / milvus=8, 等待 0.2s）」

运行：
    python scripts/manual_tests/loadtest_nukeagent.py
    python scripts/manual_tests/loadtest_nukeagent.py --requests 500 --concurrency 100

说明：这是**离线模拟**（用 asyncio.sleep 模拟 LLM/检索耗时），
      用来验证闸门在并发洪峰下的行为与延迟分布；不是真实 HTTP 压测。
"""
import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.concurrency import ConcurrencyGuard          # noqa: E402
from backend.core.exceptions import ConcurrencyLimitError       # noqa: E402
from backend.core.observability import (                         # noqa: E402
    reset_trace_id,
    set_trace_id,
    trace_span,
)


def percentile(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    k = max(0, min(len(values) - 1, int(round((p / 100.0) * (len(values) - 1)))))
    return values[k]


async def one_request(idx: int, guard, work_s: float):
    """模拟一次请求：acquire 闸门 → node.retrieve → llm.chat（各 work_s 秒）。"""
    started = time.perf_counter()
    token = set_trace_id(f"load-{idx:05d}")
    try:
        if guard is not None:
            async with guard.acquire("qa", ("llm", "milvus")):
                await _simulate_work(idx, work_s)
        else:
            await _simulate_work(idx, work_s)
        return "ok", time.perf_counter() - started
    except ConcurrencyLimitError:
        return "rejected", time.perf_counter() - started
    finally:
        reset_trace_id(token)


async def _simulate_work(idx: int, work_s: float):
    with trace_span("agent.handle", agent="qa", request_id=idx):
        with trace_span("node.retrieve", agent="qa", node="retrieve"):
            await asyncio.sleep(work_s)
        with trace_span("llm.chat", agent="qa", model="deepseek-chat"):
            await asyncio.sleep(work_s)


async def run_load(n_requests: int, client_concurrency: int, guard, work_s: float):
    sem = asyncio.Semaphore(client_concurrency)

    async def worker(i):
        async with sem:
            return await one_request(i, guard, work_s)

    started = time.perf_counter()
    results = await asyncio.gather(*[worker(i) for i in range(n_requests)])
    elapsed = time.perf_counter() - started
    return results, elapsed


def summarize(name, results, elapsed):
    ok_lat = [d for status, d in results if status == "ok"]
    rej = sum(1 for status, _ in results if status == "rejected")
    ok = len(ok_lat)
    print(f"  {name}")
    print(f"    请求 {len(results)} | 成功 {ok} | 被拒 {rej} | 用时 {elapsed:.2f}s | 吞吐 {len(results)/elapsed:.0f} req/s")
    if ok_lat:
        print(
            f"    成功请求延迟: P50={percentile(ok_lat,50)*1000:.0f}ms  "
            f"P95={percentile(ok_lat,95)*1000:.0f}ms  P99={percentile(ok_lat,99)*1000:.0f}ms"
        )
    print()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--work", type=float, default=0.01, help="每个节点模拟耗时(秒)")
    parser.add_argument("--wait", type=float, default=0.2, help="闸门等待超时(秒)")
    args = parser.parse_args()

    print("═" * 74)
    print(f" 离线并发压测：{args.requests} 请求 / 客户端并发 {args.concurrency} / 单节点耗时 {args.work}s")
    print("═" * 74)

    # A. 无闸门（所有请求直接并发跑）
    results, elapsed = await run_load(args.requests, args.concurrency, None, args.work)
    summarize("A. 无并发闸门", results, elapsed)

    # B. 有闸门（agent 8 / llm 12 / milvus 8，等 0.2s）
    guard = ConcurrencyGuard(
        agent_limits={"qa": 8, "default": 4},
        dependency_limits={"llm": 12, "milvus": 8},
        acquire_timeout=args.wait,
    )
    results, elapsed = await run_load(args.requests, args.concurrency, guard, args.work)
    summarize("B. 有并发闸门（agent=8 / llm=12 / milvus=8，超时 0.2s 快速失败）", results, elapsed)


if __name__ == "__main__":
    asyncio.run(main())
