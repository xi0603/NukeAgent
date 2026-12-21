# NukeAgent 高并发 & Agent 可观测性改造说明

> 目标：把 NukeAgent 从「能跑」升级为「工业级」——高并发可治理、Agent 执行可观测。
> 全部新代码零第三方依赖（标准库 asyncio / contextvars / threading），可离线自测。

---

## 一、新增 / 修改文件一览

### 新增（5 个核心文件 + 1 个 demo）

| 文件 | 作用 |
|---|---|
| `backend/core/observability.py` | **可观测性核心**：Trace/Span 链路追踪 + Prometheus 指标注册表（Counter/Gauge/Histogram）+ `instrument_node` 节点插桩装饰器 |
| `backend/core/concurrency.py` | **高并发治理**：两级并发闸门（闸门/舱壁）+ 令牌桶限流 + TTL 缓存 + SingleFlight 单飞 + AsyncTTLCache |
| `backend/core/middleware.py` | FastAPI 中间件：每个请求生成/透传 `X-Trace-Id`、记 `http.request` 根 span、HTTP 请求数/耗时指标 |
| `backend/core/llm_observer.py` | LangChain LLM 回调：把 LLM 调用次数 / token 用量上报到指标（按当前 Agent 打标签） |
| `backend/api/v1/observability.py` | 可观测性查询接口：`/traces` `/traces/{id}` `/overview` |
| `scripts/manual_tests/demo_observability_concurrency.py` | 离线演示脚本（30 并发压闸门 + trace + 限流 + 缓存 + 指标） |

### 修改（8 个文件）

| 文件 | 改动 |
|---|---|
| `backend/core/exceptions.py` | 新增 `ConcurrencyLimitError`、`RateLimitExceeded`（不可重试异常） |
| `backend/core/retry.py` | 把上面两个异常加入 `NON_RETRYABLE_ERRORS`（被拒绝不重试） |
| `backend/core/logger.py` | `_fmt` 自动注入 `trace_id`（日志 ↔ trace 可关联） |
| `backend/core/llm_factory.py` | httpx 连接池上限 + 给模型挂 `LLMObserver` 回调 |
| `backend/core/orchestrator.py` | `handle()` 套 span + agent 请求/耗时/降级指标；`_run_single_agent` 套两级并发闸门 |
| `backend/core/reranker.py` | `retrieve()` 加 span + 耗时直方图 + 检索结果缓存 |
| `backend/api/v1/unified_chat.py` | SSE 入口前加用户级令牌桶限流 |
| `backend/main.py` | 注册 `ObservabilityMiddleware`、新增 `/metrics` 端点 |
| `backend/api/router.py` | 挂载 `/api/v1/observability` 路由 |
| `backend/agents/*/graph.py`（4 个） | 全部节点的 `add_node` 包上 `instrument_node`，自动记节点耗时/异常 |

---

## 二、高并发方案（三件套）

### ① 两级并发闸门（舱壁隔离）—— `ConcurrencyGuard`

```
请求 → 依赖层闸门（全局配额）  →  Agent 层闸门（防连坐） → 执行
        llm: 12 / milvus: 8      qa: 8 / safety_exam: 2
        db: 20 / web_search: 4   opreport: 2 / interview: 4
```

- 拿不到名额 → 等 `ACQUIRE_TIMEOUT_SECONDS`（默认 2s）→ 超时抛 `ConcurrencyLimitError`（快速失败）
- 依赖层配额防止「多个 Agent 加起来打爆共享依赖」
- 释放自动逆序归还（`async with guard.acquire("qa")`）
- 指标：`nuke_concurrency_active{level,name}`、`nuke_concurrency_rejected_total{level,name}`

### ② 令牌桶限流 —— `RateLimiter`

- 按 key（用户 / 租户 / 接口）分桶；容量 30，每秒补 0.5 个 → 突发 30 次 + 稳态 30 次/分钟
- `try_acquire(key)` → `(allowed, retry_after)`
- 接在 `unified_chat` 的 SSE 入口：超限时推 SSE `error` 事件 + `done`

### ③ 缓存 + 单飞 —— `TTLCache` / `SingleFlight` / `AsyncTTLCache`

- **TTLCache**：LRU + TTL（检索结果缓存 `retrieval_cache`：key = tenant/course/query/参数，TTL 300s）
- **SingleFlight**：相同 key 的并发调用只执行一次，其余等同一结果
- **AsyncTTLCache**：TTL 缓存 + 单飞组合（防缓存击穿）—— 给 embedding 等异步热点用
- 命中/未命中 → `nuke_cache_requests_total{name,result}`

### ④ 其他
- `llm_factory` 的 httpx 加了连接池上限：`max_connections=100, max_keepalive_connections=20`
- `retry.py` 的不可重试名单加入并发/限流异常 → 被拒不会傻傻重试 3 次

---

## 三、Agent 可观测性方案（三件套）

### ① 链路追踪 Trace / Span —— `observability.py`

```
http.request (middleware)
 └─ orchestrator.handle
     └─ node.classify_query   (instrument_node)
     └─ node.retrieve
     └─ node.generate_rag
         └─ retrieval（reranker.retrieve）
         └─ llm.chat          (LLM 回调)
```

- `contextvars` 承载 `trace_id` / `span_id` / `agent`，async 调用链自动传递
- `with trace_span("xxx", **attrs):` 开一个 span（自动挂到父 span 下）
- 异常 span 自动标 `status=error` + 记录错误信息
- `Tracer` 环形存储最近 200 条 trace（可换 OTLP / Langfuse 导出）

### ② Prometheus 指标 —— 无需第三方库

`/metrics` 输出 Prometheus 文本格式，指标清单：

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `nuke_http_requests_total` | counter | method, path, status | HTTP 请求总数 |
| `nuke_http_request_duration_seconds` | histogram | method, path | HTTP 耗时 |
| `nuke_agent_requests_total` | counter | agent, status | Agent 请求总数（success/failed/error） |
| `nuke_agent_request_duration_seconds` | histogram | agent | Agent 端到端耗时 |
| `nuke_agent_fallback_total` | counter | agent | 降级次数 |
| `nuke_agent_node_duration_seconds` | histogram | agent, node | 节点耗时 |
| `nuke_agent_node_errors_total` | counter | agent, node | 节点异常次数 |
| `nuke_llm_calls_total` | counter | agent, status | LLM 调用次数 |
| `nuke_llm_tokens_total` | counter | agent, kind(prompt/completion) | token 消耗 |
| `nuke_concurrency_active` | gauge | level, name | 当前并发占用 |
| `nuke_concurrency_rejected_total` | counter | level, name | 闸门拒绝次数 |
| `nuke_rate_limited_total` | counter | scope | 限流拒绝次数 |
| `nuke_cache_requests_total` | counter | name, result | 缓存命中/未命中 |
| `nuke_retrieval_duration_seconds` | histogram | — | 检索管线耗时 |

### ③ 结构化日志带 trace_id

`logger.py` 的 `_fmt` 自动追加 `trace_id=...` → 日志平台里按 trace 一秒串起全链路。

### ④ 可观测性 API（需登录）

| 接口 | 作用 |
|---|---|
| `GET /api/v1/observability/traces?limit=20` | 最近 N 条 trace 摘要 |
| `GET /api/v1/observability/traces/{trace_id}` | 某条 trace 完整 span 树 |
| `GET /api/v1/observability/overview` | 并发闸门 / 限流器 / trace 数量 |
| `GET /metrics` | Prometheus 抓取（根路径，无鉴权） |

响应头带 `X-Trace-Id`（前端/排障可按它搜日志），也支持上游传入 `X-Trace-Id` 沿用。

---

## 四、离线验证（不需要 FastAPI / LLM / DB）

```bash
cd Nuke
python backend/core/observability.py        # 嵌套 span / 异常 / 装饰器 / 指标渲染 自测
python backend/core/concurrency.py          # 闸门 / 限流 / 缓存 / 单飞 自测
python scripts/manual_tests/demo_observability_concurrency.py   # 完整演示
```

### demo 实测输出（节选）

```
① 30 个并发请求 → 并发闸门（agent.limit=8, llm=12, milvus=8, wait=0.08s）
  结果：成功 20 / 被闸门快速拒绝 10 / 总耗时 0.16s

② 单条 trace 示例（demo-000）
  trace_id=demo-000 status=ok duration_ms=41.395 spans=3
    - [ok] agent.handle              41.31ms  parent=None
    - [ok] node.retrieve             21.12ms  parent=3f8d022c
    - [ok] llm.chat                  20.10ms  parent=3f8d022c

⑤ Prometheus 指标片段
    nuke_agent_requests_total{agent="qa",status="rejected"} 10
    nuke_agent_requests_total{agent="qa",status="success"} 20
    nuke_concurrency_rejected_total{level="dependency",name="llm"} 10
    nuke_rate_limited_total{scope="demo_chat"} 2
```

---

## 五、真实环境使用

```bash
uvicorn backend.main:app --port 8000
curl http://localhost:8000/metrics                 # Prometheus 文本
curl -H "Authorization: Bearer <token>" http://localhost:8000/api/v1/observability/traces
```

- Prometheus 抓取配置：`scrape_configs: - job_name: nukeagent; static_configs: [{targets: ['localhost:8000']}]`（路径 `/metrics`）
- 每次请求响应头带 `X-Trace-Id`，可在 `GET /api/v1/observability/traces/{id}` 查看整条 span 树
- 接 Langfuse / OTLP：把 `Tracer` 的 `finish_trace` 改成导出即可，业务代码不动

---

## 六、对外介绍要点（30 秒）

> 「我给这套多 Agent 平台补了两块工程化能力：高并发治理和 Agent 可观测性。
> **高并发**做的是两层闸门——依赖层全局配额（LLM 12 / Milvus 8 / DB 20）防『多个 Agent 加起来打爆共享依赖』，Agent 层舱壁（QA 8 / 批改 2）防连坐；闸门满了两秒内快速失败，不无限排队。入口按用户做令牌桶限流，防刷防费用失控。检索结果加 TTL 缓存 + SingleFlight，同一热点问题并发只算一次。
> **可观测性**做的是 trace + metrics + 日志三件套：contextvars 透传 trace_id，一次请求从 HTTP 中间件 → orchestrator → 每个 LangGraph 节点 → LLM 调用，是一棵完整 span 树；指标注册表零依赖实现了 Prometheus 文本格式，`/metrics` 直接抓——Agent 请求数/耗时、节点耗时、LLM token 消耗按 Agent 打标签、并发水位、缓存命中率都有。日志自动带上 trace_id，按 trace 一秒串起全链路。
> 最关键的是可观测性只是旁路——用 contextvars 和回调实现，**业务代码零侵入**，一个装饰器就包完所有 LangGraph 节点。」

---

## 七、启动后重点看什么（验证清单）

1. `GET /metrics` 能看到 `nuke_agent_requests_total` 等指标
2. 响应头 `X-Trace-Id` 有值
3. 调一次 QA 问答后：`GET /api/v1/observability/traces` 出现一条 trace，展开可见 `http.request → orchestrator.handle → node.* → llm.chat` 的 span 树
4. 快速连发请求：`nuke_rate_limited_total` 增长；同时并发打 → `nuke_concurrency_rejected_total` 增长、前端收到「服务繁忙，请稍后重试」
5. 同查询重复问：`nuke_cache_requests_total{result="hit"}` 增长、检索不再重跑
