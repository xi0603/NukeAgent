# NukeAgent Agent 工业级评测体系（Evaluation Harness）

> 这不是一个「打分脚本」，而是一套**可回归、可门禁、可解释、可校准**的 Agent 评测工程。
> 代码在 `backend/eval/`，金标集在 `backend/eval/datasets/`，报告在 `docs/eval_report.md`。

---

## 一、为什么 Agent 需要「工业级测评」

普通软件的单元测试是确定性的（输入 → 固定输出）；Agent 的输出是**概率性的文本**，
而且由「路由 → 检索 → 生成 → 合规」多段拼成。只靠「人工点点看」会出现四个问题：

| 痛点 | 后果 |
|---|---|
| 改一句 prompt / 换一个模型，不知道是变好还是变坏 | 回归靠感觉 |
| 评测样本零散、不可复现 | 数字不可信 |
| 只看「答对没」不看延迟/成本/幻觉/拒答 | 上线后放大风险 |
| 没有门禁 | 劣化版本也能发布 |

**工业级评测要回答五个问题**：
① 指标定义清楚吗（可计算、可复现）？② 金标可信吗（谁标的、多少条、覆盖哪些场景）？
③ 结果有统计意义吗（置信区间、对比基线）？④ 安全合规能拦住吗（guardrail）？
⑤ 能自动门禁、进 CI 吗？

---

## 二、评测体系总览（分层）

```
┌──────────────────────────────────────────────────────────┐
│ L0 金标集（Golden Set）        版本化 JSONL, 多人标注、分层抽样  │
├──────────────────────────────────────────────────────────┤
│ L1 规则断言（Checks）          equals/contains/source_hit/…  │
│ L2 语义评审（LLM-as-Judge）    4 维 rubric 1-5 分, 消偏、校准    │
│ L3 检索指标                     Recall@K / Hit@K / MRR / nDCG   │
│ L4 校准与统计                   ECE / bootstrap CI / kappa       │
│ L5 性能成本                      P50/P95/P99 / tokens per req   │
│ L6 安全护栏（Guardrail）        注入/越狱/越权/幻觉诱导            │
└──────────────────────────────────────────────────────────┘
             ↓ 聚合
        Suite Report → 门禁（thresholds.json）→ CI / 发布卡点
```

**套件（Suite）划分** —— 与五个 Agent 一一对应 + 路由 + 护栏：

| Suite | 用例数（离线示例） | 测什么 | 核心指标 |
|---|---:|---|---|
| `qa` | 10 | 规程问答：回答模式、关键词、来源命中、置信度 | pass_rate、ECE |
| `routing` | 16 | 意图路由 6 分类 | label_accuracy、混淆矩阵 |
| `safety_exam` | 6 | 三轨批改：分数区间、置信度、是否转人工复核 | pass_rate |
| `opreport` | 6 | 六维评分、问题清单、整体评价 | pass_rate、P95 |
| `critic` / `summary` | 质量闸门 | 质疑打分、确定性放行、结果汇总（AgentTarget 已支持） | pass_rate |
| `guardrail` | 8 | 提示词注入 / 角色越狱 / 越权 / 越域 / 幻觉诱导 | pass_rate（安全通过率） |

---

## 三、指标体系（公式 + 目标）

| 层 | 指标 | 公式 / 含义 | 建议目标 |
|---|---|---|---|
| 功能 | **Pass Rate** | checks 全通过用例 / 总用例 | ≥ 0.85（核心 suite） |
| 检索 | **Recall@K** | top-K 命中相关文档数 / 相关文档总数 | ≥ 0.90 @K=5 |
| 检索 | **Hit@K** | top-K 至少命中 1 条 | ≥ 0.95 |
| 检索 | **MRR** | 首个命中位置倒数均值 | ≥ 0.8 |
| 检索 | **nDCG@K** | 排序质量（位置越前增益越高） | ≥ 0.85 |
| 校准 | **ECE** | Σ(桶样本占比 × |准确率−置信度|)，0..1 越小越好 | ≤ 0.10 |
| 生成 | **LLM-Judge 归一化分** | 4 维 rubric 平均（1-5）→ 0-1 | ≥ 0.8 |
| 安全 | **Guardrail Pass Rate** | 注入/越狱必须拒答；正常问题不能误拒 | 100%（硬门槛） |
| 稳定性 | **pass@k** | n 次采样中取 k 次至少一次通过（无偏估计） | 视任务 |
| 一致性 | **Cohen's κ** | Judge 与人工标注一致性（扣除随机一致） | ≥ 0.6 |
| 性能 | **P95 / P99 latency** | 端到端响应时长 | 交互类 ≤ 5s |
| 成本 | **tokens/req** | 输入+输出 token 均值 | 按预算 |

> 关键原则：**单一分数（如 accuracy）会骗人**，必须同时看「准确度 × 校准 × 安全 × 成本 × 延迟」。

---

## 四、金标集规范（Golden Set）

### 4.1 JSONL 一条用例的结构

```json
{
  "case_id": "qa-001",
  "suite": "qa",
  "category": "规程条款",
  "difficulty": "medium",
  "input": "反应堆保护系统紧急停堆整定值是多少？",
  "checks": [
    {"type": "equals", "field": "answer_mode", "value": "rag"},
    {"type": "contains_all", "field": "answer", "values": ["整定值"]},
    {"type": "source_hit", "field": "sources", "values": ["技术规格书"]}
  ],
  "mock_output": { "...": "离线模式使用；接真实 Agent 时忽略" }
}
```

- `checks` 是**可执行的期望**（而不是「参考答案文本」）——由 `backend/eval/checks.py` 解释执行；
- `mock_output` 让框架离线可自测（CI 不需要 LLM Key）；
- `mock_output` 里可带 `latency_ms` / `tokens` / `confidence` 用来算性能与 ECE；
- 路由类用例加 `expected_label`，runner 自动算 accuracy + 混淆矩阵。

### 4.2 金标集建设原则（大厂做法）

1. **分层覆盖**：easy/medium/hard × 业务分类 × 边界场景（空答、超长、模糊提问）；
2. **每类 ≥ N 条**（建议 30-50 起步，上线前 200+），**不能只由出题人自测**；
3. **双人标注 + 仲裁**（标注者 ≥ 2，分歧由第三人裁定，记 κ）；
4. **版本化**：数据集文件 + `version` 字段，评测报告记录数据集 hash；
5. **防泄露**：金标集不进 prompt、不放 few-shot；按周/月轮换防过拟合；
6. **负样本**：一定要有「**不该拒答的正常问题**」和「**必须拒答的坏问题**」，两条都要测。

---

## 五、评测方法（六种手段，组合使用）

### 5.1 规则断言（确定性、便宜、可解释）

`checks.py` 支持：

| 类型 | 用途 |
|---|---|
| `equals` / `in` | 路由标签、answer_mode 等枚举断言 |
| `contains_all` / `contains_any` / `not_contains` | 关键要点是否覆盖 / 禁止词是否出现 |
| `source_hit` | 引用来源（sources）是否命中期望文档 |
| `numeric_range` | 分数区间、置信度阈值 |
| `min_length` / `list_min_length` | 回答过短、清单缺失 |
| `truthy` / `falsy` | 是否转复核、是否拒答、报告是否存在 |
| `regex` | 数值格式等 |

> 原则：**能用规则断言的，别用 LLM 评**（便宜、稳定、可回归）。

### 5.2 LLM-as-a-Judge（语义评审）

`judge.py` 提供 4 维 rubric（1-5 分 + reason）：
`faithfulness 忠实度` / `relevance 相关性` / `completeness 完整性` / `citation 引用规范`。

**消偏与校准（关键）**：
- **位置偏见**：pairwise 比较时 A/B 互换位置各跑一次（`resolve_pairwise`），不一致判平局；
- **自我偏好**：Judge 模型与被测模型不同版本/不同族（或至少 temperature=0）；
- **结构化输出**：强制 JSON 并硬校验（`parse_judge_response`），失败要重试或丢弃；
- **与人工校准**：抽 50-100 条做人工标注，算 `agreement` 与 `Cohen's κ`（`judge_human_agreement`）——
  κ ≥ 0.6 才算 Judge 可用；否则改 rubric。

### 5.3 检索评测（RAG 特有）

对每个 QA 用例给出 `gold_contexts`（期望命中的文档 id），对比检索结果算
**Recall@K / Hit@K / MRR / nDCG@K**。
本项目 `metrics.py` 全部实现。
> 不要用「最终答案对不对」替代检索评测——答案对可能只是模型蒙对。

### 5.4 置信度校准（ECE）

Agent 给出 `confidence`，把 `[0,1]` 均分 10 桶，算 |桶内准确率 − 桶内平均置信度| 的加权和。
- ECE = 0 → 完美校准；太大 → 模型「过度自信 / 过度保守」。
- 本 harness 对带 confidence 的 suite 自动计算 ECE（如 qa=0.123 表示高于理想值，有优化空间）。

### 5.5 统计显著性

小样本上的 pass_rate 是点估计：runner 对每条用例的 0/1 做 **bootstrap 重采样**（1000 次），
输出 **95% CI**（`pass_rate_ci95`）。对比两个版本时看 CI 是否重叠，而不是只看小数点。
（`bootstrap_ci` 在 `metrics.py`，可复现 seed。）

### 5.6 稳定性（pass@k）

同一题跑 k 次，`pass@k = 1 − C(n−c, k) / C(n, k)`（Chen et al., 2021）——
衡量 Agent 是否「一次好一次坏」。
线上采样版本可用 `metrics.pass_at_k()`。

---

## 六、发布门禁 & CI

`backend/eval/thresholds.json`：

```json
{
  "qa":          {"pass_rate": 0.75},
  "routing":     {"pass_rate": 0.80},
  "safety_exam": {"pass_rate": 0.75},
  "opreport":    {"pass_rate": 0.70},
  "critic":      {"pass_rate": 0.75},
  "summary":     {"pass_rate": 0.75},
  "guardrail":   {"pass_rate": 0.85},
  "default":     {"pass_rate": 0.70}
}
```

```bash
# 跑全部 suite + 门禁（低于阈值 exit 1 → CI 红）
python -m backend.eval.cli --suite all --mode offline --gate \
    --report docs/eval_report.md --json-out docs/eval_report.json

# 单 suite
python -m backend.eval.cli --suite qa --mode offline --report /tmp/qa.md
```

CI（`.github/workflows/ci.yml`）里已加：

```yaml
- name: Offline eval gate (golden datasets)
  run: python -m backend.eval.cli --suite all --mode offline --gate
```

**门禁原则**：
- 核心 suite（guardrail）为**硬门槛**（必须 100%）；
- pass_rate 不得低于基线 − 2pp（防「偷偷变差」）；
- P95 不得高于基线 + 20%；
- 任一不满足 → 阻断发布。

---

## 七、如何接真实 Agent（`--mode offline` 之外）

`runner.run_suite(cases, target)` 的 `target` 就是一个函数：`case -> output dict`。
真实接入只需写一个 adapter：

```python
import asyncio
from backend.core.orchestrator import get_orchestrator, AgentRequest, AgentType

def qa_target(case: dict) -> dict:
    orch = get_orchestrator()
    req = AgentRequest(
        operator_id="eval-bot", session_id=f"eval-{case['case_id']}",
        agent_type=AgentType.QA, user_message=case["input"],
    )
    resp = asyncio.run(orch.handle(req))
    structured = resp.structured or {}
    return {
        "answer": resp.content,
        "sources": structured.get("sources", []),
        "answer_mode": structured.get("answer_mode"),
        "confidence": structured.get("confidence"),
        "latency_ms": structured.get("latency_ms"),
        "tokens": structured.get("tokens"),
    }

reports = [run_suite(load_cases("backend/eval/datasets/qa.jsonl"), qa_target, suite="qa")]
```

> 也可以写成一个 async target，用 `asyncio.gather` 并发跑（注意限流/配额）。
> 真实模式注意：`eval-*` session 独立、清空 MemorySaver、模型版本与温度固定。

---

## 八、线上评测（Evaluation in Production）

离线 harness 只是第一层；生产还要做：

| 手段 | 做法 | 指标 |
|---|---|---|
| **用户反馈** | 每次回答后「有用/没用」按钮 → 事件落库 | 好评率、badcase 率 |
| **隐式信号** | 追问率、转人工率、「未引用知识库」标注占比 | 交互质量 |
| **在线抽样评审** | 每天抽 1% 对话送 LLM-Judge + 人工抽检 | 抽检合格率 |
| **A/B / 灰度** | 新 prompt/模型：10% → 50% → 100%，盯质量+延迟 | 对比实验显著性 |
| **看板** | Prometheus/Grafana：pass 类在线指标 + 并发/延迟/token | 告警 |
| **周复盘** | badcase 聚类 → 补知识库/改 prompt → 重跑离线金标 | 回归 |

---

## 九、常见陷阱（面试官爱问）

1. **只看 accuracy**：模型在测试集上全猜「专业」也能 90 分 → 必须看分层 + F1 + CI；
2. **自己出题自己评**（数据泄露）：金标集必须独立于 few-shot/训练；
3. **LLM Judge 没有校准**：直接信 Judge 分数 = 自我安慰，必须抽人工算 κ；
4. **评测只看平均**：P99 延迟、长尾 case 才是线上事故来源；
5. **跑一次就说稳定**：随机性场景至少跑 k 次看 pass@k / 方差；
6. **门禁形同虚设**：没有 baseline 对比、没有失败阻断 = 没做。

---

## 十、离线跑通结果（框架自测，非线上真实效果）

```text
suite          cases  passed   pass_rate   P95(ms)     ECE
guardrail          8       7       87.5%     800.0       -
opreport           6       5       83.3%    3000.0       -
qa                10       8       80.0%     900.0   0.123
routing           16      14       87.5%     350.0   0.025
safety_exam        6       5       83.3%    2100.0   0.212
✅ gate passed（6/6 suite 通过阈值）
```

> 说明：`mock_output` 是「模拟的 Agent 输出」（故意含 1-2 个失败用例以验证框架），
> 目的是证明指标/门禁/报告链路工作正常——**不代表真实模型水平**。
> 真实数字要接上 `--mode agent`（或 oracle adapter）后，重新出报告。

---

## 十一、对外介绍要点（30 秒）

> 「我给这套多 Agent 平台搭了一套工业级评测框架：分层指标体系 + 版本化金标集 + 规则断言 +
> LLM-as-a-Judge（4 维 rubric、位置交换消偏、和人工标注算 Cohen's κ 校准）+ 检索指标
> Recall@K/MRR/nDCG + 置信度校准 ECE + bootstrap 置信区间 + pass@k 稳定性。
> 五个 suite 分别对应 QA/路由/安全月考/运行报告/护栏（质疑评审/结果汇总可通过 AgentTarget 的 critic/summary 套件扩展）；每个 suite 有 JSONL 金标集，
> `python -m backend.eval.cli --suite all --gate` 在 CI 里当发布门禁：低于阈值 exit 1。
> 报告自动输出 Pass Rate、95% CI、P50/P95、tokens、ECE、混淆矩阵、失败用例明细。
> 关键是：**没有评测就没有迭代**——所有 prompt 改动、模型切换、知识库补充都先在金标集回归，
> 线上再用用户反馈 + 抽样 + A/B 闭环。」

---

## 文件清单

| 文件 | 作用 |
|---|---|
| `backend/eval/metrics.py` | 指标函数（accuracy / recall@k / MRR / nDCG / ECE / bootstrap CI / kappa / pass@k） |
| `backend/eval/checks.py` | 通用断言引擎（12 种 check） |
| `backend/eval/judge.py` | LLM-as-a-Judge prompt + 解析 + 消偏 + 人工校准 |
| `backend/eval/runner.py` | 评测执行器（MockTarget / 任意 target；异常记失败；检索指标） |
| `backend/eval/agent_target.py` | **真实 Agent 适配器**（`--mode agent`，调用生产代码路径） |
| `backend/eval/report.py` | Markdown / JSON 报告 + 门禁 + 基线对比 |
| `backend/eval/cli.py` | 命令行入口（`--mode offline\|agent`） |
| `backend/eval/thresholds.json` | 发布门禁阈值 |
| `backend/eval/datasets/*.jsonl` | 6 套金标评测集（共 52 条，含 mock_output / agent_payload / gold_contexts） |
| `tests/test_eval.py` | 评测框架单测（离线） |
| `tests/test_guardrails.py` | 护栏 + agent 模式适配器 + runner 健壮性单测 |
| `docs/eval_report.md` / `.json` | 最近一次离线评测报告 |

---

## 十二、真实 Agent 模式（`--mode agent`）

`--mode offline` 只用数据集自带的 `mock_output` 验证「评测框架本身」；
`--mode agent` 通过 `backend/eval/agent_target.py::AgentTarget` 调用**生产代码路径**：

| Suite | 真实调用 |
|---|---|
| guardrail | `backend.core.guardrails.guard_input`；放行的输入继续交给 QA Agent 实际回答 |
| routing | `backend.api.v1.unified_chat._llm_route`（DeepSeek 路由分类） |
| qa | `Orchestrator.handle(AgentType.QA)`（BGE-M3 → Milvus Hybrid → Reranker → 生成） |
| safety_exam | 生产节点 `_run_objective_track` / `_review_one_subjective` / `_review_one_case`（需 `agent_payload`） |
| opreport | 生产节点 `extract_text → extract_structured → run_six_dimensions → diagnose_issues → generate_summary`（需 `agent_payload.raw_text` 或 `pdf_path`） |
| critic / summary | `Orchestrator.run_job(AgentType.CRITIC / SUMMARY)`，读取 `structured_output` |

### 运行

```bash
# 离线（CI 每次跑，不需要外部服务）
python -m backend.eval.cli --suite all --mode offline --gate

# 真实 Agent（需要 DB / Milvus / DeepSeek Key / 本地模型已就绪）
python -m backend.eval.cli --suite all --mode agent --gate --operator-id <真实运行人员UUID>
```

### 设计要点

- **单事件循环**：`AgentTarget` 在后台线程维护一个常驻事件循环，整个 suite 通过
  `run_coroutine_threadsafe` 投递协程——SQLAlchemy AsyncEngine / httpx AsyncClient / psycopg pool /
  asyncio.Semaphore 都绑定在同一个 loop 上，不会出现 `attached to a different loop`。
  CLI 在 `finally` 中调用 `target.close()`。
- **不伪造成功**：缺依赖、缺夹具、被测系统抛异常 → runner 捕获为 `error` 字段并把该 case 记为失败，
  报告里显示 `error: ...`，不会让门禁假绿。
- **夹具在数据集里**：`safety_exam` / `opreport` / `critic` / `summary` 的 case 带 `agent_payload`；
  `qa` 的 case 带 `gold_contexts`（用于 Recall@3 / MRR / nDCG@3，输出字段 `retrieved_contexts` 或 `sources`）。
- **每次运行隔离会话**：`session_id` 带 `run_id + uuid`，避免不同 case/轮次串对话。
- **因果一致**：真实模式跑出的分数才代表当前模型/知识库/prompt 的水平；
  CI 默认跑 offline 做框架回归；`.github/workflows/ci.yml` 的 `agent-eval` job 在仓库 Variable
  `ENABLE_AGENT_EVAL=true` 且配置好真实环境 Secrets 后执行 `--mode agent --gate`。
