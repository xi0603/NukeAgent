# backend/core/observability.py
# Agent 可观测性核心：Trace/Span 链路追踪 + Prometheus 指标注册表
#
# 设计目标：
#   ① 零第三方依赖：只用标准库，任何环境都能 import / 离线自测
#   ② 上下文传播：trace_id / span_id / agent 存放在 contextvars，跨 async 调用自动带上
#   ③ 指标注册表：Counter / Gauge / Histogram，输出 Prometheus 文本格式（给 /metrics）
#   ④ 节点插桩：instrument_node 装饰器，一行包装任意 LangGraph 节点
#
# 离线自测：python backend/core/observability.py

from __future__ import annotations

import contextvars
import functools
import os
import sys
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

# 脚本直接运行时把项目根目录加进 sys.path
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# 日志：正常环境用项目 logger；离线自测环境（依赖未装）降级成标准库，保证可跑
try:
    from backend.core.logger import get_logger
    logger = get_logger(__name__)
except Exception:  # pragma: no cover - 离线自测兜底
    import logging as _logging

    class _LoggerShim:
        def __init__(self, name: str):
            self._log = _logging.getLogger(name)

        @staticmethod
        def _fmt(event, kw):
            return event if not kw else event + " | " + " ".join(f"{k}={v!r}" for k, v in kw.items())

        def debug(self, event, **kw):   self._log.debug(self._fmt(event, kw))
        def info(self, event, **kw):    self._log.info(self._fmt(event, kw))
        def warning(self, event, **kw): self._log.warning(self._fmt(event, kw))
        def error(self, event, **kw):   self._log.error(self._fmt(event, kw))

    logger = _LoggerShim(__name__)


# ══════════════════════════════════════════════════════════════
# ① 上下文变量（contextvars）—— trace 在 async 调用链里自动传递
# ══════════════════════════════════════════════════════════════
_trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("nuke_trace_id", default="")
_span_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("nuke_span_id", default="")
_current_span_var: contextvars.ContextVar[Optional["Span"]] = contextvars.ContextVar(
    "nuke_current_span", default=None
)
_agent_var: contextvars.ContextVar[str] = contextvars.ContextVar("nuke_agent", default="")
_tenant_var: contextvars.ContextVar[str] = contextvars.ContextVar("nuke_tenant", default="")


def get_trace_id() -> str:
    """当前请求的 trace_id（未开启链路追踪时为空字符串）。"""
    return _trace_id_var.get()


def get_span_id() -> str:
    """当前正在执行的 span_id。"""
    return _span_id_var.get()


def get_current_agent() -> str:
    """当前请求所属的 Agent 类型（qa / safety_exam / ...）。"""
    return _agent_var.get()


def set_trace_id(trace_id: str):
    """设置当前 trace_id，返回 contextvar token（用于 reset_trace_id 还原）。"""
    return _trace_id_var.set(trace_id)


def reset_trace_id(token) -> None:
    """还原 trace_id（middleware 在请求结束时调用）。"""
    try:
        _trace_id_var.reset(token)
    except ValueError:
        pass


def set_current_agent(agent: str):
    """设置当前 Agent 类型，返回 contextvar token。"""
    return _agent_var.set(agent)


def reset_current_agent(token) -> None:
    try:
        _agent_var.reset(token)
    except ValueError:
        pass


def get_current_tenant() -> str:
    """当前请求所属租户（成本预算按租户记账用）。"""
    return _tenant_var.get()


def set_current_tenant(tenant_id: str):
    return _tenant_var.set(tenant_id)


def reset_current_tenant(token) -> None:
    try:
        _tenant_var.reset(token)
    except ValueError:
        pass


async def run_in_thread(func: Callable, *args, **kwargs):
    """
    把同步阻塞函数丢进线程池执行，并**把 contextvars 复制进线程**。
    （loop.run_in_executor 默认不传播 contextvars → 线程里 trace_span 会丢 trace_id；
      asyncio.to_thread 只在 3.9+ 有且同样复制上下文；这里手写 copy_context 兼容性最好）
    """
    import asyncio

    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(None, ctx.run, functools.partial(func, *args, **kwargs))


# ══════════════════════════════════════════════════════════════
# ② 指标注册表（Counter / Gauge / Histogram）—— Prometheus 文本格式
# ══════════════════════════════════════════════════════════════
DEFAULT_BUCKETS: Tuple[float, ...] = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0,
)


def _esc(value: Any) -> str:
    """Prometheus label 值转义。"""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels_str(label_names: Tuple[str, ...], values: Tuple[str, ...], extra: str = "") -> str:
    parts = [f'{k}="{_esc(v)}"' for k, v in zip(label_names, values) if v != ""]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def _num(v: float) -> str:
    return format(float(v), "g")


class Counter:
    """单调递增计数器（只增不减）。"""

    kind = "counter"

    def __init__(self, name: str, help_text: str, label_names: Tuple[str, ...] = ()):
        self.name = name
        self.help = help_text
        self.label_names = tuple(label_names)
        self._values: Dict[Tuple[str, ...], float] = {}
        self._lock = threading.Lock()

    def _key(self, labels: Optional[dict]) -> Tuple[str, ...]:
        labels = labels or {}
        return tuple(str(labels.get(k, "")) for k in self.label_names)

    def inc(self, labels: Optional[dict] = None, amount: float = 1.0) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, labels: Optional[dict] = None) -> float:
        return self._values.get(self._key(labels), 0.0)

    def render(self) -> List[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} counter"]
        for key, val in sorted(self._values.items()):
            lines.append(f"{self.name}{_labels_str(self.label_names, key)} {_num(val)}")
        return lines


class Gauge:
    """瞬时值仪表盘（可增可减可设）。"""

    kind = "gauge"

    def __init__(self, name: str, help_text: str, label_names: Tuple[str, ...] = ()):
        self.name = name
        self.help = help_text
        self.label_names = tuple(label_names)
        self._values: Dict[Tuple[str, ...], float] = {}
        self._lock = threading.Lock()

    def _key(self, labels: Optional[dict]) -> Tuple[str, ...]:
        labels = labels or {}
        return tuple(str(labels.get(k, "")) for k in self.label_names)

    def set(self, labels: Optional[dict], value: float) -> None:
        with self._lock:
            self._values[self._key(labels)] = float(value)

    def inc(self, labels: Optional[dict] = None, amount: float = 1.0) -> None:
        with self._lock:
            k = self._key(labels)
            self._values[k] = self._values.get(k, 0.0) + amount

    def dec(self, labels: Optional[dict] = None, amount: float = 1.0) -> None:
        self.inc(labels, -amount)

    def value(self, labels: Optional[dict] = None) -> float:
        return self._values.get(self._key(labels), 0.0)

    def render(self) -> List[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} gauge"]
        for key, val in sorted(self._values.items()):
            lines.append(f"{self.name}{_labels_str(self.label_names, key)} {_num(val)}")
        return lines


class Histogram:
    """直方图：按桶累计观测值，用于延迟分布（P50/P95/P99 的计算原料）。"""

    kind = "histogram"

    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: Tuple[str, ...] = (),
        buckets: Tuple[float, ...] = DEFAULT_BUCKETS,
    ):
        self.name = name
        self.help = help_text
        self.label_names = tuple(label_names)
        self.buckets = tuple(buckets)
        # key -> {"bucket_counts": [...], "sum": float, "count": int}
        self._data: Dict[Tuple[str, ...], dict] = {}
        self._lock = threading.Lock()

    def _key(self, labels: Optional[dict]) -> Tuple[str, ...]:
        labels = labels or {}
        return tuple(str(labels.get(k, "")) for k in self.label_names)

    def observe(self, labels: Optional[dict], value: float) -> None:
        key = self._key(labels)
        value = float(value)
        with self._lock:
            d = self._data.get(key)
            if d is None:
                d = {"bucket_counts": [0] * len(self.buckets), "sum": 0.0, "count": 0}
                self._data[key] = d
            for i, b in enumerate(self.buckets):
                if value <= b:
                    d["bucket_counts"][i] += 1
                    break
            d["sum"] += value
            d["count"] += 1

    def render(self) -> List[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} histogram"]
        for key, d in sorted(self._data.items()):
            cumulative = 0
            for i, b in enumerate(self.buckets):
                cumulative += d["bucket_counts"][i]
                le = f'le="{_num(b)}"'
                lines.append(
                    f"{self.name}_bucket{_labels_str(self.label_names, key, le)} {cumulative}"
                )
            le_inf = _labels_str(self.label_names, key, 'le="+Inf"')
            lines.append(f"{self.name}_bucket{le_inf} {d['count']}")
            base = _labels_str(self.label_names, key)
            lines.append(f"{self.name}_sum{base} {_num(d['sum'])}")
            lines.append(f"{self.name}_count{base} {d['count']}")
        return lines


class MetricsRegistry:
    """指标注册中心：所有 Counter / Gauge / Histogram 都注册在这里。"""

    def __init__(self):
        self._metrics: "OrderedDict[str, Any]" = OrderedDict()
        self._lock = threading.Lock()

    def _register(self, metric):
        with self._lock:
            if metric.name in self._metrics:
                return self._metrics[metric.name]
            self._metrics[metric.name] = metric
            return metric

    def counter(self, name: str, help_text: str, label_names: Tuple[str, ...] = ()) -> Counter:
        return self._register(Counter(name, help_text, label_names))

    def gauge(self, name: str, help_text: str, label_names: Tuple[str, ...] = ()) -> Gauge:
        return self._register(Gauge(name, help_text, label_names))

    def histogram(
        self,
        name: str,
        help_text: str,
        label_names: Tuple[str, ...] = (),
        buckets: Tuple[float, ...] = DEFAULT_BUCKETS,
    ) -> Histogram:
        return self._register(Histogram(name, help_text, label_names, buckets))

    def render(self) -> str:
        with self._lock:
            metrics = list(self._metrics.values())
        blocks = []
        for metric in metrics:
            try:
                blocks.append("\n".join(metric.render()))
            except Exception:  # 指标渲染永不拖垮主流程
                continue
        return "\n\n".join(blocks) + "\n" if blocks else ""

    def reset(self) -> None:
        """清空所有指标（测试用，重新注册同名指标会拿到旧对象，故直接清空其数据）。"""
        with self._lock:
            for metric in self._metrics.values():
                if hasattr(metric, "_values"):
                    metric._values.clear()
                if hasattr(metric, "_data"):
                    metric._data.clear()


# ── 全局指标注册表 ─────────────────────────────────────────────
METRICS = MetricsRegistry()

# HTTP 层（middleware 记）
HTTP_REQUESTS_TOTAL = METRICS.counter(
    "nuke_http_requests_total", "HTTP 请求总数", ("method", "path", "status"))
HTTP_REQUEST_DURATION = METRICS.histogram(
    "nuke_http_request_duration_seconds", "HTTP 请求耗时（秒）", ("method", "path"))

# Agent 层（orchestrator 记）
AGENT_REQUESTS_TOTAL = METRICS.counter(
    "nuke_agent_requests_total", "Agent 请求总数", ("agent", "status"))
AGENT_REQUEST_DURATION = METRICS.histogram(
    "nuke_agent_request_duration_seconds", "Agent 请求耗时（秒）", ("agent",))
AGENT_FALLBACK_TOTAL = METRICS.counter(
    "nuke_agent_fallback_total", "Agent 降级次数", ("agent",))

# 节点层（instrument_node 记）
NODE_DURATION = METRICS.histogram(
    "nuke_agent_node_duration_seconds", "Agent 节点耗时（秒）", ("agent", "node"))
NODE_ERRORS_TOTAL = METRICS.counter(
    "nuke_agent_node_errors_total", "Agent 节点异常次数", ("agent", "node"))

# LLM 层（llm_observer 回调记）
LLM_CALLS_TOTAL = METRICS.counter(
    "nuke_llm_calls_total", "LLM 调用次数", ("agent", "status"))
LLM_TOKENS_TOTAL = METRICS.counter(
    "nuke_llm_tokens_total", "LLM token 消耗量", ("agent", "kind"))
LLM_CALL_DURATION = METRICS.histogram(
    "nuke_llm_call_duration_seconds", "LLM 单次调用耗时（秒）", ("agent",))

# QA 答案级引用一致性（groundedness verifier）
QA_GROUNDEDNESS_TOTAL = METRICS.counter(
    "nuke_qa_groundedness_total", "QA 回答引用一致性校验结果", ("result",))
QA_GROUNDEDNESS_COVERAGE = METRICS.histogram(
    "nuke_qa_groundedness_coverage", "QA 回答与参考内容的词面覆盖度", ())

# 路由层（unified_chat 记）
ROUTER_DECISIONS_TOTAL = METRICS.counter(
    "nuke_router_decisions_total", "LLM 路由决策次数", ("label", "result"))

# 并发治理（concurrency 记）
CONCURRENCY_ACTIVE = METRICS.gauge(
    "nuke_concurrency_active", "当前并发占用数", ("level", "name"))
CONCURRENCY_REJECTED_TOTAL = METRICS.counter(
    "nuke_concurrency_rejected_total", "并发闸门拒绝次数", ("level", "name"))
RATE_LIMITED_TOTAL = METRICS.counter(
    "nuke_rate_limited_total", "限流拒绝次数", ("scope",))
CACHE_REQUESTS_TOTAL = METRICS.counter(
    "nuke_cache_requests_total", "缓存访问次数", ("name", "result"))
RETRIEVAL_DURATION = METRICS.histogram(
    "nuke_retrieval_duration_seconds", "检索管线耗时（秒）", ())

# 后台任务队列（job_queue 记）
JOB_ENQUEUED_TOTAL = METRICS.counter(
    "nuke_job_enqueued_total", "后台任务入队数", ("kind",))
JOB_FINISHED_TOTAL = METRICS.counter(
    "nuke_job_finished_total", "后台任务完成数", ("kind", "status"))


def render_prometheus() -> str:
    """输出 Prometheus 文本格式（给 /metrics 端点）。"""
    return METRICS.render()


# ══════════════════════════════════════════════════════════════
# ③ Trace / Span —— 链路追踪
# ══════════════════════════════════════════════════════════════
@dataclass
class Span:
    """一个执行片段（一次节点执行 / 一次 LLM 调用 / 一次检索……）。"""
    name: str
    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    start_time: float
    end_time: Optional[float] = None
    duration_ms: float = 0.0
    status: str = "ok"                 # ok / error
    attributes: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "attributes": self.attributes,
            "error": self.error,
        }


@dataclass
class Trace:
    """一次请求的完整调用链（一棵 span 树）。"""
    trace_id: str
    started_at: float
    spans: List[Span] = field(default_factory=list)
    attributes: Dict[str, Any] = field(default_factory=dict)
    finished_at: Optional[float] = None
    status: str = "in_progress"

    def to_dict(self, include_spans: bool = True) -> dict:
        duration_ms = None
        if self.finished_at is not None:
            duration_ms = round((self.finished_at - self.started_at) * 1000.0, 3)
        data = {
            "trace_id": self.trace_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": duration_ms,
            "status": self.status,
            "attributes": self.attributes,
            "span_count": len(self.spans),
        }
        if include_spans:
            data["spans"] = [s.to_dict() for s in self.spans]
        return data


class Tracer:
    """进程内 trace 存储器（最近 N 条，环形淘汰）。

    可选持久化：配置 TRACE_EXPORT_FILE 后，每条 trace 结束时会追加一行完整 JSON 到该文件
    （JSONL，可直接被 Filebeat / Promtail / Loki 采集），进程重启不丢、多实例按文件落盘。
    """

    def __init__(self, max_traces: int = 200, export_file: str = ""):
        self._traces: "OrderedDict[str, Trace]" = OrderedDict()
        self._lock = threading.RLock()
        self._max_traces = max_traces
        self._export_file = export_file or ""

    # ---- 写入 ----
    def new_trace(self, trace_id: Optional[str] = None, **attrs) -> Trace:
        tid = trace_id or uuid.uuid4().hex[:16]
        trace = Trace(trace_id=tid, started_at=time.time(), attributes=dict(attrs))
        with self._lock:
            self._traces[tid] = trace
            self._traces.move_to_end(tid)
            while len(self._traces) > self._max_traces:
                self._traces.popitem(last=False)
        return trace

    def get_or_create(self, trace_id: str) -> Trace:
        with self._lock:
            trace = self._traces.get(trace_id)
            if trace is None:
                trace = Trace(trace_id=trace_id, started_at=time.time())
                self._traces[trace_id] = trace
                self._traces.move_to_end(trace_id)
                while len(self._traces) > self._max_traces:
                    self._traces.popitem(last=False)
            return trace

    def add_span(self, span: Span) -> None:
        trace = self.get_or_create(span.trace_id)
        with self._lock:
            trace.spans.append(span)

    def finish_trace(self, trace_id: str, status: str = "ok") -> None:
        trace = None
        with self._lock:
            trace = self._traces.get(trace_id)
            if trace is not None:
                trace.finished_at = time.time()
                trace.status = status
        if trace is not None and self._export_file:
            self._export(trace)

    def _export(self, trace: Trace) -> None:
        """把完整 trace 以 JSONL 追加落盘（失败只告警，绝不影响主流程）。"""
        import json
        try:
            path = self._export_file
            parent = os.path.dirname(os.path.abspath(path))
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            line = json.dumps(trace.to_dict(), ensure_ascii=False, default=str)
            with self._lock:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception as e:
            try:
                logger.warning("tracer.export_failed", error=str(e))
            except Exception:
                pass

    # ---- 读取 ----
    def get_trace(self, trace_id: str, tenant_id: Optional[str] = None) -> Optional[dict]:
        with self._lock:
            trace = self._traces.get(trace_id)
            if trace is None:
                return None
            if tenant_id is not None and trace.attributes.get("tenant_id") != tenant_id:
                return None
            return trace.to_dict()

    def list_traces(self, limit: int = 20, tenant_id: Optional[str] = None) -> List[dict]:
        with self._lock:
            traces = list(self._traces.values())
        traces.reverse()  # 最新的在前
        result = []
        for t in traces:
            if tenant_id is not None and t.attributes.get("tenant_id") != tenant_id:
                continue
            data = t.to_dict(include_spans=False)
            root = next((s.name for s in t.spans if s.parent_span_id is None), "")
            data["root_span"] = root
            result.append(data)
            if len(result) >= limit:
                break
        return result

    def clear(self) -> None:
        with self._lock:
            self._traces.clear()


_TRACER: Optional[Tracer] = None
_TRACER_LOCK = threading.Lock()


def set_trace_attribute(key: str, value: Any) -> None:
    """给当前上下文的 trace 打属性（如 tenant_id / user_id，供多租户 trace 过滤）。

    安全约束：已存在的非空属性不允许被后写者覆盖——客户端可以伪造 X-Trace-Id 命中已有 trace，
    如果允许覆盖 tenant_id，就可能把别人的 trace 改到自己租户名下（或反之）。
    """
    tid = _trace_id_var.get()
    if not tid:
        return
    try:
        trace = get_tracer().get_or_create(tid)
        existing = trace.attributes.get(key)
        if existing not in (None, "") and existing != value:
            return
        trace.attributes[key] = value
    except Exception:
        pass


def set_span_attribute(key: str, value: Any) -> None:
    """给当前正在执行的 span 打属性（如 prompt.version / groundedness.score）。"""
    span = _current_span_var.get()
    if span is None:
        return
    try:
        span.attributes[key] = value
    except Exception:
        pass


def get_tracer() -> Tracer:
    global _TRACER
    if _TRACER is None:
        with _TRACER_LOCK:
            if _TRACER is None:
                export_file = ""
                try:
                    from backend.config import get_settings
                    export_file = getattr(get_settings(), "trace_export_file", "") or ""
                except Exception:
                    export_file = os.environ.get("TRACE_EXPORT_FILE", "")
                _TRACER = Tracer(export_file=export_file)
    return _TRACER


@contextmanager
def trace_span(name: str, **attrs) -> Iterator[Span]:
    """
    开一个 span（上下文管理器）：
        with trace_span("retrieve", tenant="t1"):
            ...
    自动挂到当前 trace 下（parent 取当前 span_id）；异常自动标 error 并记录。
    若当前没有 trace_id，会新建一个（方便单测直接使用）。
    """
    tracer = get_tracer()
    trace_id = _trace_id_var.get()
    if not trace_id:
        trace_id = uuid.uuid4().hex[:16]
        _trace_id_var.set(trace_id)
    trace_obj = tracer.get_or_create(trace_id)
    if "tenant_id" in attrs and not trace_obj.attributes.get("tenant_id"):
        trace_obj.attributes["tenant_id"] = attrs["tenant_id"]

    parent_span_id = _span_id_var.get() or None
    span = Span(
        name=name,
        trace_id=trace_id,
        span_id=uuid.uuid4().hex[:8],
        parent_span_id=parent_span_id,
        start_time=time.time(),
        attributes=dict(attrs),
    )
    token = _span_id_var.set(span.span_id)
    span_token = _current_span_var.set(span)
    tracer.add_span(span)
    try:
        yield span
    except BaseException as exc:
        span.status = "error"
        span.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        span.end_time = time.time()
        span.duration_ms = round((span.end_time - span.start_time) * 1000.0, 3)
        _span_id_var.reset(token)
        try:
            _current_span_var.reset(span_token)
        except ValueError:
            pass
        if parent_span_id is None:
            tracer.finish_trace(trace_id, status=span.status)


def instrument_node(agent: str, node: str) -> Callable:
    """
    节点插桩装饰器：给 LangGraph 节点套上 span + 耗时直方图 + 错误计数。
    用法（在 graph.py 里）：
        builder.add_node("retrieve", instrument_node("qa", "retrieve")(retrieve_node))
    """
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            started = time.perf_counter()
            try:
                with trace_span(f"node.{node}", agent=agent, node=node):
                    return await func(*args, **kwargs)
            except Exception:
                NODE_ERRORS_TOTAL.inc({"agent": agent, "node": node})
                raise
            finally:
                NODE_DURATION.observe({"agent": agent, "node": node}, time.perf_counter() - started)
        return wrapper
    return decorator


# ══════════════════════════════════════════════════════════════
# 离线自测：python backend/core/observability.py
# ══════════════════════════════════════════════════════════════
if __name__ == "__main__":
    import asyncio
    import logging as _logging
    _logging.basicConfig(level=_logging.INFO, format="%(message)s")

    # ① 嵌套 span
    with trace_span("http.request", method="POST", path="/api/v1/chat/stream") as root:
        with trace_span("agent.handle", agent="qa") as s1:
            with trace_span("node.retrieve", agent="qa", node="retrieve") as s2:
                span_ids = [root.span_id, s1.span_id, s2.span_id]
        trace_id = root.trace_id

    trace = get_tracer().get_trace(trace_id)
    assert trace is not None
    assert len(trace["spans"]) == 3
    assert trace["status"] == "ok"
    assert trace["spans"][0]["name"] == "http.request"
    assert trace["spans"][1]["parent_span_id"] == root.span_id
    print(f"① 嵌套 span 正常：trace={trace_id} spans={len(trace['spans'])}")

    # ② 异常 span 自动标 error
    try:
        with trace_span("node.boom", agent="qa", node="boom"):
            raise ValueError("模拟失败")
    except ValueError:
        pass
    t2 = get_tracer().list_traces(limit=1)[0]
    assert t2["status"] == "error"
    print(f"② 异常 span 标 error：trace={t2['trace_id']} status={t2['status']}")

    # ③ instrument_node 装饰器
    async def demo():
        @instrument_node("qa", "fake_node")
        async def fake_node(state):
            await asyncio.sleep(0.01)
            return {"ok": True}

        r1 = await fake_node({"x": 1})
        assert r1 == {"ok": True}

        @instrument_node("qa", "fake_fail")
        async def fake_fail(state):
            raise RuntimeError("boom")

        try:
            await fake_fail({})
        except RuntimeError:
            pass

    asyncio.run(demo())
    print("③ instrument_node 正常（成功/失败两条路）")

    # ④ 指标渲染（Prometheus 文本）
    AGENT_REQUESTS_TOTAL.inc({"agent": "qa", "status": "success"})
    AGENT_REQUESTS_TOTAL.inc({"agent": "qa", "status": "success"})
    AGENT_REQUEST_DURATION.observe({"agent": "qa"}, 0.42)
    CONCURRENCY_ACTIVE.set({"level": "agent", "name": "qa"}, 3)
    text = render_prometheus()
    assert 'nuke_agent_requests_total{agent="qa",status="success"} 2' in text
    assert 'nuke_agent_request_duration_seconds_count{agent="qa"} 1' in text
    assert 'nuke_concurrency_active{level="agent",name="qa"} 3' in text
    print("④ Prometheus 文本渲染正常：")
    print("\n".join(text.splitlines()[:12]))
    print("...")
    print("✅ observability 离线自测全部通过")
