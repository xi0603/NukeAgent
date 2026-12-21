# backend/core/prompt_registry.py
# Prompt 版本注册表：让 prompt 像代码一样有「版本 + 内容指纹 + 可追踪 + 可回归」。
#
# 用法：
#   from backend.core.prompt_registry import register_prompt, get_prompt, bind_prompt_to_trace
#   register_prompt("qa.rag_answer", "1", RAG_ANSWER_PROMPT)    # 在各 prompts.py 模块底部注册
#   spec = get_prompt("qa.rag_answer")                          # .version / .fingerprint / .template
#   bind_prompt_to_trace("qa.rag_answer")                       # 把 name/version/fingerprint 写到当前 span
#
# 规则：
#   · 同一 name 同一 version 重复注册且内容一致 → 幂等
#   · 同一 name 同一 version 但内容变了 → 抛 ValueError（改了 prompt 必须升 version，fail-fast）
#   · 同一 name 新 version → 覆盖旧版本
#
# 离线自测：python backend/core/prompt_registry.py

from __future__ import annotations

import hashlib
import importlib
import threading
from dataclasses import dataclass

_BUILTIN_PROMPT_MODULES = (
    "backend.agents.qa.prompts",
    "backend.agents.safety_exam.prompts",
    "backend.agents.opreport.prompts",
    "backend.agents.interview.prompts",
    "backend.api.v1.unified_chat",
)


def _fingerprint(template: str) -> str:
    return hashlib.sha256((template or "").encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class PromptSpec:
    """一个 prompt 的不可变描述：名字 / 版本 / 内容 / 内容指纹。"""
    name: str
    version: str
    template: str
    fingerprint: str

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "fingerprint": self.fingerprint,
            "chars": len(self.template),
        }


_REGISTRY: dict[str, PromptSpec] = {}
_LOCK = threading.Lock()
_BUILTINS_LOADED = False
_BUILTINS_LOCK = threading.Lock()


def register_prompt(name: str, version: str, template: str) -> PromptSpec:
    """注册（或升级）一个 prompt。同版本内容不一致会抛 ValueError（强制升版本）。"""
    if not name or not str(name).strip():
        raise ValueError("prompt name 不能为空")
    version = str(version or "1").strip() or "1"
    template = str(template or "")
    fp = _fingerprint(template)
    spec = PromptSpec(name=name.strip(), version=version, template=template, fingerprint=fp)
    with _LOCK:
        existing = _REGISTRY.get(spec.name)
        if existing is not None:
            if existing.version == spec.version and existing.fingerprint != spec.fingerprint:
                raise ValueError(
                    f"prompt '{spec.name}' 内容已变更但 version 仍是 {spec.version}；"
                    "请升级 version 后再注册"
                )
            if existing.version == spec.version:
                return existing
        _REGISTRY[spec.name] = spec
    return spec


def get_prompt(name: str) -> PromptSpec:
    """按名字取 prompt 描述；未注册或缺失抛 KeyError。"""
    with _LOCK:
        spec = _REGISTRY.get(name)
    if spec is None:
        ensure_builtin_prompts_loaded()
        with _LOCK:
            spec = _REGISTRY.get(name)
    if spec is None:
        raise KeyError(f"未注册的 prompt: {name}")
    return spec


def ensure_builtin_prompts_loaded() -> None:
    """幂等导入内置 prompt 模块（模块底部会调用 register_prompt 完成注册）。"""
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    with _BUILTINS_LOCK:
        if _BUILTINS_LOADED:
            return
        for mod in _BUILTIN_PROMPT_MODULES:
            try:
                importlib.import_module(mod)
            except Exception:
                # 缺第三方依赖的离线环境（如部分 prompt 模块引入 API 依赖）不应阻断注册表
                continue
        _BUILTINS_LOADED = True


def snapshot() -> dict[str, dict]:
    """返回全部已注册 prompt 的 {name: {version, fingerprint, chars}}（给 /overview 与排障用）。"""
    ensure_builtin_prompts_loaded()
    with _LOCK:
        specs = sorted(_REGISTRY.values(), key=lambda s: s.name)
    return {s.name: s.to_dict() for s in specs}


def bind_prompt_to_trace(name: str) -> PromptSpec:
    """把 prompt 的 name/version/fingerprint 写到当前 span 上（可观测：这次回答用的哪版 prompt）。"""
    spec = get_prompt(name)
    try:
        from backend.core.observability import set_span_attribute
        set_span_attribute("prompt.name", spec.name)
        set_span_attribute("prompt.version", spec.version)
        set_span_attribute("prompt.fingerprint", spec.fingerprint)
    except Exception:
        pass
    return spec


if __name__ == "__main__":
    spec = register_prompt("selftest.prompt", "1", "hello {name}")
    assert spec.fingerprint == _fingerprint("hello {name}")
    assert get_prompt("selftest.prompt").version == "1"
    try:
        register_prompt("selftest.prompt", "1", "changed without version bump")
    except ValueError:
        pass
    else:
        raise AssertionError("同版本改内容必须报错")
    spec2 = register_prompt("selftest.prompt", "2", "changed")
    assert spec2.version == "2"
    print("✅ prompt_registry 离线自测通过")
