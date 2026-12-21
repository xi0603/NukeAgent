# backend/core/middleware.py
# 可观测性中间件（纯 ASGI）：每个 HTTP 请求自动
#   ① 分配/透传 trace_id（X-Trace-Id 响应头可回传，方便前端/排障按 trace 搜日志）
#   ② 记一条 http.request 根 span（后续 orchestrator / 节点 / LLM 的 span 自动挂在它下面）
#   ③ 记 HTTP 请求数 + 耗时直方图（→ Prometheus /metrics）
#
# 为什么不用 BaseHTTPMiddleware：
#   BaseHTTPMiddleware 的 call_next 在「收到响应头」时就返回——对 SSE 流式响应，
#   根 span 会提前结束、trace 被 finish/导出、耗时只统计到首包（TTFB），流式期间的
#   节点/LLM span 全部丢失。纯 ASGI 中间件会一直 await 到响应体完全发送完，
#   因此根 span 生命周期覆盖整个 SSE 流，耗时与 trace 都是真实的。

from __future__ import annotations

import re
import sys
import time
import uuid

from backend.core.logger import get_logger
from backend.core.observability import (
    HTTP_REQUEST_DURATION,
    HTTP_REQUESTS_TOTAL,
    reset_trace_id,
    set_trace_id,
    trace_span,
)

logger = get_logger(__name__)

# 允许透传的 X-Trace-Id 格式（字母数字/_/-，8~64 位）；不合法的客户端输入一律丢弃重新生成，
# 防止任意字符串进 trace/metrics/日志（注入面 + 高基数）。
_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def resolve_trace_id(header_value: str | None) -> str:
    """校验上游传入的 trace_id：合法则沿用（分布式链路透传），否则生成新的。"""
    value = (header_value or "").strip()
    if value and _TRACE_ID_RE.match(value):
        return value
    return uuid.uuid4().hex[:16]


class ObservabilityMiddleware:
    """纯 ASGI 中间件：在 main.py 里 app.add_middleware(ObservabilityMiddleware) 即可生效。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # 上游（网关/前端）带了 X-Trace-Id 就沿用（需通过格式校验），没带或非法就生成一个
        incoming_trace_id = ""
        for k, v in (scope.get("headers") or []):
            if k.lower() == b"x-trace-id":
                incoming_trace_id = v.decode("latin-1")
                break
        trace_id = resolve_trace_id(incoming_trace_id)
        token = set_trace_id(trace_id)

        method = scope.get("method", "GET")
        path = str(scope.get("path", ""))
        started = time.perf_counter()
        status_code = 500
        metric_path = "<unmatched>"          # Prometheus label 用路由模板，避免 UUID 路径高基数爆炸

        span_cm = trace_span("http.request", method=method, path=path)
        span_cm.__enter__()
        exc_info = (None, None, None)

        async def send_wrapper(message):
            nonlocal status_code, metric_path
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
                # FastAPI/Starlette 匹配到路由后会把 route 对象放进 scope；route.path 是模板
                route = scope.get("route")
                template = getattr(route, "path", None)
                if template:
                    metric_path = str(template)
                headers = list(message.get("headers") or [])
                if not any(k.lower() == b"x-trace-id" for k, _ in headers):
                    headers.append((b"x-trace-id", trace_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            # 纯 ASGI：await 直到整个响应体（含 SSE 流）发送完成
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            exc_info = sys.exc_info()
            logger.error("http.unhandled_exception", method=method, path=path)
            raise
        finally:
            try:
                span_cm.__exit__(*exc_info)
            except Exception:
                pass
            elapsed = time.perf_counter() - started
            try:
                HTTP_REQUESTS_TOTAL.inc({"method": method, "path": metric_path, "status": str(status_code)})
                HTTP_REQUEST_DURATION.observe({"method": method, "path": metric_path}, elapsed)
            except Exception:
                pass
            reset_trace_id(token)
