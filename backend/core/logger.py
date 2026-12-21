# backend/core/logger.py
# 全项目的日志工具：在标准库 logging 之上做一层包装，
# 支持「事件名 + 键值对」的结构化日志写法。
#
# 两种输出格式（LOG_JSON 控制）：
#   - 文本：event | key='value' ...（人读）
#   - JSON：每行一个 JSON 对象，event / trace_id / 各业务字段都是独立字段（ELK/Loki 可按字段查）
#
# 说明：文本模式与 JSON 模式共用同一个 _Logger。_Logger 把 event 和 fields 通过 extra
# 挂到 LogRecord 上（event / fields / trace_id），_JsonFormatter 直接读取这些字段，
# 不再从拼好的字符串里反解析——保证 JSON 日志是「真结构化」。

from __future__ import annotations

import json
import logging
import os
import sys

nukeagents_path = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(nukeagents_path)
from backend.config import get_settings   # 读取配置（需要里面的 log_level 日志级别）


def _current_trace_id() -> str:
    """取当前上下文的 trace_id（获取失败返回空串，日志不应因观测模块异常而崩溃）。"""
    try:
        from backend.core.observability import get_trace_id
        return get_trace_id() or ""
    except Exception:
        return ""


class _Logger:
    """日志包装类：支持 logger.info("事件名", key=value) 结构化写法。"""

    def __init__(self, name: str):
        self._log = logging.getLogger(name)

    @staticmethod
    def _fmt(event: str, fields: dict) -> str:
        """文本行格式：event | k1=v1 k2=v2"""
        if fields:
            return event + " | " + " ".join(f"{k}={v!r}" for k, v in fields.items())
        return event

    def _fields(self, kw: dict) -> dict:
        fields = dict(kw)
        tid = _current_trace_id()
        if tid:
            fields.setdefault("trace_id", tid)
        return fields

    def _emit(self, level: int, event: str, kw: dict, args: tuple = (), exc_info=False) -> None:
        # 兼容老写法：logger.info("模板 %s", 值)
        if args:
            fields = self._fields(kw)
            self._log.log(
                level, event, *args, exc_info=exc_info,
                extra={"event": event, "fields": fields, "trace_id": fields.get("trace_id", "")},
            )
            return
        fields = self._fields(kw)
        message = self._fmt(event, fields)
        self._log.log(
            level,
            message,
            exc_info=exc_info,
            extra={
                "event": event,
                "fields": fields,
                "trace_id": fields.get("trace_id", ""),
            },
        )

    def debug(self, event: str, **kw):
        """DEBUG 级别（最详细，调试用）"""
        self._emit(logging.DEBUG, event, kw)

    def info(self, event: str, *args, **kw):
        """INFO 级别（常规信息）。兼容 ① logger.info("事件", key=value) ② logger.info("模板 %s", 值)"""
        self._emit(logging.INFO, event, kw, args=args)

    def warning(self, event: str, *args, **kw):
        """WARNING 级别（警告：不影响运行但需注意）"""
        self._emit(logging.WARNING, event, kw, args=args)

    def error(self, event: str, **kw):
        """ERROR 级别（错误）。支持传 exc_info=True 把异常堆栈一并打印。"""
        exc_info = kw.pop("exc_info", False)
        self._emit(logging.ERROR, event, kw, exc_info=exc_info)

    def critical(self, event: str, **kw):
        """CRITICAL 级别（严重错误）"""
        self._emit(logging.CRITICAL, event, kw)

    def exception(self, event: str, **kw):
        """ERROR 级别并自动附带当前异常堆栈（等价于 exc_info=True）。"""
        self._emit(logging.ERROR, event, kw, exc_info=True)


class _JsonFormatter(logging.Formatter):
    """JSON 行格式日志（给日志平台采集）：每行一个 JSON 对象。

    输出字段：ts / level / logger / event / message / trace_id / 业务字段（扁平展开）/ exc_info。
    """

    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "fields", None) or {}
        data = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "event", None) or record.getMessage(),
            "message": record.getMessage(),
            "trace_id": getattr(record, "trace_id", "") or _current_trace_id(),
        }
        # 业务字段作为顶层字段输出（如 agent_type / error / submission_id ...）
        for k, v in fields.items():
            if k not in data:
                data[k] = v
        if record.exc_info:
            data["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def configure_logging() -> None:
    """全局日志配置函数：整个应用只在启动时（main.py）调用一次。"""
    settings = get_settings()
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    if getattr(settings, "log_json", False):
        # 生产模式：JSON 行格式（ELK / Loki / Datadog 都能直接按字段查询）
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_JsonFormatter())
        logging.basicConfig(handlers=[handler], level=level, force=True)
    else:
        logging.basicConfig(
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=sys.stdout,
            level=level,
            force=True,
        )
    # 压低第三方库噪音日志
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.pool").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> _Logger:
    """对外的工厂函数：每个模块用 get_logger(__name__) 拿到自己的日志器。"""
    return _Logger(name)


if __name__ == "__main__":
    # 离线自测：验证 JSON formatter 输出的是真结构化字段（可从 JSON 解析，不是拼字符串）
    import io

    os.environ.setdefault("LOG_JSON", "true")
    record = logging.LogRecord("demo", logging.INFO, __file__, 1, "qa.done | agent_type='qa'", (), None)
    record.event = "qa.done"
    record.fields = {"agent_type": "qa", "confidence": 0.91, "trace_id": "tid-001"}
    record.trace_id = "tid-001"
    out = json.loads(_JsonFormatter().format(record))
    assert out["event"] == "qa.done"
    assert out["agent_type"] == "qa"
    assert out["confidence"] == 0.91
    assert out["trace_id"] == "tid-001"
    print("logger json formatter self-test passed ✅")
