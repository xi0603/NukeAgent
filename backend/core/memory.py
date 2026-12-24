# backend/core/memory.py

from typing import Optional
from langgraph.checkpoint.memory import MemorySaver
from langchain_core.messages import BaseMessage, HumanMessage, AIMessage, SystemMessage

from backend.core.logger import get_logger

logger = get_logger(__name__)

# 每个 Agent 独立的 MemorySaver 实例
# 不同 Agent 的 State schema 不同，共用同一个 MemorySaver 会导致
# msgpack 序列化时 schema 字段冲突，必须隔离
_memory_savers: dict[str, MemorySaver] = {}

# ── 可选持久化 Checkpointer（checkpoint_backend=postgres）────────────
# 启用后：所有 Agent 共享同一个 AsyncPostgresSaver（表由 setup() 幂等创建）；
# 用 _NamespacedCheckpointer 给 thread_id 加 "agent:" 前缀实现 Agent 间隔离。
# 未启用/初始化失败 → 自动退回进程内 MemorySaver，不阻断启动。
_persistent_saver = None
_persistent_pool = None


class _NamespacedCheckpointer:
    """代理 checkpointer：把 config/thread_id 自动加上 "{agent_type}:" 前缀。

    目的：多个 Agent 共用同一份 Postgres 检查点表时，相同 thread_id 也不会互相覆盖。
    前缀是幂等的（已带前缀的不重复加），所以 aput 返回的 config 回传给 aput_writes 仍然正确。
    """

    def __init__(self, inner, agent_type: str):
        self._inner = inner
        self._agent = agent_type
        self._prefix = f"{agent_type}:"

    def _rewrite(self, config):
        if not isinstance(config, dict):
            return config
        cfg = dict(config)
        conf = dict(cfg.get("configurable") or {})
        tid = conf.get("thread_id")
        if isinstance(tid, str) and not tid.startswith(self._prefix):
            conf["thread_id"] = self._prefix + tid
        cfg["configurable"] = conf
        return cfg

    async def aget_tuple(self, config):
        return await self._inner.aget_tuple(self._rewrite(config))

    def alist(self, config, *, filter=None, before=None, limit=None):
        return self._inner.alist(self._rewrite(config), filter=filter, before=before, limit=limit)

    async def aput(self, config, checkpoint, metadata, new_versions):
        return await self._inner.aput(self._rewrite(config), checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        return await self._inner.aput_writes(
            self._rewrite(config), writes, task_id, task_path=task_path
        )

    async def adelete_thread(self, thread_id):
        tid = thread_id if str(thread_id).startswith(self._prefix) else self._prefix + str(thread_id)
        return await self._inner.adelete_thread(tid)

    def __getattr__(self, name):
        # get_next_version / aget_next_version / serde 等其余接口原样透传
        return getattr(self._inner, name)


def _libpq_url(database_url: str) -> str:
    """SQLAlchemy 的 postgresql+asyncpg:// → psycopg 可用的 postgresql://"""
    return database_url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def init_persistent_checkpointer() -> bool:
    """
    按配置初始化持久化 Checkpointer（在 FastAPI lifespan 中、任何图编译之前调用）。
    返回是否成功启用；失败只记录日志并退回 MemorySaver。
    """
    global _persistent_saver, _persistent_pool

    from backend.config import get_settings
    settings = get_settings()
    if getattr(settings, "checkpoint_backend", "memory").lower() != "postgres":
        return False

    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg_pool import AsyncConnectionPool

        conninfo = settings.checkpoint_postgres_url or _libpq_url(settings.database_url)
        pool = AsyncConnectionPool(conninfo=conninfo, max_size=10, open=False)
        await pool.open(wait=True)
        saver = AsyncPostgresSaver(pool)
        await saver.setup()                      # 幂等建表（checkpoints / checkpoint_blobs / checkpoint_writes）
        _persistent_pool = pool
        _persistent_saver = saver
        logger.info("memory.persistent_checkpointer_ready", backend="postgres")
        return True
    except Exception as e:
        logger.error("memory.persistent_checkpointer_init_failed", error=str(e))
        _persistent_saver = None
        _persistent_pool = None
        return False


async def close_persistent_checkpointer() -> None:
    """应用关闭时释放 Postgres 连接池。"""
    global _persistent_saver, _persistent_pool
    pool = _persistent_pool
    _persistent_saver = None
    _persistent_pool = None
    if pool is not None:
        try:
            await pool.close()
            logger.info("memory.persistent_checkpointer_closed")
        except Exception as e:
            logger.warning("memory.persistent_checkpointer_close_failed", error=str(e))


def is_persistent_checkpointer_active() -> bool:
    """当前是否已成功启用 Postgres 持久化 Checkpointer。"""
    return _persistent_saver is not None


def get_memory_saver(agent_type: str = "default"):
    """
    获取指定 Agent 类型的 Checkpointer。

    默认：进程内 MemorySaver（进程重启后历史丢失）。
    启用 checkpoint_backend=postgres：返回挂载在 AsyncPostgresSaver 上的
    _NamespacedCheckpointer（重启/多实例共享，HITL 暂停点不丢）。

    Args:
        agent_type: Agent 标识符，如 "qa" / "safety_exam" / "opreport" / "critic" / "summary"

    Returns:
        传给 StateGraph.compile(checkpointer=...) 的 checkpointer
    """
    if _persistent_saver is not None:
        return _NamespacedCheckpointer(_persistent_saver, agent_type)

    if agent_type not in _memory_savers:
        _memory_savers[agent_type] = MemorySaver()
        logger.info("memory.saver_initialized", agent=agent_type)
    return _memory_savers[agent_type]


def build_thread_id(operator_id: str, session_id: str) -> str:
    """
    构建 LangGraph Checkpointer 使用的 thread_id。

    格式：operator_{operator_id}_session_{session_id}
    同一运行人员的不同会话有独立的历史，互不干扰。

    Example:
        build_thread_id("abc123", "xyz789")
        → "operator_abc123_session_xyz789"
    """
    return f"operator_{operator_id}_session_{session_id}"


def build_config(operator_id: str, session_id: str) -> dict:
    """
    构建 LangGraph 调用所需的 config 字典。

    用法：
        config = build_config(operator_id, session_id)
        result = await graph.ainvoke(state, config=config)

    Returns:
        {"configurable": {"thread_id": "operator_xxx_session_yyy"}}
    """
    return {
        "configurable": {
            "thread_id": build_thread_id(operator_id, session_id),
        }
    }


def trim_messages_to_window(
    messages: list[BaseMessage],
    window_size: int = 10,
) -> list[BaseMessage]:
    """
    滑动窗口裁剪：保留最近 window_size 轮对话。
    SystemMessage 始终保留在最前，不受 window_size 限制。

    Args:
        messages:    当前完整消息列表
        window_size: 保留的对话轮数（1轮 = 1 Human + 1 AI），默认 10 轮

    Returns:
        裁剪后的消息列表
    """
    system_messages  = [m for m in messages if isinstance(m, SystemMessage)]
    dialogue_messages = [m for m in messages if not isinstance(m, SystemMessage)]
    max_dialogue_messages = window_size * 2   # 1轮 = 2条消息

    if len(dialogue_messages) <= max_dialogue_messages:
        return messages   # 未超出窗口，不裁剪

    trimmed = dialogue_messages[-max_dialogue_messages:]

    logger.info(
        "memory.window_trimmed",
        original=len(dialogue_messages),
        kept=len(trimmed),
        window_size=window_size,
    )

    return system_messages + trimmed

def should_trigger_summary(
    messages: list[BaseMessage],
    threshold: int = 10,
) -> bool:
    """
    判断对话轮数是否超过阈值，决定是否触发摘要压缩。

    Args:
        messages:  当前消息列表
        threshold: 触发压缩的轮数阈值，默认 10 轮

    Returns:
        True → 需要压缩
    """
    dialogue_count = sum(1 for m in messages if isinstance(m, (HumanMessage, AIMessage)))
    rounds = dialogue_count // 2        # 每轮 = Human + AI 两条消息
    return rounds >= threshold          # 对话轮数达到阈值即触发压缩

async def compress_to_summary(
    messages: list[BaseMessage],
    existing_summary: Optional[str] = None,
) -> str:
    """
    将历史对话压缩为结构化运行人员画像摘要。

    增量压缩：传入 existing_summary 防止已记录内容被重复写入。

    Args:
        messages:         待压缩的历史消息列表
        existing_summary: 上次的摘要（可选）

    Returns:
        压缩后的摘要文本
    """
    from langchain_core.messages import HumanMessage as LCHuman
    from backend.core.llm_factory import get_llm

    SUMMARY_PROMPT = """请将以下运行人员对话压缩为结构化运行人员画像摘要。

【压缩规则】
必须保留：运行人员明确不理解的知识点 / 反复出现的薄弱点 / 运行背景新增信息
选择性保留：已掌握知识点（简短标注）/ 培训进度信息
可以丢弃：已在上次摘要记录的内容 / 闲聊 / 已解决且理解的问题

【上一次摘要】
{previous_summary}

【本次新增对话】
{new_conversations}

请直接输出摘要文本，不要加任何前缀。"""

    conversation_text = "\n".join([
        f"{'运行人员' if isinstance(m, HumanMessage) else 'AI'}：{m.text if hasattr(m, 'text') and not callable(m.text) else str(m.content)}"
        for m in messages
        if isinstance(m, (HumanMessage, AIMessage))
    ])

    prompt_text = SUMMARY_PROMPT.format(
        previous_summary=existing_summary or "（无上次摘要）",
        new_conversations=conversation_text,
    )

    llm = get_llm("summarize")
    response = await llm.ainvoke([LCHuman(content=prompt_text)])
    summary = (
        response.content if isinstance(response.content, str)
        else str(response.content)
    ).strip()

    logger.info(
        "memory.summary_generated",
        input_messages=len(messages),
        summary_length=len(summary),
    )
    return summary

if __name__ == '__main__':
    # ── 测试 2：滑动窗口裁剪 ─────────────────────────────────────
    messages = [SystemMessage(content="你是培训助手")]
    print(messages[0].text)
    print(messages[0].content)
    for i in range(1, 7):  # 模拟 6 轮对话
        messages.append(HumanMessage(content=f"问题{i}"))
        messages.append(AIMessage(content=f"回答{i}"))
    # # print(f'messages: {messages}')
    # # trimmed = trim_messages_to_window(messages, window_size=3)
    # # print(f'trimmed: {trimmed}')

    import asyncio
    async def main():
        if should_trigger_summary(messages, threshold=3):
            summary = await compress_to_summary(messages)
            print(f'summary:{summary}')
    asyncio.run(main())
