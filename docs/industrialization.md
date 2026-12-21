# NukeAgent 工业化加固（第 2 阶段）

> 在第 1 阶段（高并发治理 + 可观测性）基础上，补齐「准生产 → 生产就绪」的 7 个缺口：
> 多实例共享状态、自动化测试、压测数据、容器化、监控面板、RBAC、成本治理、就绪探针、ctx 传播修复。

---

## 一、新增 / 修改总览

### 新增文件（14 个）

| 文件 | 作用 |
|---|---|
| `backend/core/distributed.py` | **Redis 共享状态（可选）**：令牌桶限流 Lua + 租约式并发闸门 Lua；`REDIS_URL` 留空自动回退本地 |
| `backend/core/cost_guard.py` | **LLM 成本治理**：按租户每日 token 预算（0=不限制） |
| `tests/test_observability.py` | Trace/Span、instrument_node、run_in_thread 上下文传播、指标渲染 |
| `tests/test_concurrency.py` | 两级闸门、令牌桶、TTL 缓存、SingleFlight、AsyncTTLCache |
| `tests/test_cost_guard.py` | 每日 token 预算 |
| `tests/test_distributed.py` | 无 Redis 时回退路径（含「业务异常不能被吞」用例） |
| `tests/test_eval.py` | 评测框架单测（指标 / checks / judge / runner / report） |
| `tests/test_guardrails.py` | 护栏 / AgentTarget / runner 健壮性 / 检索指标 |
| `scripts/manual_tests/loadtest_nukeagent.py` | 离线并发压测（对比有/无闸门，输出 P50/P95/P99） |
| `Dockerfile` | 后端镜像（python:3.11-slim，HEALTHCHECK，单 worker 说明） |
| `.dockerignore` | 镜像构建排除项 |
| `docker-compose.app.yml` | 应用层叠加编排（api + frontend） |
| `docker-compose.monitoring.yml` | Prometheus + Grafana 叠加编排 |
| `frontend/Dockerfile` + `frontend/nginx.conf` | 前端镜像（vite build → nginx，SSE 关闭缓冲） |
| `deploy/prometheus/prometheus.yml` | 抓取 `api:8000/metrics` |
| `deploy/grafana/...` | Datasource + Dashboard  provisioning + `nukeagent-overview.json`（8 面板） |
| `.github/workflows/ci.yml` | CI：compileall + unittest + dashboard JSON 校验 |

### 修改文件（8 个）

| 文件 | 改动 |
|---|---|
| `backend/config.py` | 新增配置：`log_json`、`rate_limit_chat_capacity`、`rate_limit_chat_refill_per_sec`、`concurrency_acquire_timeout`、`redis_url`、`llm_daily_token_budget` |
| `backend/core/logger.py` | `LOG_JSON=true` 时输出 JSON 行格式日志（`_JsonFormatter`） |
| `backend/dependencies.py` | 新增 RBAC：`require_roles(*roles)` / `require_admin` / `require_examiner_or_admin` |
| `backend/api/v1/observability.py` | 可观测性接口改为 **admin-only** |
| `backend/core/observability.py` | 新增 `tenant` 上下文 + `run_in_thread`（copy_context 线程池调用） |
| `backend/core/llm_observer.py` | token 用量写入成本预算 |
| `backend/core/orchestrator.py` | 成本预算闸门 + 租户上下文 + 用 `concurrency_slot`（Redis/本地自动） |
| `backend/api/v1/unified_chat.py` | 限流改 `check_rate_limit`（Redis/本地自动）+ 成本预算检查 + 租户上下文 |
| `backend/agents/qa/nodes.py` | MiniLM 分类 / retrieve 的 `run_in_executor` → `run_in_thread`（修复 retrieval span 脱链） |
| `backend/main.py` | 新增 `/readyz`（PostgreSQL 必须通，Milvus 只上报） |
| `.env.example` | 新增配置项模板 |
| `backend/core/concurrency.py` | 限流器/闸门读 settings 配置 |

---

## 二、工业级清单对照

| 缺口（改造前） | 现在 |
|---|---|
| 多 worker 状态各管各 | ✅ `REDIS_URL` 配了就用 Redis 令牌桶 + 租约闸门；没配自动回退本地 |
| trace/metrics 不落地、无面板 | ✅ Prometheus scrape + Grafana dashboard（8 面板） provisioning；/metrics 已就绪 |
| 无自动化测试/压测 | ✅ 69 个 unittest（离线可跑；15 条需轻量 API/日志依赖自动 skip）+ 压测脚本（P50/P95/P99） |
| 无部署物料 | ✅ Dockerfile ×2、compose 叠加文件、HEALTHCHECK、`/readyz`、优雅停机、`.dockerignore` |
| 安全/RBAC | ✅ `require_roles` + 可观测性接口 admin-only |
| 成本治理 | ✅ 按租户每日 token 预算；超额拒绝（本轮打通过、但默认 0=不限制） |
| 观测小洞（线程丢 contextvars） | ✅ `run_in_thread`（`copy_context`）已应用到 QA 节点 |

---

## 三、验证结果

### 1. 自动化测试

```bash
python -m unittest discover -s tests   # 69 tests OK (15 skipped without requirements-ci.txt)
```

### 2. 压测（离线模拟）

```bash
python scripts/manual_tests/loadtest_nukeagent.py
```

```
A. 无并发闸门
   请求 200 | 成功 200 | 被拒 0 | 用时 0.10s | 吞吐 2008 req/s
   成功请求延迟: P50=22ms  P95=24ms  P99=24ms

B. 有并发闸门（agent=8 / llm=12 / milvus=8，超时 0.2s 快速失败）
   请求 200 | 成功 197 | 被拒 3 | 用时 0.60s | 吞吐 336 req/s
   成功请求延迟: P50=142ms  P95=167ms  P99=168ms
```

> 说明：这是离线模拟（sleep 模拟 LLM/检索），目的是验证「闸门口径」与快速失败行为。
> 无闸门时 200 个请求全部并发冲进 LLM——真实环境会打爆下游；有闸门时把并发压到
> 配额内，多余请求 0.2s 内被快速拒绝（背压），而不是无界排队。

### 3. 服务启动后的冒烟

```bash
# 1) readiness（K8s readinessProbe 用）
curl -i http://localhost:8000/readyz
# → 200 {"status":"ready","checks":{"postgres":"ok","milvus":"ok"}}

# 2) Prometheus 指标
curl http://localhost:8000/metrics | grep nuke_

# 3) 可观测性接口（需 admin token）
curl -H "Authorization: Bearer <admin_token>" \
     http://localhost:8000/api/v1/observability/traces?limit=5
```

---

## 四、部署（Docker Compose）

```bash
# 1. 基础服务（postgres / etcd / minio / milvus / attu）
docker-compose --env-file .env.local up -d postgres etcd minio milvus attu

# 2. 应用层（api + frontend）
docker-compose --env-file .env.local \
  -f docker-compose.yml -f docker-compose.app.yml up -d --build

# 3. 监控层（Prometheus + Grafana，可选）
docker-compose --env-file .env.local \
  -f docker-compose.yml -f docker-compose.app.yml -f docker-compose.monitoring.yml up -d

#   Prometheus → http://localhost:9090
#   Grafana    → http://localhost:3002 (admin/admin)
```

### 多实例（多 worker）部署

```env
# .env.local
REDIS_URL=redis://localhost:6380/0
RATE_LIMIT_CHAT_CAPACITY=30
CONCURRENCY_ACQUIRE_TIMEOUT=2.0
```

> 配了 `REDIS_URL`：限流桶 + 并发闸门走 Redis（多 worker 共享配额）。
> 会话记忆默认仍是进程内 `MemorySaver`；要持久化/多 worker 可启用 `CHECKPOINT_BACKEND=postgres`
> （见下文「检查点持久化」）。当前建议：默认单 worker（async IO 已能承载）。

---

## 五、v2 复审整改（P0 / P1）

### P0-1 权限 / 租户 / 归属 + 审计

- **RBAC**：`safety_exam` 考官三接口（查看预批改、待确认列表、确认发布）改为 `require_examiner_or_admin`；
  `observability` 接口全部 admin-only；新增 `GET /api/v1/observability/audit`（admin，按租户过滤）。
- **租户 + 归属校验**：`opreport` 查询/删除/列表全部带 `tenant_id`；`interview` 报告/列表/会话校验带 `tenant_id`；
  `safety_exam` 预批改查看先校验提交记录属于当前租户；`confirm` 前校验 `status == 'pending_review'`。
- **防重复确认**：`POST /safety_exam/submissions/{id}/confirm` 用 PostgreSQL `pg_try_advisory_lock(hashtext(submission_id))`
  做会话级互斥（并发确认只放行一个），并在锁内校验状态，重复确认返回 409。
- **审计日志**：新增 `audit_logs` 表（`init_db.sql` + `migrations.py` 幂等建表/索引）与 `backend/core/audit.py::write_audit`；
  以下事件已落审计：`auth.login_ok / login_failed`、`safety_exam.view_review / confirm`、`opreport.upload / delete`。
  审计写入失败只告警、不阻断主业务。

### P0-2 输入面

- `session_id ≤ 128`、`message ≤ 2000`、`course_id / exam_scope / opreport_review_id ≤ 64`、
  `ConfirmRequest.modifications ≤ 200` 等 Pydantic 字段长度约束。
- 上传文件改为**分块边读边限流**：PDF ≤ 20MB 且校验 `%PDF-` 魔数；docx ≤ 10MB 且校验 `PK\x03\x04` 魔数。

### P0-3 Prompt 注入防护

- 新增 `backend/core/guardrails.py`：
  - `guard_input(text)`：拦截 忽略指令 / 套取系统提示词 / 越狱角色 / 伪造分隔符 / 零宽字符 / 超长编码串 → 返回统一安全拒答；
  - `wrap_untrusted(content, source)` + `UNTRUSTED_NOTICE`：把 RAG 文档、Web 结果、上传 PDF 文本、考生作答、
    答辩记录包进 `<<UNTRUSTED_DATA ...>>> ... <<<END_UNTRUSTED_DATA>>>` 边界，并中和内容里伪造的边界标记。
- 已接入入口：`unified_chat` / `qa`（含流式）/ `interview`（含流式）在进入 Agent 之前拦截；
  已接入 Prompt：QA（RAG/Web/通用）、safety_exam 简答与案例评分、opreport 抽取/六维/诊断、interview 评估与报告。

### P1 单入口 / 一致性 / 降级语义

- **Orchestrator 成为唯一执行入口**：
  - 新增 `Orchestrator.stream_events(AgentRequest)`：与 `handle()` 共用同一套治理（token 预算、`concurrency_slot`、
    trace span、Prometheus 指标、contextvars），产出 `governance_error` / `langgraph` 两类事件；
  - `unified_chat._stream_qa_agent`、`qa.py /chat /chat_stream`、`interview.py /sessions /chat /chat_stream` 全部改走 Orchestrator；
  - `safety_exam` / `interview` 模块级图改为**懒加载**（等 lifespan 初始化完成后再编译）。
- **SSE 漂移**：`initial_state` 每轮重置 `enable_web_search / web_search_results`；QA 流式与非流式共用初始背景。
- **检查点持久化**：`memory.py` 新增可选 `AsyncPostgresSaver` 路径（`CHECKPOINT_BACKEND=postgres`），
  用 `_NamespacedCheckpointer` 给 `thread_id` 加 `"{agent}:"` 前缀实现多 Agent 隔离；初始化失败自动回退 MemorySaver。
  依赖见 `requirements-persistence.txt`。
- **并发/状态 Bug**：
  - `qa_sessions` UPSERT 缩进修正（摘要保存不再依赖 `should_summarize`）；
  - `knowledge_pending_queue` 幂等 uuid5（重复入队不再产生重复行）；
  - `weak_points` 写库显式 `CAST(:weak_points AS JSONB)`，读取兼容历史双重编码；
  - `opreport` 运行中记录禁止删除（409）；`interview` 已结束会话拒绝继续发消息（409）+ 图路由幂等（已有报告直接 END）；
  - `interview` 加载运行报告/题库均带 `tenant_id + operator_id` 过滤；对话截断改为保留最新 4000 字。
- **降级语义**：
  - opreport 维度评审失败不再伪造 50 分：标记 `failed=True`，加权分只对成功维度重新归一化；
  - safety_exam 案例轨单题失败 / 整轨失败生成 `needs_review` 占位结果，不再静默丢题；
  - Milvus 检索异常抛 `MilvusConnectionError`（走重试/降级），不再伪装成「低置信度 → LLM 直答」；
  - `extract_structured` 结构化抽取失败保留告警与兜底，不再覆盖已有错误上下文。

### 运维安全

- `/metrics` 支持 `METRICS_TOKEN`（非空时需要 `X-Metrics-Token` 头），防止指标裸奔。
- `.env.example` 增加 `CHECKPOINT_BACKEND / CHECKPOINT_POSTGRES_URL / METRICS_TOKEN`。

### v2 后仍诚实标注的边界

1. **Redis / Postgres Checkpointer 模式未实测**：本机无 Redis/psycopg，仅做了逻辑审查与离线单测；上线前需在有依赖环境冒烟。
2. **真实集成仍需项目环境验证**：本环境无 fastapi/langchain/torch，改动以 `compileall` + 纯标准库单测验证。
3. **真实 Agent 评测门禁**：`--mode agent` 已实现并接入生产代码路径（见 `docs/agent_evaluation.md`），
   需要 DB/Milvus/DeepSeek/本地模型才能跑出真实分数；无依赖时会明确失败，不再「假绿」。
4. **未做**：Alembic（仍是幂等 DDL 补丁）、OpenTelemetry 标准追踪、混沌演练、JWT 主动吊销/refresh 轮换。

---

## 六、v3 复审整改（58 → 准生产）

### 1. 真实评测：单事件循环 + CI 入口

- `AgentTarget` 改为**整个 suite 共用一个常驻事件循环**（后台线程 `run_forever` + `run_coroutine_threadsafe`），
  修掉「每 case `asyncio.run()` 新建 loop → SQLAlchemy/httpx/psycopg 池报 attached to a different loop」的结构性风险；
  `close()` / 上下文管理器收尾，CLI 在 `finally` 中统一关闭。
- `.github/workflows/ci.yml`：
  - 普通 job 安装 `requirements-ci.txt`（轻量：fastapi/sqlalchemy/jose/httpx），跑「RBAC / Token 生命周期」测试；
  - 新增 `agent-eval` job（仓库 Variable `ENABLE_AGENT_EVAL=true` 时才执行），使用真实环境 Secrets 跑
    `--mode agent --gate`，第一次把真实评测接入 CI。

### 2. 关闭剩余安全洞

- **MCP 鉴权**：新增 `backend/mcp/auth.py` 纯 ASGI 中间件，`/mcp/kb`、`/mcp/web-search` 需要 `X-MCP-Token`
  （或 `Authorization: Bearer`）才能访问；`call_mcp_tool/list_mcp_tools` 自动带 `MCP_API_TOKEN`；
  未配置 token 时启动日志告警（仅限本地开发）。
- **JWT 生命周期**：
  - access token 带 `type=access`、`jti`、`iat`、`ver`；refresh token `type=refresh` 不能当 access token 用；
  - `get_current_user` 每次查库校验 `is_active` + `token_version`（旧令牌 logout 后立即失效）；
  - 新增 `POST /api/v1/auth/refresh`（轮换 access+refresh）与 `POST /api/v1/auth/logout`（`token_version+1`）；
  - 登录支持可选 `tenant_id` 限定 + 按 `IP:username` 令牌桶防爆破，登录审计带 IP；
  - `users.token_version` 列已加入 `init_db.sql` / `migrations.py`。
- **限流补齐**：`/qa/chat`、`/qa/chat/stream`、`/interview/sessions`、`/interview/*/chat(/stream)` 全部加用户级令牌桶
  （与 unified_chat 共用 `chat:{user_id}` 桶）。

### 3. 后台任务：从裸 `create_task` 到持久化 job

- 新增 `background_jobs` 表 + `backend/core/job_queue.py`：
  - `enqueue_job` / `dispatch_job` / `register_job_handler`；
  - worker 用 `FOR UPDATE SKIP LOCKED` 抢占（多 worker 安全），失败按 `max_attempts` 重试；
  - 启动时恢复上次崩溃遗留的 `running` 任务（未超次数重排，超次数标 failed）；
  - 每个 job 执行前设置 `current_agent` / `current_tenant` + `job.{kind}` trace span
    → **后台 LLM token 记账 / 指标归属到正确租户与 Agent**；
  - worker 未启动或入队失败自动退回进程内 task（行为兼容）。
- `safety_exam.grade` 与 `opreport.review` 已改为 `dispatch_job`：
  最终失败才回滚状态/清理临时文件，非最终失败保留文件等待重试。

### 4. 流式兜底 + 重试白名单

- `with_retry` 只对白名单 `RETRYABLE_ERRORS`（LLMAPIError / MilvusConnectionError / TimeoutError / ConnectionError）重试；
  未知异常（多为程序 bug）记录 `retry.unexpected_error` 后**原样抛出**，不再当网络抖动重试 + 固定文案。
- `Orchestrator.stream_events()` 接入同一套重试/降级：
  - 尚未吐出 token 且次数未满 → 重试；
  - 已吐 token 或次数耗尽 → 产出 `{"type": "fallback", content: fallback_message(agent)}`；
  - unified_chat / qa / interview 流式接口均消费 fallback 帧并补 done。

### 5. 评分可信度 / 输入边界

- safety_exam 简答题：满分以题库为准；分数以「已得得分点之和」为主并与模型自报总分交叉校验，
  差 > 1 分时置信度压到 ≤0.6 强制复核；分数 clamp 到 `[0, full_score]`，置信度 clamp 到 `[0,1]`；
  案例轨同样 clamp。
- OpReport：送 LLM 的原文上限从 4000 → 可配置 `OPREPORT_MAX_CHARS=12000`；
  PDF 解析页数上限 `OPREPORT_MAX_PAGES=50`（超出截断并告警）。

### 6. 测试与 CI

- 新增 `tests/test_api_security.py`（RBAC 403 / refresh 不能当 access / 非法 token / 非法 UUID）、
  `tests/test_resilience.py`（MCP 鉴权中间件、重试白名单、job_queue payload 解码与 inline 执行）；
  缺第三方依赖的用例自动 `skip`。
- 本机 `python -m unittest discover -s tests`：当时 **56 tests OK（10 skipped）**；v4 后增至 **66 tests（13 skipped）**；v6 增至 **69 tests（15 skipped）**，CI 安装 `requirements-ci.txt` 后全部执行。

### 7. v3 后仍诚实标注的边界

1. **真实 Agent 跑分仍未在本机跑过**：`--mode agent` 的结构性 loop 问题已修，CI agent-eval job 已接好，
   但仍需在具备 DB/Milvus/DeepSeek/本地模型 + 真实 operator UUID 的环境跑出第一份真实报告并重设阈值。
2. **MCP_API_TOKEN 默认空**：生产必须配置；为空时启动只告警（本地开发便利）。
3. **持久化 job worker 为单事件循环任务**：依赖 PostgreSQL 多实例安全（SKIP LOCKED），但本机未做真实并发压测。
4. **仍未做**：checkpoint/会话 TTL 清理、输出侧护栏与强制引用、OCR、Alembic、OpenTelemetry、混沌演练。

---

## 七、v4 复审整改（62 → 可观测/稳定性补强）

### P0（生产前必修）

1. **JSON 日志真结构化**：`_Logger` 通过 `extra` 把 `event` / `fields` / `trace_id` 挂到 `LogRecord`；
   `_JsonFormatter` 直接输出 `ts/level/logger/event/message/trace_id + 扁平业务字段 + exc_info`，不再从拼接字符串反解析。
2. **多实例后台任务不再重复执行**：`background_jobs` 新增 `worker_id` 列；仅当 `started_at < NOW() - job_stale_minutes(默认15)` 时才视为崩溃遗留并可重排；worker 每小时也会回收过期任务。
3. **HTTP 指标低基数**：中间件用 `request.scope["route"].path`（路由模板，如 `/api/v1/opreport/reviews/{review_id}`）作为 Prometheus `path` label；未匹配路由统一 `"<unmatched>"`；完整裸路径仅进 trace/log。
4. **迁移失败 fail-fast**：`run_migrations()` 任一非幂等失败抛 `RuntimeError`；`lifespan` 直接 re-raise 阻止启动。
5. **Access Token 默认 60 分钟**（原 7 天）；配合 `POST /api/v1/auth/refresh`（7 天 refresh）续期与 `logout` 的 `token_version` 吊销。

### P1（稳定性 / 高可用）

- **熔断器**（`backend/core/circuit_breaker.py`）：CLOSED → OPEN → HALF_OPEN 三态；`with_retry` 与 `stream_events` 均接入，
  下游持续故障时快速失败走降级；`observability/overview` 可查看熔断器/预算快照。
- **重试退避**：`with_retry` 改为指数退避（1s/2s 基数）+ ±20% 抖动；新增 **60s 总 deadline**（单次+重试+退避合计），消除 3×120s 长尾。
- **Redis**：连接失败后 30s 冷却期内不再重复 ping（`REDIS_RETRY_BACKOFF_SECONDS`）；令牌桶与租约闸门 Lua 改用 Redis `TIME`，不信任客户端时钟。
- **预算 TOCTOU**：`DailyTokenBudget` 新增 `reserve/release` 原子预扣（锁内检查 used+reserved+estimate）；
  Orchestrator `handle` / `stream_events` 按 `llm_estimated_tokens_per_request` 预扣并在 finally 释放。
- **限流桶有界**：`RateLimiter` 增加 `max_buckets=10000` / `idle_ttl=3600s` 淘汰策略，防止按用户建桶无限增长。
- **BROAD 检索**：`asyncio.gather(..., return_exceptions=True)`，部分子查询失败保留其余结果，全部失败才上抛。
- **`/readyz`**：Milvus socket 探测放到 `asyncio.to_thread`，不再阻塞事件循环。
- **Trace 持久化**：新增 `TRACE_EXPORT_FILE`，每条 trace 结束时追加一行完整 JSON 到 JSONL 文件（Loki/Filebeat 可采，重启不丢）。
- **LLM 延迟指标**：`LLMObserver` 用 `run_id` 记录开始时间，新增 `nuke_llm_call_duration_seconds{agent}` 直方图（成功/失败都记录）。
- **告警规则**：新增 `deploy/prometheus/alerts.yml`（API down、5xx 比例、P95 延迟、降级比例、LLM 错误率/延迟、并发拒绝、限流激增、节点错误），并挂载进 prometheus 配置。

### P2（工程卫生 / Harness）

- 清理生产路径 `print`（QA 节点移除 `print(raw)` 泄漏点；分类器微调改 logger）与 205 行注释掉的调试 `print`。
- CI 增加 `ruff check`（E9 语法类硬门禁）、`bandit`（高危）、`pip-audit`（非阻塞）；新增 `.ruff.toml`。
- `Dockerfile` 改多阶段构建 + 非 root `app` 用户（builder 才带 build-essential）。
- 输出侧护栏（简化版）：`guardrails.guard_output()` 拦截泄露系统提示/隔离边界标记的回答，已接入 QA 三个生成节点。
- 新增 `tests/test_v4_hardening.py`（熔断器三态、预算并发预扣、限流桶有界、JSON 日志字段化）。

### v4 后仍诚实标注的边界

1. **Redis 多实例 / Postgres checkpointer 仍未在真实环境实测**（本地无 Redis/psycopg）；Lua 脚本与故障退避做了静态审查 + 本地回退单测。
2. **真实 Agent 评测尚未跑出真实分数**（无 DB/Milvus/DeepSeek/本地模型）；CI `agent-eval` job 已就绪但需配置 Secrets 触发。
3. **Trace 落盘为 JSONL 文件**（单机/共享卷采集），未接 OpenTelemetry OTLP；`mypy` 尚未加入 CI 硬门禁。
4. **数据集规模**仍为 52 条（每 suite 6–16 条），阈值按 mock 倒推，真实分数出来前统计意义有限。
5. **未做**：checkpoint/会话 TTL 清理、输出引用一致性自检（faithfulness）、工具调用层 ReAct 循环、`knowledge_pending_queue` → 评测集回流链路。


---

## 八、v5 复审整改（7.1/10 → 止血与证据链）

### 止血（P0）

- **前端 Docker 交付链路修复**：
  - 新增 `frontend/src/api/config.ts`：`API_BASE` 默认空字符串 = 同源（开发走 Vite proxy，生产走 nginx `/api/` 反代），不再回退 `http://localhost:8000`；
  - 三个 SSE 调用点（UnifiedChatView / QAChatView / interview.ts）统一改走 `sseFetch`（同源 + 自动带 JWT + 401 自动 refresh 重试一次）；
  - `frontend/Dockerfile` 支持 `ARG VITE_API_BASE_URL`，`docker-compose.app.yml` 传 build-arg（默认空=同源）；
  - 后端 CORS 白名单改为 `CORS_ALLOW_ORIGINS` 配置项。
- **后台重任务收编进统一治理**：
  - 新增 `Orchestrator.run_job()`：预算预扣 / contextvars / trace / 熔断重试 / 并发槽（每次重试内部）/ 指标；`safety_exam.grade` 与 `opreport.review` 的 handler 改走它；
  - `job_queue` worker 支持并发消费（`JOB_WORKER_CONCURRENCY`，默认 2），`stop` 时取消并回退 pending。
- **依赖安全**：`python-jose[cryptography]` 升到 `>=3.4.0,<4`（修复 CVE-2024-33663/33664）；`redis>=5.0.0` 写入 requirements；去掉已停更的 `passlib`，`auth.py` / `seed_data.py` 直接用 `bcrypt.checkpw / hashpw`；CI 的 `bandit -lll` 与 `pip-audit` 改为阻断步骤。

### P1

- **Token 生命周期前后端打通**：登录响应带 `refresh_token`，前端 store 保存并在 axios 拦截器 / SSE fetch 中 401 自动 refresh 重试；后端新增 `refresh_tokens` 表：refresh token 一次性轮换，重复使用旧 token 判定泄露 → `token_version+1` 吊销全部令牌并写审计 `auth.refresh_reuse_detected`。
- **重试语义**：`concurrency_slot` 移入每次重试内部（退避等待不再占配额）；`with_retry` 增加 `before_retry` 钩子，`handle` / `stream_events` 在重试前检查检查点是否已写入本轮用户消息，是则重试不再重复追加（降低 LangGraph 半途状态污染）。
- **可复现性**：`llm_factory` 路由键改为逻辑键 `default`（实际模型统一取 `DEEPSEEK_MODEL_CHAT`）；`extra_body.thinking` 移除硬编码，改由 `LLM_EXTRA_BODY` 配置透传；`BGEReranker` 本地权重缺失时默认抛错（`RERANKER_ALLOW_REMOTE=false`），允许联网时模型 ID 与本地配置一致（`RERANKER_REMOTE_MODEL`）。
- **前端工程化**：删除死代码 `useSSEChat.ts`、残留 `frontend/index 2.html`；CI 新增 `frontend-build` job（`npm ci && npm run build`，含 vue-tsc 类型检查）。
- **核安全合规**：新增 `docs/nuclear_compliance.md`（HAF/HAD 对照自查 + 上线前补齐清单）；QA 新增 `QA_ALLOW_UNCITED_ANSWER` 开关（生产建议 false = 无引用不作答）。
- **仓库卫生**：`verify_*_e2e.py` 与 interview 手工测试脚本移出后端业务包到 `scripts/manual_tests/`；清理 `knowledge_base.py` 重复 import/logger；`qa.py` 历史接口复用 Orchestrator 缓存图；`orchestrator.py` `__main__` 去掉直调真实图调试代码；清理 205 行注释 print；补 `.gitignore` 与 `LICENSE`。
- **文档一致性**：`eval_report.md` 数据集路径改相对路径并重新生成；`industrialization.md` 测试数 65→66；去掉“面试 60 秒话术”措辞。

### v5 后仍诚实标注的边界

1. **真实 Agent 评测仍未跑出真实分数**——这是 7.1 → 8.3+ 的关键证据缺口，需要真实 DB/Milvus/DeepSeek/本地模型环境执行 `--mode agent --gate` 并重设阈值。
2. **前端无单元测试/ESLint**，CI 只做了 `npm run build` 类型检查；Docker 镜像构建未在 CI 实际执行。
3. **Redis 多实例、Postgres checkpointer、refresh_tokens 轮换**未在真实环境跑集成测试（本地无相关依赖/DB）。
4. **未做**：Alembic、覆盖率门禁、Playwright E2E、镜像构建验证、OTel OTLP、checkpoint TTL 清理、输出引用一致性（faithfulness）自动核验、按租户的 Redis 成本预算（当前预算为进程内）。


---

## 九、v6 复审整改（机制失灵 / 数据正确性 / 清理）

### P0 修复

1. **依赖补齐 + 导入冒烟**：`mcp>=1.2.0`、`duckduckgo-search>=6.0.0`、`langgraph-checkpoint-postgres`、`psycopg[binary,pool]` 写入 requirements；
   CI 新增 `import-smoke` job：`pip install -r requirements-light.txt && python -c "import backend.main"`。
2. **真实 LLM 故障纳入重试/熔断**：`retry.is_retryable_error()` 按模块名+类名+MRO+`__cause__` 链识别
   `openai.APITimeoutError/APIConnectionError/RateLimitError/InternalServerError` 与 httpx/httpcore 网络异常；
   `with_retry` 与 `stream_events` 统一使用；新增单测锁定（伪造 openai 模块异常）。
3. **总 deadline 可配置**：`RETRY_TOTAL_DEADLINE_SECONDS`（默认 60s，同步对话）与
   `RETRY_JOB_TOTAL_DEADLINE_SECONDS`（默认 900s，后台整图批改/审查，`run_job` 显式传入）。
4. **持久化与上传文件**：
   - 生产环境（`APP_ENV=production`）强制 `CHECKPOINT_BACKEND=postgres` 且初始化成功，否则启动失败；
     compose 默认 `CHECKPOINT_BACKEND=postgres`；
   - 新增 `backend/core/file_store.py`：上传文件落 `UPLOAD_DIR`（compose 挂共享卷 `/app/uploads`），
     任务 payload 只存业务 ID（`submission_id` / `review_id`），worker 按 ID 推导路径，不再把 /tmp 路径塞进 DB。
5. **纯 ASGI 可观测中间件**：重写 `ObservabilityMiddleware`（不再用 BaseHTTPMiddleware）：
   根 span 覆盖整个 SSE 流（直到响应体发送完），HTTP 耗时/状态码/trace 均为真实全程；
   `X-Trace-Id` 在 `http.response.start` 注入。
6. **Refresh 并发轮换宽限期**：`REFRESH_ROTATION_GRACE_SECONDS=30`，宽限期内旧 refresh 再次出现返回新令牌对而非判定泄露；
   `FOR UPDATE` + `UPDATE ... WHERE revoked_at IS NULL` CAS；前端 `navigator.locks` 跨标签页单飞 + 时间戳复用。
7. **成本治理旁路**：`unified_chat` 的 `_llm_route` 进入前设置 `current_agent=intent` / `current_tenant=租户`
   并做 800 token 预算预扣，路由消耗记到正确租户；路由 prompt 用 `wrap_untrusted` 包裹用户输入；
   `interview.exam_scope` 过入口护栏。
8. **考官确认**：`ModificationItem` Pydantic schema（`StrictInt`、`ge=0`、`le=1000`、comment 长度）；
   `apply_examiner_decision_node` 校验 `question_id` 归属、分数类型/范围并抛错；`publish_results_node` 全量 int 强制转换；
   用 `UPDATE ... WHERE status='pending_review' RETURNING` 原子占位替代会话级 advisory lock（失败回滚 `pending_review`）；
   前端评语修改不再被丢弃。
9. **答辩报告**：`save_report_node` 失败抛出并校验 `rowcount`，`report_saved` 标记驱动路由重试；
   删除失败时的伪造 60 分，改为抛出明确错误；`DimensionEval.score` / `InterviewReport.overall_score` 加 `ge=0, le=100`。
10. **OpReport**：`DimensionScore.score` 加 `ge=0, le=100`；PDF 文本 <200 字（疑似扫描件）直接抛 `FileParseError` 失败，不再带病评分。

### P1 修复

- **多租户隔离**：`/observability/traces*` 与 `/overview` 按管理员租户过滤（`set_trace_attribute` 在认证/编排/job span 写入租户）；
  token 预算快照按租户过滤；`delete_document_chunks(document_id, tenant_id)` 强制带租户；Milvus filter 值白名单校验（拒绝引号/反斜杠/空格）。
- **认证/账号**：同租户用户名唯一索引；登录 IP 维度 + IP+用户名双限流；禁用账号统一 401；`database_url` 对用户名/密码 URL 编码；
  `Dockerfile` 加 `--forwarded-allow-ips *`；前端退出登录调用 `POST /auth/logout`；生产弱 JWT 密钥 / CORS `*` 拒绝启动。
- **部署**：模型路径统一按项目根解析（`backend/core/paths.py`），修 Docker `/app/models` 挂载错位；
  CORS 空名单不再回落 `*`；nginx 加安全响应头、`/mcp/` 反代、`X-Forwarded-Proto`；Grafana 密码可配置；
  补 `frontend/public/favicon.svg`；清理 `.env.example` 死配置（Qwen/Langfuse/LLM_DAILY_LIMIT_PER_OPERATOR）。
- **会话/队列**：UnifiedChat 改 sessionStorage 每标签页独立 session（避免固定 thread 无限累积）；
  job 失败重试指数退避（`next_run_at`，5s→300s）；job 执行期间 60s 心跳刷新 `started_at`（长任务不被误判崩溃）；
  worker 每小时清理过期/已吊销 refresh token；新增 `nuke_job_enqueued_total` / `nuke_job_finished_total` 指标。
- **日志**：`_Logger` 老式 `%s` 占位符分支同样注入 `event/fields/trace_id` extra，JSON 模式不再丢字段。
- **前端**：SSE `error` 帧不再被同 try/catch 吞掉（流结束后提示并展示）；`answerModeLabel` 补充 `web_augmented/fallback/guardrail_blocked/insufficient_evidence`；
  LoginView 按状态码展示错误（429/403 不再一律"密码错"）；删除未使用的 `api/qa.ts`。
- **清理**：`backend/mcp` 开发脚本移入 `scripts/manual_tests/mcp/`；删 `review_hitl.py`、opreport `_get_graph`/threading 残留；
  `training_data.jsonl` 移 `scripts/`；`opreport.json` 移 `tests/fixtures/`；requirements 移除未使用 `pdfplumber/tenacity/pytest`；
  README 修订过期表述（模型、Langfuse、SSE、seed 脚本等）；`.ruff.toml`/CI 移除失效排除路径。

### v6 后仍诚实标注的边界

1. **真实 Agent 评测仍未跑出真实分数**（数据/阈值仍是 offline mock）。
2. 上传文件落本地共享卷（单机/共享卷可用），尚未迁 MinIO/对象存储；多实例需共享卷。
3. 并发闸门对节点内 fan-out（OpReport 6 路 / 安全月考 3 题并行）仍按 Agent 整单计数，非按单次 LLM 调用计数。
4. 单测仍以 core 工具为主，API/Agent 节点/前端集成测试覆盖不足；前端无 ESLint/单测（CI 仅 build）；
   Docker 镜像构建未在 CI 验证；Alembic、OTel、checkpoint TTL、Playwright、真实 Redis 多实例压测仍未做。
5. 建议删除清单中涉及产品决策的项（Orchestrator Pipeline、知识库待补充链路、KB MCP 定位）未删除，保留待决策。
