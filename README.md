# NukeAgent — 核电运行场景的 AI 多智能体辅助平台

> 面向核电厂运行与培训的 AI 原生辅助系统。  
> 基于 **LangChain 1.2.10 + LangGraph 1.0.9 + FastAPI** 构建，核心大模型为 **DeepSeek-V3（deepseek-chat）**。

---

## 项目背景

核电厂运行与培训部门每天面对四类重复性高、耗费人力且对安全敏感的业务：

| 场景 | 痛点 |
|------|------|
| 规程答疑 | 运行规程/技术规格书问题反复出现，培训工程师精力有限 |
| 安全月考 | 量大、主观题评分容易不一致 |
| 运行报告审查 | 考官无暇逐份精读评分 |
| 执照答辩 | 缺少随时可陪练并给出专业反馈的「考官」 |

NukeAgent 将这四类业务分别封装为独立的 AI Agent，每个 Agent 融合了核电运行规程与安全知识、内置了完整业务流程、并配备了工程化容错机制。

---

## 四大核心 Agent

| Agent | 业务能力 | 核心技术范式 |
|-------|---------|------------|
| **规程知识问答（QA）** | 基于核电运行规程/技术规格书/核安全法规知识库实时答疑 | RAG 混合检索 + BGE-M3 + Reranker 精排 + SSE 流式 |
| **安全生产月考试考核（Safety Exam）** | 自动批改选择/判断/简答/案例分析题 | 三轨并行批改 + HitL 考官确认环 |
| **运行报告审查（OpReport）** | 六维度评分并给出改进建议 | PDF 解析 + 结构化抽取 + 多维度并行评分 |
| **操纵员执照答辩（Interview）** | 五阶段全程执照答辩陪练 | 状态机对话 + Think Tool 双轨质量评估 |

四个 Agent 之上由 **Orchestrator 编排层**统一做意图路由与多 Agent 串联 Pipeline。

---

## 技术栈

| 层面 | 选型 |
|------|------|
| 开发语言 | Python 3.11（严格锁定） |
| Web 框架 | FastAPI + SSE-Starlette |
| Agent 框架 | LangChain 1.2.10 + LangGraph 1.0.9 |
| 主力大模型 | DeepSeek-V3（deepseek-chat，全部 Agent 统一经 `LLMFactory` 取模型）|
| 向量数据库 | Milvus |
| 关系数据库 | PostgreSQL + SQLAlchemy（全异步）|
| 缓存 | Redis |
| 对象存储 | MinIO（Milvus 依赖；应用上传文件落在 `UPLOAD_DIR` 共享卷）|
| 嵌入模型 | BGE-M3（进程内，dense + sparse 双输出）|
| 精排模型 | BGE-Reranker-large（进程内）|
| 意图分类 | MiniLM-L6-v2（进程内）|
| 前端 | Vue3 + TypeScript + Element Plus |

> BGE-M3、BGE-Reranker、MiniLM **三个本地模型均为进程内调用**，无需单独起服务，启动时随后端进程并行预热。

---

## 系统架构

```
┌─────────────────────────────────────────────────┐
│              前端层   Vue3 SPA (:3000)            │
└────────────────────┬────────────────────────────┘
                     │ HTTP / SSE
┌────────────────────▼────────────────────────────┐
│            API 层   FastAPI (:8000)              │
│          JWT 鉴权 / SSE 流式 / 文件上传            │
└────────────────────┬────────────────────────────┘
                     │
┌────────────────────▼────────────────────────────┐
│          编排层   Orchestrator                   │
│    MiniLM 意图识别 → 单 Agent 路由 / Pipeline     │
└──────┬───────────┬───────────┬───────────┬──────┘
       │           │           │           │
  ┌────▼───┐  ┌───▼────┐  ┌───▼────┐  ┌───▼──────┐
  │  QA    │  │ Safety │  │OpReport│  │Interview │  ← LangGraph StateGraph × 4
  │ Agent  │  │  Exam  │  │ Agent  │  │  Agent   │
  └────────┘  └────────┘  └────────┘  └──────────┘
                       公共层
       ├── LLM Factory（DeepSeek API 统一封装）
       ├── BGE-Reranker / MiniLM / MemorySaver
       └── MCP Server（知识库检索 + Web 搜索）
                     │
┌────────────────────▼────────────────────────────┐
│   数据层   PostgreSQL · Redis · Milvus · MinIO   │
└─────────────────────────────────────────────────┘
```

---

## 环境要求

- Python **3.11**（严格锁定，不兼容其他版本）
- Conda（推荐用于环境隔离）
- Docker & Docker Compose
- DeepSeek API Key

---

## 快速开始

### 1. 克隆项目 & 创建环境

```bash
git clone <repo-url>
cd NukeAgent

conda create -n nuke_agent python=3.11 -y
conda activate nuke_agent
pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
cp .env.example .env.local
```

打开 `.env.local`，填写必填项：

```ini
DB_USER=your_db_user
DB_PASSWORD=your_db_password
DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxx
JWT_SECRET_KEY=any-random-secret-string
```

### 3. 启动基础设施

```bash
docker-compose --env-file .env.local up -d postgres etcd minio milvus attu
```

### 4. 初始化数据（首次运行）

```bash
python scripts/init_milvus.py       # 创建 Milvus Collection
python scripts/seed_data.py         # 写入测试用户
python scripts/seed_safety_exam.py  # 写入安全生产月标准考核卷
```

### 5. 验证环境

```bash
python check_env.py
```

### 6. 启动后端

```bash
# 在项目根目录（NukeAgent/）下执行
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

### 7. 启动前端

```bash
cd frontend
npm install
npm run dev
```

---

## 服务端口

| 服务 | 端口 | 说明 |
|------|------|------|
| FastAPI 后端 | **8000** | REST + SSE 接口，`/docs` 查看 Swagger |
| Vue3 前端 | **3000** | 运行人员 / 考官 / 管理员界面 |
| PostgreSQL | **5433** | 宿主机 5432 已占用，隔离到 5433 |
| Redis | **6380** | 预留（当前 compose 未启用） |
| MinIO API | **9002** | 宿主机 9000 已占用 |
| MinIO 控制台 | **9003** | 对象存储管理 |
| Milvus | **19531** | 宿主机 19530 已占用 |

> 所有连接配置统一从 `.env.local` 读取，**禁止硬编码端口号**。

---

## 访问地址 & 测试账号

| 地址 | 说明 |
|------|------|
| http://localhost:3000 | 前端应用 |
| http://localhost:8000/docs | FastAPI 接口文档（Swagger） |
| http://localhost:9003 | MinIO 控制台 |

| 角色 | 密码 |
|------|------|
| operator（运行人员） | Operator@123456 |
| examiner（考官/培训工程师） | Examiner@123456 |
| admin（管理员） | Admin@123456 |

---

## 目录结构

```
NukeAgent/
├── backend/
│   ├── main.py                  # FastAPI 入口 & lifespan（模型预热 + DB 迁移）
│   ├── config.py                # pydantic-settings 配置（从 .env.local 读取）
│   ├── dependencies.py          # JWT 鉴权依赖注入
│   ├── api/v1/                  # 路由：qa / safety_exam / opreport / interview / auth
│   ├── agents/                  # 四大 Agent
│   │   ├── qa/                  # 规程知识问答（graph / nodes / state / prompts）
│   │   ├── safety_exam/         # 安全生产月考试考核
│   │   ├── opreport/            # 运行报告审查
│   │   └── interview/           # 操纵员执照答辩
│   ├── core/
│   │   ├── llm_factory.py       # LLM 统一工厂（DeepSeek via OpenAI 兼容接口）
│   │   ├── orchestrator.py      # 编排器（意图路由 + Pipeline）
│   │   ├── knowledge_base.py    # BGE-M3 向量检索
│   │   ├── reranker.py          # BGE-Reranker 精排
│   │   ├── memory.py            # MemorySaver 对话记忆管理
│   │   └── retry.py             # 三层兜底重试
│   ├── db/migrations.py         # 启动时自动执行的幂等 DDL 补丁
│   └── mcp/                     # MCP Server（知识库检索 + Web 搜索）
├── frontend/src/
│   ├── views/                   # 页面（qa / safety-exam / opreport / interview / login）
│   ├── api/                     # HTTP 客户端封装
│   └── stores/                  # Pinia 状态管理
├── models/                      # 本地模型权重（.gitignore，需下载）
│   ├── reranker/bge-reranker-large/
│   ├── classifier/all-MiniLM-L6-v2/
│   └── embedding/bge-m3/
├── scripts/
│   ├── init_milvus.py           # 初始化向量集合
│   ├── seed_data.py             # 填充测试用户
│   ├── seed_safety_exam.py      # 填充安全生产月标准考核卷
│   └── build_knowledge_base.py  # 导入规程知识库文档
├── requirements.txt
├── docker-compose.yml
└── .env.local
```

> 本地模型权重（BGE-M3 / BGE-Reranker / MiniLM）请从 HuggingFace 下载至 `backend/models/` 对应目录，或在 `.env.local` 中配置对应路径。

---

## 知识库导入

首次使用或知识库重建后，需手动导入规程文档：

```bash
# 重建 Milvus Collection
python scripts/init_milvus.py

# 导入规程文档（支持 PDF / Markdown）
python scripts/build_knowledge_base.py --file <文档路径> --course_id <规程分类UUID>
```

> `course_id` 字段承载核电知识域分类（运行规程 / 技术规格书 / 核安全法规 / 辐射防护 / 应急计划 / 培训教材）。

---

## 容错机制

系统内置三层兜底，任何情况下用户都能拿到响应：

| 层级 | 触发条件 | 处理方式 |
|------|---------|---------|
| 第一层：自动重试 | 网络抖动 / LLM 超时（含 OpenAI SDK 异常） | 指数退避 + 抖动重试，最多 2 次；带熔断与总 deadline |
| 第二层：Agent 降级 | 重试后仍失败 | 问答直答 / 批改标记人工复核 / 运行报告给格式提示 / 答辩给基础反馈 |
| 第三层：系统兜底 | 所有降级均失败 | 友好提示 + 已完成结果持久化 + 错误记录 |

---

## 质量与安全（v7 加固 · 详见 `docs/quality_hardening_v7.md`）

| 能力 | 说明 |
|------|------|
| **答案级引用一致性校验** | QA 图新增 `verify_groundedness → repair_answer`：词面覆盖度 + 数值支撑度 + 来源引用三重校验；未通过严格重生成一次，仍不通过显式降级 `answer_mode=rag_unverified`（⚠️ 引用未验证），不静默放行 |
| **路由置信度** | LLM 路由返回结构化 `{label, confidence, reason}`；低置信度（< 0.6）转 clarify 追问，不静默路由错 Agent |
| **Prompt 版本注册表** | 37 个 prompt 带 version + SHA256 指纹；同版本改内容 fail-fast；`prompt.name/version/fingerprint` 写入 trace span，`/observability/overview` 可查 |
| **审计哈希链** | `audit_logs` 每条记录带 `prev_hash/entry_hash`（`pg_advisory_xact_lock` 串行化）；`GET /api/v1/observability/audit/verify` 可重算定位篡改点 |
| **Trace 加固** | `X-Trace-Id` 白名单校验；trace 属性只读不覆盖（防伪造 trace id 污染租户归属） |
| **fail-safe 默认值** | `QA_ALLOW_UNCITED_ANSWER=false`（无引用不作答）；`.env.example` 的 `CHECKPOINT_BACKEND=postgres` 与 production 强制要求一致 |

---

## 常见问题

**Q: 后端启动报 `extra inputs are not permitted`**

`.env.local` 中保留旧字段没有问题，`config.py` 已设置 `extra = "ignore"` 自动忽略。

**Q: Milvus 连接超时**

确认 etcd 和 milvus-standalone 容器均已 healthy：

```bash
docker-compose ps | grep -E "milvus|etcd"
```

**Q: 前端 SSE 无流式效果**

SSE 接口默认走同源 `/api/v1/...`（开发经 Vite proxy，容器经 nginx `/api/` 反代，均关闭缓冲）；即使直连后端 `http://localhost:8000` 也是支持的。

**Q: 执照答辩如何快速结束？**

点击输入框右侧的**"结束答辩"**按钮，AI 将跳过剩余阶段直接生成报告（约 10-30 秒）。

**Q: 安全月考一直显示"AI 批改中"**

批改为后台异步任务，刷新页面可获取最新状态。若超过 15 分钟未完成，记录将自动标记为 `failed`，可重新提交。

---

## License

本项目仅供教学使用，未经授权不得用于商业目的。
