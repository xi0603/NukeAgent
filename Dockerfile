# syntax=docker/dockerfile:1
# NukeAgent 后端镜像（Python 3.11，项目要求严格锁定）
# 多阶段构建：builder 阶段装依赖（含 build-essential 编译），runtime 阶段只保留运行必需

# ── Stage 1: builder ──────────────────────────────────────────
FROM python:3.11-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

# build-essential 只留在 builder 阶段，不进入最终镜像
RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-light.txt ./
# 安装锁定版本依赖（torch/transformers 等体积大，首次构建较慢）
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── Stage 2: runtime ──────────────────────────────────────────
FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# curl 供 HEALTHCHECK 用
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system app \
    && useradd --system --gid app --home-dir /app --shell /usr/sbin/nologin app

# 只复制安装好的 site-packages 与脚本
COPY --from=builder /install/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /install/bin /usr/local/bin

# 复制应用代码（属主给非 root 用户 app）
COPY --chown=app:app . .

# 以非 root 运行
USER app

EXPOSE 8000

# 健康检查走 /health（探活）；就绪检查走 /readyz（K8s readiness）
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD curl -fsS http://localhost:8000/health || exit 1

# 注意：默认单 worker —— MemorySaver 会话记忆 / 令牌桶 / 并发闸门 / 指标 都在进程内。
# 多 worker 需要 Redis 共享状态（见 docs/observability_concurrency.md）；
# 单 worker 用异步 IO 已能承载较高并发，配合 --timeout-graceful-shutdown 优雅停机。
# --forwarded-allow-ips=* ：信任容器内 nginx 反代传来的 X-Forwarded-For（否则限流/审计里的 IP 全是 nginx 容器 IP）
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--timeout-graceful-shutdown", "30"]
