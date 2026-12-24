# backend/core/llm_factory.py
# LLM Factory：统一封装大模型调用，按 Agent 类型路由。
# 规矩：所有 Agent 必须通过此模块获取模型，禁止直接调用 init_chat_model。

from typing import Type, Any                          # 类型注解用：Type 表示「某个类本身」，Any 表示任意类型
from pydantic import BaseModel                        # 结构化输出的 Schema 都是它的子类
import httpx                                          # HTTP 客户端库（用来自定义网络行为）
from langchain.chat_models import init_chat_model     # 2.3 学的：创建聊天模型（1.x 写法）
from langchain_core.language_models import BaseChatModel  # 聊天模型的基类（类型注解用）
from langchain_core.runnables import Runnable         # 「可运行对象」基类，结构化模型属于它

from backend.config import get_settings               # 读配置（API Key、base_url 等）
from backend.core.logger import get_logger            # 结构化日志

# 可观测性回调（可选）：模型调用次数 / token 用量 → Prometheus 指标
try:
    from backend.core.llm_observer import llm_observer as _LLM_OBSERVER
except Exception:                                     # 离线自测环境无 langchain-core 时跳过
    _LLM_OBSERVER = None

logger = get_logger(__name__)                         # 本模块的日志器，name 用当前模块名

# ── 自定义 httpx 客户端：绕过系统代理 ───────────────────────────
# 背景：Windows 系统代理或 HTTPS_PROXY 环境变量会被 httpx 默认探测到，
#       导致 DeepSeek 请求经代理后 TLS 握手失败。DeepSeek 国内可直连，无需代理。
# trust_env=False 表示：完全忽略系统代理和相关环境变量。
# limits=连接池上限：高并发时复用 keep-alive 连接，避免每次请求重新握手。
_HTTP_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=30.0)
_HTTP_ASYNC_CLIENT = httpx.AsyncClient(               # 异步客户端（给 ainvoke/astream 用）
    trust_env=False,
    timeout=httpx.Timeout(120.0, connect=15.0),       # 总超时 120 秒，建立连接超时 15 秒
    limits=_HTTP_LIMITS,
)
_HTTP_SYNC_CLIENT = httpx.Client(                     # 同步客户端（给 invoke 用）
    trust_env=False,
    timeout=httpx.Timeout(120.0, connect=15.0),
    limits=_HTTP_LIMITS,
)
# ── Agent 类型 → 逻辑模型键 的路由表 ────────────────────────────
# 值是「逻辑模型键」，不是具体模型名；实际 API 模型名统一由配置中心 DEEPSEEK_MODEL_CHAT 决定。
# 需要给某类业务单独指定模型时，在 _MODEL_ID_MAP 里把逻辑键映射到具体模型 ID 即可。
_AGENT_MODEL_ROUTING: dict[str, str] = {
    "qa":                      "default",   # 规程问答
    "safety_exam_subjective":  "default",   # 考核卷-简答题批改
    "safety_exam_case":        "default",   # 考核卷-案例分析题批改
    "opreport":                "default",   # 运行报告审查
    "critic":                  "default",   # 质疑评审 Agent
    "summary":                 "default",   # 结果汇总 Agent
    "intent":                  "default",   # 意图识别
    "summarize":               "default",   # 对话摘要压缩
}

# 逻辑模型键 → 实际 API 模型 ID（可选覆盖表）。留空 = 一律用 settings.deepseek_model_chat。
_MODEL_ID_MAP: dict[str, str] = {}

class LLMFactory:
    """大模型工厂（统一获取模型的唯一入口）。
    用 @classmethod 定义方法，意味着不用创建对象、直接用 LLMFactory.get_llm(...) 调用。

    用法：
        llm = LLMFactory.get_llm("qa")                              # 普通模型
        structured = LLMFactory.get_structured_llm("opreport", 某Schema)  # 结构化输出模型
        response = await llm.ainvoke(messages)
    """

    _instances: dict[str, BaseChatModel] = {}   # 类变量：模型实例缓存（缓存键 → 模型），全类共享

    @classmethod
    def _get_settings(cls):
        """内部小工具：取配置对象。"""
        return get_settings()



    @classmethod
    def _build_model_kwargs(cls, model_key: str) -> dict[str, Any]:
        """内部方法：组装 init_chat_model 需要的所有参数（DeepSeek 走 OpenAI 兼容接口）。"""
        settings = cls._get_settings()             # 取配置
        # 实际 API 模型名：优先查覆盖表，否则用 .env.local 的 DEEPSEEK_MODEL_CHAT
        model_id = _MODEL_ID_MAP.get(model_key) or settings.deepseek_model_chat

        kwargs = {
            "model": model_id,                     # 模型名，如 "deepseek-chat"
            "model_provider": "openai",            # 强制走 langchain-openai（DeepSeek 兼容 OpenAI 接口）
            "temperature": 0,                      # 默认 0：评分/批改要稳定输出
            "api_key": settings.deepseek_api_key,  # 来自 .env.local
            "base_url": settings.deepseek_base_url,# DeepSeek 接口地址
            "max_retries": 0,                      # 模型层不重试；重试统一由 retry.py（3.5）管
            "http_async_client": _HTTP_ASYNC_CLIENT,  # 用上面绕过代理的异步客户端
            "http_client": _HTTP_SYNC_CLIENT,         # 同步客户端
        }
        if _LLM_OBSERVER is not None:
            kwargs["callbacks"] = [_LLM_OBSERVER]  # 全局 LLM 可观测回调（调用次数 / token 用量）
        # extra_body 由配置决定（不再硬编码 thinking 参数，换 OpenAI 兼容网关不会崩）
        raw_extra = (getattr(settings, "llm_extra_body", "") or "").strip()
        if raw_extra:
            try:
                import json as _json
                parsed_extra = _json.loads(raw_extra)
                if isinstance(parsed_extra, dict) and parsed_extra:
                    kwargs["extra_body"] = parsed_extra
            except Exception as e:
                logger.warning("llm_factory.invalid_extra_body", error=str(e))
        return kwargs
    @classmethod
    def get_llm(
        cls,
        agent_type: str,             # Agent 类型，必须在路由表里
        temperature: float = 0,      # 温度：对话类可传 0.3~0.7，评分类保持 0
        streaming: bool = False,     # 是否流式输出（问答等对话场景用）
    ) -> BaseChatModel:
        """按 Agent 类型获取模型实例（带缓存）。
        相同 (模型, 温度, 是否流式) 的组合只会创建一次，之后复用。"""
        if agent_type not in _AGENT_MODEL_ROUTING:        # 校验：不认识的类型直接报错（早暴露问题）
            raise ValueError(
                f"未知 agent_type: '{agent_type}'，"
                f"可用类型：{list(_AGENT_MODEL_ROUTING.keys())}"
            )
        model_key = _AGENT_MODEL_ROUTING[agent_type]  # 查路由表，拿到模型标识符(模型厂商)
        # 用「模型_温度_是否流式」拼一个缓存键：不同组合各缓存一份
        cache_key = f"{model_key}_{temperature}_{streaming}"
        if cache_key not in cls._instances:  # 缓存里没有才新建
            kwargs = cls._build_model_kwargs(model_key)  # 组装基础参数
            kwargs["temperature"] = temperature           # 覆盖温度
            kwargs["streaming"] = streaming               # 设置是否流式
            llm = init_chat_model(**kwargs)               # 真正创建模型（** 表示把字典展开成关键字参数）
            cls._instances[cache_key] = llm               # 存进缓存
            logger.info(  # 记一条结构化日志，便于观察
                "llm_factory.model_initialized",
                agent_type=agent_type, model_key=model_key,
                temperature=temperature, streaming=streaming,
            )
        return cls._instances[cache_key]

    @classmethod
    def get_structured_llm(
        cls,
        agent_type: str,
        output_schema: Type[BaseModel],   # 期望的输出结构（一个 Pydantic 模型类）
        temperature: float = 0,
    ) -> Runnable:
        """获取「绑定了结构化输出 Schema」的模型。
        调用它的 ainvoke 后，直接返回一个 output_schema 类型的对象（不是文本）。"""
        llm = cls.get_llm(agent_type, temperature=temperature)             # 先拿普通模型
        # 绑定 Pydantic 结构；method="function_calling" 是 DeepSeek 必须的（回顾 2.3）
        return llm.with_structured_output(output_schema, method="function_calling")

    @classmethod
    def clear_cache(cls) -> None:
        """清空模型实例缓存（测试时用）。"""
        cls._instances.clear()
        logger.info("llm_factory.cache_cleared")

# ── 模块级便捷函数（Agent 代码里的推荐写法）────────────────────────
# 比写 LLMFactory.get_llm(...) 更简洁，直接 from llm_factory import get_llm 即可。

def get_llm(agent_type: str, temperature: float = 0, streaming: bool = False) -> BaseChatModel:
    """LLMFactory.get_llm 的便捷入口。"""
    return LLMFactory.get_llm(agent_type, temperature=temperature, streaming=streaming)


def get_structured_llm(agent_type: str, output_schema: Type[BaseModel]) -> Runnable:
    """LLMFactory.get_structured_llm 的便捷入口。"""
    return LLMFactory.get_structured_llm(agent_type, output_schema)

if __name__ == '__main__':

    import asyncio
    from langchain_core.messages import HumanMessage, SystemMessage
    from pydantic import Field

    async def main():
        # llm = LLMFactory.get_llm("qa")  # 通过工厂拿模型
        # resp = await llm.ainvoke([HumanMessage(content="用一句话介绍 Python")])
        class PersonInfo(BaseModel):
            name: str = Field(description="姓名")
            age: int = Field(description="年龄（整数）")

        llm_struct = get_structured_llm("qa", PersonInfo)
        messages = [SystemMessage(content="你负责从文本中抽取任务信息"),
                    HumanMessage(content="我叫小明，今年25岁")]

        result = await llm_struct.ainvoke(messages)
        print(f"{result}")
        print(f"{result.name}")
        print(f"{result.model_dump()}")


    asyncio.run(main())






