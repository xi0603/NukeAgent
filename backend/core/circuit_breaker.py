# backend/core/circuit_breaker.py
# 熔断器（三态：CLOSED → OPEN → HALF_OPEN → CLOSED）
#
# 目的：LLM / Milvus 等下游持续故障时，快速失败走降级，而不是每个请求都 3 次重试 × 超时。
#   · CLOSED（关闭）：正常放行；连续失败达到阈值 → OPEN
#   · OPEN（打开）：直接拒绝（快速失败），经过 recovery_timeout 后进入 HALF_OPEN
#   · HALF_OPEN（半开）：只放行极少量探测请求；成功 → CLOSED，失败 → 重新 OPEN
#
# 线程安全（threading.Lock），可在多事件循环/线程中使用。
# 离线自测：python backend/core/circuit_breaker.py

from __future__ import annotations

import threading
import time
from enum import Enum
from typing import Dict, Optional


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
        half_open_max_calls: int = 1,
    ):
        self.name = name
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout = max(0.0, float(recovery_timeout))
        self.half_open_max_calls = max(1, int(half_open_max_calls))
        self._lock = threading.Lock()
        self._state = CircuitState.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._half_open_in_flight = 0

    @property
    def state(self) -> CircuitState:
        with self._lock:
            self._maybe_half_open_locked()
            return self._state

    def _maybe_half_open_locked(self) -> None:
        if (
            self._state == CircuitState.OPEN
            and time.monotonic() - self._opened_at >= self.recovery_timeout
        ):
            self._state = CircuitState.HALF_OPEN
            self._half_open_in_flight = 0

    def allow_request(self) -> bool:
        """是否放行本次调用（OPEN 拒绝；HALF_OPEN 只放行有限探测请求）。"""
        with self._lock:
            self._maybe_half_open_locked()
            if self._state == CircuitState.OPEN:
                return False
            if self._state == CircuitState.HALF_OPEN:
                if self._half_open_in_flight >= self.half_open_max_calls:
                    return False
                self._half_open_in_flight += 1
            return True

    def record_success(self) -> None:
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failures = 0
            self._half_open_in_flight = 0
            self._opened_at = 0.0

    def record_failure(self) -> None:
        with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()
                self._failures = self.failure_threshold
                self._half_open_in_flight = 0
                return
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()

    def record_neutral(self) -> None:
        """调用结束但既不说明下游健康、也不说明下游故障（如输入非法 / 程序 bug / 并发拒绝）。

        只做一件事：HALF_OPEN 下归还探测名额，避免半开状态被永久占住。
        """
        with self._lock:
            if self._state == CircuitState.HALF_OPEN and self._half_open_in_flight > 0:
                self._half_open_in_flight -= 1

    def snapshot(self) -> dict:
        with self._lock:
            self._maybe_half_open_locked()
            return {
                "name": self.name,
                "state": self._state.value,
                "failures": self._failures,
                "failure_threshold": self.failure_threshold,
                "recovery_timeout": self.recovery_timeout,
                "half_open_in_flight": self._half_open_in_flight,
            }


_BREAKERS: Dict[str, CircuitBreaker] = {}
_BREAKERS_LOCK = threading.Lock()


def _default_thresholds() -> tuple[int, float]:
    threshold, recovery = 5, 30.0
    try:
        from backend.config import get_settings
        s = get_settings()
        threshold = int(getattr(s, "circuit_breaker_failure_threshold", threshold) or threshold)
        recovery = float(getattr(s, "circuit_breaker_recovery_seconds", recovery) or recovery)
    except Exception:
        pass
    return threshold, recovery


def get_circuit_breaker(name: str) -> CircuitBreaker:
    """按名字取（或创建）熔断器单例。"""
    breaker = _BREAKERS.get(name)
    if breaker is not None:
        return breaker
    with _BREAKERS_LOCK:
        breaker = _BREAKERS.get(name)
        if breaker is None:
            threshold, recovery = _default_thresholds()
            breaker = CircuitBreaker(name, failure_threshold=threshold, recovery_timeout=recovery)
            _BREAKERS[name] = breaker
    return breaker


def reset_circuit_breakers() -> None:
    """测试用：清空所有熔断器状态。"""
    with _BREAKERS_LOCK:
        _BREAKERS.clear()


def circuit_breakers_snapshot() -> list[dict]:
    with _BREAKERS_LOCK:
        items = list(_BREAKERS.values())
    return [b.snapshot() for b in items]


if __name__ == "__main__":
    import time as _t

    b = CircuitBreaker("test", failure_threshold=2, recovery_timeout=0.05, half_open_max_calls=1)
    assert b.allow_request() and b.state == CircuitState.CLOSED
    b.record_failure()
    assert b.state == CircuitState.CLOSED
    b.record_failure()
    assert b.state == CircuitState.OPEN
    assert b.allow_request() is False, "OPEN 必须快速拒绝"

    _t.sleep(0.06)
    assert b.allow_request() is True, "恢复窗口后进入半开并放行一个探测"
    assert b.state == CircuitState.HALF_OPEN
    assert b.allow_request() is False, "半开只允许一个探测请求"
    b.record_success()
    assert b.state == CircuitState.CLOSED, "探测成功 → 关闭"

    # 半开探测失败 → 重新打开
    b.record_failure(); b.record_failure()
    assert b.state == CircuitState.OPEN
    _t.sleep(0.06)
    assert b.allow_request() is True
    b.record_failure()
    assert b.state == CircuitState.OPEN
    assert b.record_neutral() is None
    print("circuit_breaker self-test passed ✅")
