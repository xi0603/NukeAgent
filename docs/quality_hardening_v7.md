# NukeAgent v7 质量与安全加固（Agent 质量闭环）

> 在准生产加固（v1–v6）基础上，补齐「Agent 输出质量」这条闭环：
> **Generate → Verify → Repair** 的答案级引用一致性校验、路由置信度策略、
> Prompt 版本注册表、审计哈希链、Trace 头校验与属性防覆盖。
> 新增能力均为纯标准库实现（可离线单测），不新增外部服务依赖。

---

## 一、改动总览

| 文件 | 类型 | 作用 |
|---|---|---|
| `backend/core/groundedness.py` | 新增 | **答案级引用一致性校验器**：词面覆盖度 + 数值支撑度 + 来源引用，确定性规则、零 LLM 调用 |
| `backend/agents/qa/nodes.py` | 修改 | 新增 `verify_groundedness_node` / `repair_answer_node`；`generate_rag_node` 输出 `answer_body`（不含来源页脚），消息历史统一由 verify 落盘 |
| `backend/agents/qa/graph.py` | 修改 | QA 图新增 Verify / Repair 节点与条件边：`generate_rag → verify_groundedness →(repair) repair_answer → verify_groundedness → save_memory` |
| `backend/agents/qa/state.py` | 修改 | 新增 `answer_body / groundedness / repair_attempted / verify_decision` |
| `backend/agents/qa/prompts.py` | 修改 | 新增 `RAG_REPAIR_PROMPT`；8 个 prompt 注册进 Prompt 注册表 |
| `backend/core/route_policy.py` | 新增 | 路由策略纯函数：label 枚举校验 / 置信度 clamp / 低置信度转 clarify |
| `backend/api/v1/unified_chat.py` | 修改 | 路由改**结构化输出** `{label, confidence, reason}`（失败回退 JSON 解析）；低置信度转 clarify；`router.intent` prompt 注册；SSE `meta` 携带最终 `answer` 与 `groundedness` |
| `backend/api/v1/qa.py` | 修改 | 流式路径回填 `verify_groundedness` 后的最终答案（`meta.answer`）与 `groundedness` |
| `backend/core/prompt_registry.py` | 新增 | **Prompt 版本注册表**：name + version + 内容 SHA256 指纹；同版本改内容 fail-fast；`bind_prompt_to_trace` 写入 span |
| `backend/agents/{safety_exam,opreport,interview}/prompts.py` | 修改 | 全部业务 prompt 注册（version=1，指纹由内容计算） |
| `backend/core/observability.py` | 修改 | 新增指标 `nuke_qa_groundedness_total` / `nuke_qa_groundedness_coverage` / `nuke_router_decisions_total`；`set_span_attribute`；`set_trace_attribute` 禁止覆盖已有非空属性（防 X-Trace-Id 伪造导致的租户属性污染） |
| `backend/core/middleware.py` | 修改 | `X-Trace-Id` 白名单校验（`^[A-Za-z0-9_-]{8,64}$`），非法值丢弃并生成新的 |
| `backend/core/audit.py` | 修改 | **审计哈希链**：`entry_hash = sha256(prev_hash + canonical(payload))`；`pg_advisory_xact_lock` 串行化；`verify_audit_chain()` 可重算定位断点；旧库自动降级普通写入 |
| `backend/db/migrations.py` / `scripts/init_db.sql` | 修改 | `audit_logs` 增加 `seq / prev_hash / entry_hash` 列与索引（幂等 DDL） |
| `backend/api/v1/observability.py` | 修改 | 新增 `GET /audit/verify`（admin）；`/overview` 返回当前 prompt 版本快照 |
| `backend/config.py` / `.env.example` | 修改 | 新增 `router_confidence_threshold / groundedness_*`；`qa_allow_uncited_answer` 默认改为 `false`（核电 fail-safe）；`CHECKPOINT_BACKEND` 模板默认 `postgres` |
| 前端 `UnifiedChatView.vue` / `QAChatView.vue` | 修改 | `meta.answer` 覆盖流式正文；新增 `rag_unverified` 标签（⚠️ 引用未验证） |
| `tests/test_quality_v7.py` | 新增 | 18 个离线单测：groundedness / route_policy / prompt_registry / trace 加固 / 审计哈希链 |

---

## 二、QA：Generate → Verify → Repair 答案级引用校验

### 1. 为什么需要
RAG 的信任问题不在「检索不到」，而在「检索到了但模型仍然外推 / 编数值 / 不引用」。
v6 之前只有「reranker 置信度」这一道**检索层**门，没有对**回答文本**本身的校验。

### 2. 校验器（`backend/core/groundedness.py`，纯规则、零 token）
三个信号：

| 信号 | 计算 | 含义 |
|---|---|---|
| `coverage` | 回答正文（去空白/标点后）的字符 bigram 与「参考 chunk + 来源名」bigram 的命中率 | 词面支撑度 |
| `numeric_support` | 回答里的数值能在参考内容中原样找到的比例 | **核电数值必须可溯源** |
| `citation` | 回答正文是否点名了来源（`source_name` 按 `>` 分段匹配） | 引用可读性 |

判定：`grounded = coverage ≥ 0.35 且 numeric_support ≥ 0.8 且 (citation_ok 或 coverage ≥ 0.55)`；
阈值可通过 `GROUNDEDNESS_MIN_COVERAGE / GROUNDEDNESS_MIN_NUMERIC_SUPPORT` 配置（建议用金标集校准）。

### 3. 图拓扑（显式 Verify / Repair 节点）
```
generate_rag ──► verify_groundedness ──(pass / degraded)──► save_memory ──► END
                        │  ▲
                  (repair)│  │
                        ▼  │
                   repair_answer
```
- `verify_groundedness_node`：确定性校验（不调 LLM）；记录 Prometheus 指标与节点 span 属性
  （`groundedness.grounded / coverage / score`）；通过则**由本节点**写入最终 `AIMessage`。
- `repair_answer_node`：未通过时用非流式 LLM 按 `RAG_REPAIR_PROMPT` 严格重生成一次
  （非流式避免 repair token 混入前端已累积的流式正文），重生成失败不抛断图，标记 `repair_attempted`。
- 二次仍不通过 → **显式降级**：`answer_mode = "rag_unverified"`，正文加橙色警告并保留参考来源；
  前端显示「⚠️ 引用未验证」标签。**绝不静默放行、也不编造分数/引用。**

### 4. 流式一致性
`verify_groundedness` 的 `on_chain_end` 输出携带最终 `answer` / `structured_output`，
`/api/v1/chat/stream` 与 `/api/v1/qa/chat/stream` 的 `meta` 事件新增 `answer` 与 `groundedness` 字段；
前端收到 `meta.answer` 时用它覆盖已流式累积的正文 —— 流式 UX 与最终校验结果一致。

---

## 三、路由置信度策略（`route_policy` + 结构化输出）

- LLM 路由改为 `get_structured_llm("intent", RouteDecision)`：
  `RouteDecision{label: str, confidence: float[0,1], reason: str(≤300)}`（function calling）；
  网关不支持 structured output 时自动退回「提示词 JSON + json.loads」。
- `backend/core/route_policy.py` 纯函数策略：
  - 非法 label → 回退 `qa`
  - confidence → clamp 到 `[0,1]`（NaN → 0）
  - 非 `clarify` 且 confidence < `ROUTER_CONFIDENCE_THRESHOLD`（默认 0.6）→ 转 `clarify` 追问
    （原因写入 reason，保留原判断）；**宁可追问，不静默路由错 Agent**。
- 指标：`nuke_router_decisions_total{label,result}`（routed / clarify / fallback_error）。
- 前端路由卡片展示真实置信度（不再是写死的 0.85）。

---

## 四、Prompt 版本注册表

- `register_prompt(name, version, template)` 计算 SHA256 指纹（12 位）。
  - 同 name + 同 version + 内容变了 → **抛 ValueError（fail-fast：改 prompt 必须升 version）**
  - 同 name + 新 version → 覆盖升级。
- 注册范围：QA 8 个（含 `qa.rag_repair`）、SafetyExam 5 个、OpReport 5+6 维度、Interview 10+2、
  `router.intent`（共 37 个 prompt）。
- `bind_prompt_to_trace(name)` 把 `prompt.name / prompt.version / prompt.fingerprint`
  写到当前 span（QA 生成节点、router）；`/api/v1/observability/overview` 返回 `prompts` 快照。
- 意义：prompt 变更可追溯、可与金标集/评测报告对照回归、可回滚。

---

## 五、审计哈希链 + Trace 加固

### 审计哈希链
- 表结构：`audit_logs.seq BIGSERIAL / prev_hash / entry_hash`（`migrations.py` 幂等补列 + `init_db.sql` 同步）。
- 写入：`pg_advisory_xact_lock(hashtext('nuke_audit_chain'))` 串行化 → 读上一条 `entry_hash`
  （无则 `GENESIS`）→ `entry_hash = sha256(canonical({prev, tenant_id, user_id, event, resource, detail}))`
  → 一条 INSERT 完成。并发下链不分叉；任何字段被改都会改变哈希。
- 校验：`verify_audit_chain()` 顺序重算，返回 `{ok, checked, unchained, broken_at, reason}`；
  API：`GET /api/v1/observability/audit/verify`（admin）。
- 兼容：旧库无新列 / 写入失败 → 自动退回普通写入并 `audit.event_unchained` 告警（不阻断业务）；
  `unchained` 计数在 verify 中可见。

### Trace 加固
- `X-Trace-Id` 只接受 `[A-Za-z0-9_-]{8,64}`，非法值丢弃重新生成（防任意字符串注入 trace / 日志 / 指标）。
- `set_trace_attribute` 对已存在的非空属性**只读不覆盖**：客户端复用/伪造 trace_id 也无法改写
  `tenant_id` 等租户归属属性。

### 配置默认值（fail-safe）
- `qa_allow_uncited_answer` 默认 `False`：低置信度且无 Web 依据时返回 `insufficient_evidence`（无引用不作答）。
- `.env.example` 的 `CHECKPOINT_BACKEND=postgres`：与 `APP_ENV=production` 的强制要求、compose 一致，
  修复「按 README 默认配置 compose 起不来」的问题。

---

## 六、验证

```bash
# 69 个原有单测 + 18 个新增单测 = 87 tests OK（Python 3.11，requirements-ci.txt）
python -m unittest discover -s tests
# 新模块离线自测
python backend/core/groundedness.py
python backend/core/route_policy.py
python backend/core/prompt_registry.py
python backend/core/audit.py
```

新增指标：
- `nuke_qa_groundedness_total{result="grounded|ungrounded"}`
- `nuke_qa_groundedness_coverage`（histogram）
- `nuke_router_decisions_total{label,result}`

---

## 七、边界（诚实标注）

1. groundedness 是**确定性词面+数值校验**（非语义蕴含模型），对高度改写的同义回答可能偏严；
   阈值 0.35 / 0.8 是初始值，需用真实金标集校准（`--mode agent` 跑出基线后）。
2. repair 阶段为单次重生成；如模型服务整体不可用，走 `repair_answer.failed` → 显式降级路径。
3. 审计哈希链只保证「链内可检测」，防删改/插队依赖 `seq` 连续；对抗有权直接改库+重算全链的攻击
   仍需外部 WORM 存储 / 定期锚定（roadmap）。
4. Prompt 注册表只在进程内生效（导入期注册）；跨进程持久版本历史需落库（roadmap）。
