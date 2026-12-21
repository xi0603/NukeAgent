# backend/core/llm_observer.py
# LLM 调用可观测回调：把每次模型调用的「次数 / 成功失败 / token 用量」上报到指标注册表
#
# 挂载方式：LLMFactory._build_model_kwargs() 里给模型加 callbacks=[LLMObserver()]
# 归属 Agent 从 contextvars 读（observability.get_current_agent），无需层层传参

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Tuple

from backend.core.observability import (
    LLM_CALLS_TOTAL,
    LLM_CALL_DURATION,
    LLM_TOKENS_TOTAL,
    get_current_agent,
    get_current_tenant,
)
from backend.core.cost_guard import get_token_budget

# 离线自测环境没有 langchain-core → 用占位基类，保证模块本身可 import
try:
    from langchain_core.callbacks import BaseCallbackHandler as _BaseCallbackHandler
except Exception:  # pragma: no cover
    class _BaseCallbackHandler:  # type: ignore
        pass


def _extract_usage(response: Any) -> Tuple[int, int]:
    """从 LangChain LLMResult 里兼容地抠出 (prompt_tokens, completion_tokens)。
    不同版本放的位置不一样：优先 response.llm_output['token_usage']，
    其次 response.generations[0][0].message.usage_metadata。
    """
    prompt_tokens = 0
    completion_tokens = 0
    try:
        llm_output = getattr(response, "llm_output", None) or {}
        usage = llm_output.get("token_usage") or llm_output.get("usage")
        if isinstance(usage, dict):
            prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)

        if prompt_tokens == 0 and completion_tokens == 0:
            generations = getattr(response, "generations", None) or []
            if generations and generations[0]:
                gen = generations[0][0]
                message = getattr(gen, "message", None)
                usage_metadata = getattr(message, "usage_metadata", None)
                if isinstance(usage_metadata, dict):
                    prompt_tokens = int(
                        usage_metadata.get("input_tokens") or usage_metadata.get("prompt_tokens") or 0
                    )
                    completion_tokens = int(
                        usage_metadata.get("output_tokens") or usage_metadata.get("completion_tokens") or 0
                    )
    except Exception:
        pass
    return prompt_tokens, completion_tokens


class LLMObserver(_BaseCallbackHandler):
    """全局 LLM 回调：统计调用次数 + token 消耗 + 调用耗时（按当前 Agent 打标签）。"""

    def __init__(self, agent: str = ""):
        self.agent = agent
        self._starts: Dict[str, float] = {}
        self._lock = threading.Lock()

    def _agent_label(self) -> str:
        return get_current_agent() or self.agent or "unknown"

    @staticmethod
    def _run_key(kwargs: dict) -> str:
        run_id = kwargs.get("run_id")
        return str(run_id) if run_id is not None else "_default"

    def on_llm_start(self, serialized=None, prompts=None, **kwargs):
        """记录开始时间（run_id → perf_counter），供 on_llm_end/on_llm_error 计算单次调用耗时。"""
        try:
            with self._lock:
                self._starts[self._run_key(kwargs)] = time.perf_counter()
        except Exception:
            pass

    def on_chat_model_start(self, serialized=None, messages=None, **kwargs):
        """ChatModel 的起始回调（与 on_llm_start 分开触发；不实现它会导致耗时指标缺失）。"""
        self.on_llm_start(serialized, None, **kwargs)

    def _observe_duration(self, kwargs: dict, agent: str) -> None:
        try:
            key = self._run_key(kwargs)
            with self._lock:
                started = self._starts.pop(key, None)
            if started is not None:
                LLM_CALL_DURATION.observe({"agent": agent}, max(0.0, time.perf_counter() - started))
        except Exception:
            pass

    def on_llm_end(self, response, **kwargs):
        try:
            agent = self._agent_label()
            self._observe_duration(kwargs, agent)
            LLM_CALLS_TOTAL.inc({"agent": agent, "status": "ok"})
            prompt_tokens, completion_tokens = _extract_usage(response)
            if prompt_tokens:
                LLM_TOKENS_TOTAL.inc({"agent": agent, "kind": "prompt"}, prompt_tokens)
            if completion_tokens:
                LLM_TOKENS_TOTAL.inc({"agent": agent, "kind": "completion"}, completion_tokens)
            total_tokens = prompt_tokens + completion_tokens
            if total_tokens:
                get_token_budget().record(get_current_tenant(), total_tokens)   # 成本记账
        except Exception:
            pass  # 可观测性永不反过来影响主流程

    def on_llm_error(self, error, **kwargs):
        try:
            agent = self._agent_label()
            self._observe_duration(kwargs, agent)
            LLM_CALLS_TOTAL.inc({"agent": agent, "status": "error"})
        except Exception:
            pass


# 全局单例：所有模型实例共用同一个回调对象
llm_observer = LLMObserver()
