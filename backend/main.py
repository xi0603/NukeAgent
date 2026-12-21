# backend/main.py

import os
import sys

# Windows conda 专用：把 base 的 Library/bin 加入 DLL 搜索路径，
# 让 _lzma.pyd 能找到 liblzma.dll（非 Windows 跳过，不影响 Linux/Mac）
if sys.platform == "win32":
    _conda_base_lib_bin = os.path.normpath(
        os.path.join(os.path.dirname(sys.executable), "..", "..", "Library", "bin")
    )
    if os.path.isdir(_conda_base_lib_bin):
        os.add_dll_directory(_conda_base_lib_bin)

from contextlib import asynccontextmanager
import secrets
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, JSONResponse      # /metrics 纯文本；/readyz JSON

from backend.config import get_settings                          # 配置（第 3 章）
from backend.core.logger import configure_logging, get_logger    # 日志（3.3）
from backend.api.router import api_router                        # 8.6.1 聚合的总路由
from backend.core.middleware import ObservabilityMiddleware      # 可观测性中间件（trace + HTTP 指标）
from backend.core.observability import render_prometheus         # Prometheus 文本渲染

settings = get_settings()

# MCP Sub-Apps（第 5.11 章实现）在 lifespan 定义前创建，
# 这样 lifespan 与下面的 mount 共享同一实例
from backend.mcp.knowledge_base_server import mcp as kb_mcp      # 知识库 MCP（5.11）
from backend.mcp.web_search_server import mcp as ws_mcp          # 联网搜索 MCP（5.11）
from backend.mcp.auth import wrap_mcp_app                       # MCP 子应用鉴权（X-MCP-Token）

_kb_app = kb_mcp.streamable_http_app()                          # 把 MCP 变成 ASGI 子应用
_ws_app = ws_mcp.streamable_http_app()
_kb_app_guarded = wrap_mcp_app(_kb_app, lambda: get_settings().mcp_api_token)
_ws_app_guarded = wrap_mcp_app(_ws_app, lambda: get_settings().mcp_api_token)

@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()                                  # 初始化结构化日志（3.3）
    logger = get_logger(__name__)
    logger.info("app.starting | env=%s port=%s", settings.app_env, settings.app_port)

    # ① DB Schema 自动迁移（幂等，每次启动执行）—— fail-fast：迁移失败直接阻止启动
    from backend.db.migrations import run_migrations
    try:
        await run_migrations()
    except Exception as e:
        logger.error("app.migrations_failed | error=%s", e)
        raise

    # ①.5 Checkpointer 持久化（checkpoint_backend=postgres；失败自动退回 MemorySaver）
    # 生产环境强制要求持久化：MemorySaver 重启/多实例会丢 HITL 暂停点与多轮会话
    is_prod = str(settings.app_env).lower() in ("production", "prod")
    try:
        from backend.core.memory import init_persistent_checkpointer, is_persistent_checkpointer_active
        await init_persistent_checkpointer()
        if is_prod and str(settings.checkpoint_backend).lower() != "postgres":
            raise RuntimeError(
                "生产环境必须设置 CHECKPOINT_BACKEND=postgres（内存 Checkpointer 重启/多实例会丢失 HITL 状态）"
            )
        if is_prod and not is_persistent_checkpointer_active():
            raise RuntimeError("生产环境持久化 Checkpointer 初始化失败")
    except Exception as e:
        logger.error("app.checkpointer_init_failed | error=%s", e)
        if is_prod:
            raise
        logger.warning("app.checkpointer_fallback_memory | 仅限本地开发，重启会丢会话状态")

    # 安全配置自检：弱密钥 / CORS 裸奔 在生产环境直接拒绝启动
    if is_prod and len(settings.jwt_secret_key or "") < 32:
        raise RuntimeError("生产环境 JWT_SECRET_KEY 长度必须 >= 32 个字符")
    if is_prod and "*" in [o.strip() for o in (settings.cors_allow_origins or "").split(",")]:
        raise RuntimeError("生产环境 CORS_ALLOW_ORIGINS 不允许使用 *（请配置明确白名单或留空走同源）")

    # ①.6 后台任务 worker（持久化 job_queue：重启恢复 / 重试 / 租户上下文）
    try:
        from backend.core.job_queue import start_job_worker
        await start_job_worker()
    except Exception as e:
        logger.warning("app.job_worker_start_failed | error=%s", e)

    if not (settings.mcp_api_token or "").strip():
        logger.warning("app.mcp_auth_disabled | MCP_API_TOKEN 为空，/mcp/* 未鉴权（仅限本地开发）")

    # ② 并行预热三个本地模型（首次加载慢，提前热好，避免首个请求卡顿）
    import asyncio
    try:
        from backend.core.reranker import BGEReranker            # 重排序模型（5.8）
        from backend.core.query_classifier import QueryClassifier # 意图分类器（5.9）
        from backend.core.knowledge_base import BGEMEmbedder      # BGE-M3 嵌入（5.4）

        loop = asyncio.get_running_loop()
        await asyncio.gather(                                    # 三个模型并行加载（各跑在线程池里）
            loop.run_in_executor(None, BGEReranker.get_instance),
            loop.run_in_executor(None, QueryClassifier.get_instance),
            loop.run_in_executor(None, BGEMEmbedder.get_instance),
        )
        logger.info("app.local_models_warmed_up")
    except Exception as e:
        logger.warning("app.local_models_warmup_failed | error=%s", e)  # 预热失败也不拦启动

    # ③ 驱动 MCP Server 的 lifespan（mount 不会自动调用子应用的 lifespan，需手动嵌套进入）
    async with _kb_app.router.lifespan_context(_kb_app):
        async with _ws_app.router.lifespan_context(_ws_app):
            logger.info("app.started")
            yield                                               # ← 应用运行期间停在这里

            # ── 关闭时执行 ──
            logger.info("app.shutting_down")
            try:
                from backend.core.job_queue import stop_job_worker
                await stop_job_worker()
            except Exception:
                pass
            try:
                from backend.core.memory import close_persistent_checkpointer
                await close_persistent_checkpointer()
            except Exception:
                pass
            from backend.core.llm_factory import LLMFactory      # LLM 工厂（3.4）
            LLMFactory.clear_cache()                            # 清缓存
            logger.info("app.shutdown_complete")

app = FastAPI(
    title="NukeAgent API",
    description="核电运行安全智能体平台 API",
    version="1.0.0",
    docs_url="/docs",                                    # Swagger 文档
    redoc_url="/redoc",                                  # ReDoc 文档
    lifespan=lifespan,                                   # 挂上面的生命周期钩子
)

# CORS：允许来源从配置读取（CORS_ALLOW_ORIGINS，逗号分隔）；同源部署/走 nginx 反代时留空即可
_cors_origins = [o.strip() for o in (settings.cors_allow_origins or "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# 可观测性中间件：每个请求分配 trace_id（响应头 X-Trace-Id）+ 记录 http.request span / 指标
app.add_middleware(ObservabilityMiddleware)

app.include_router(api_router, prefix="/api/v1")        # 挂总路由（8.6.1），所有业务接口在 /api/v1 下

app.mount("/mcp/kb",         _kb_app_guarded)           # 挂知识库 MCP 子应用（带 X-MCP-Token 鉴权）
app.mount("/mcp/web-search", _ws_app_guarded)           # 挂联网搜索 MCP 子应用（带 X-MCP-Token 鉴权）


@app.get("/health", tags=["系统"])                       # 健康检查（运维探活用）
async def health_check():
    return {"status": "ok", "env": settings.app_env}


@app.get("/metrics", include_in_schema=False)             # Prometheus 抓取端点（运维用，不进 Swagger）
async def metrics(request: Request):
    # 可选保护：配置 metrics_token 后，抓取方必须带 X-Metrics-Token 头
    if settings.metrics_token:
        supplied = request.headers.get("x-metrics-token", "")
        if not secrets.compare_digest(supplied, settings.metrics_token):
            return JSONResponse(status_code=401, content={"detail": "unauthorized"})
    return PlainTextResponse(render_prometheus(), media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/readyz", include_in_schema=False)              # K8s readiness 探针：依赖可用才 200
async def readiness():
    """就绪检查：PostgreSQL 必须通（milvus 仅作参考）。不通返回 503，流量不会导入。"""
    import asyncio
    import socket

    checks = {}

    # PostgreSQL：SELECT 1（2 秒超时）
    try:
        from sqlalchemy import text
        from backend.dependencies import AsyncSessionLocal

        async def _db_ping():
            async with AsyncSessionLocal() as session:
                await session.execute(text("SELECT 1"))

        await asyncio.wait_for(_db_ping(), timeout=2.0)
        checks["postgres"] = "ok"
    except Exception as e:
        checks["postgres"] = f"error: {type(e).__name__}"

    # Milvus：TCP 连通性（1 秒超时；只上报，不作为 ready 的硬门槛）
    # 用 to_thread 放到线程里做阻塞 socket 探测，避免 Milvus 不通时卡住事件循环
    def _milvus_tcp_ping() -> None:
        socket.create_connection((settings.milvus_host, settings.milvus_port), timeout=1.0).close()

    try:
        await asyncio.wait_for(asyncio.to_thread(_milvus_tcp_ping), timeout=1.5)
        checks["milvus"] = "ok"
    except Exception as e:
        checks["milvus"] = f"error: {type(e).__name__}"

    ready = checks.get("postgres") == "ok"
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "not_ready", "checks": checks},
    )