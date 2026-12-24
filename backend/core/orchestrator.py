# backend/core/orchestrator.py
# Orchestrator：Agent 编排服务
# 职责：接收 API 层请求 → 意图路由 → 单 Agent 直达 / 多 Agent 串联 Pipeline

from __future__ import annotations

import asyncio
import time
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field
from langchain_core.messages import HumanMessage, AIMessage

from backend.core.logger import get_logger
from backend.core.retry import (                    # 重试降级装饰器（来自 3.5，不在本章重讲）
    with_retry,
    fallback_message,
    is_retryable_error,
    RETRYABLE_ERRORS,
    MAX_RETRIES,
    RETRY_DELAYS,
)
from backend.core.exceptions import (               # 统一异常体系（来自 3.3，不在本章重讲）
    AgentExecutionError,
    PipelineError,
    IntentRouteError,
    ConcurrencyLimitError,
)
from backend.core.observability import (             # 可观测性：trace span + 指标
    AGENT_FALLBACK_TOTAL,
    AGENT_REQUEST_DURATION,
    AGENT_REQUESTS_TOTAL,
    reset_current_agent,
    reset_current_tenant,
    set_current_agent,
    set_current_tenant,
    trace_span,
)
from backend.core.distributed import concurrency_slot        # 高并发：两级闸门（Redis 可选 / 本地兜底）
from backend.core.cost_guard import get_token_budget        # 成本治理：按租户每日 token 预算
from backend.core.circuit_breaker import get_circuit_breaker  # 熔断器：下游持续故障快速失败

logger = get_logger(__name__)


def _estimated_tokens_per_request() -> int:
    """每次请求的预算预扣估算值（0 = 不预扣，只做 check）。"""
    try:
        from backend.config import get_settings
        return int(getattr(get_settings(), "llm_estimated_tokens_per_request", 3000) or 0)
    except Exception:
        return 3000


def _job_total_deadline() -> float:
    """后台重任务（整图批改/审查）的 with_retry 总 deadline（默认 900s）。"""
    try:
        from backend.config import get_settings
        val = float(getattr(get_settings(), "retry_job_total_deadline_seconds", 900.0) or 900.0)
        return val if val > 0 else 900.0
    except Exception:
        return 900.0


class ExecutionMode(str, Enum):
    """执行模式：决定一个请求怎么跑。"""
    SINGLE   = "single"     # 单 Agent 直达（最常见）
    PIPELINE = "pipeline"   # 多 Agent 串联（如取照全链路）
    CLARIFY  = "clarify"    # 澄清对话（意图不明，需追问）


class AgentType(str, Enum):
    """五个 Agent 的类型标识（继承 str，可直接当字符串用）。"""
    QA           = "qa"          # 规程知识问答（第 5 章）
    SAFETY_EXAM  = "safety_exam" # 安全生产月考核（第 6 章）
    OPREPORT     = "opreport"    # 运行报告审查（第 4 章）
    CRITIC       = "critic"      # 质疑评审：对运行报告/试卷批改结果挑刺、打分、判合理性
    SUMMARY      = "summary"     # 结果汇总：融合上游结果 + 质疑意见 + 人工决策，产出最终结果

class AgentRequest(BaseModel):
    """所有 Agent 请求的统一入参 Schema"""
    operator_id:    str = Field(..., description="发起请求的运行人员 ID")
    tenant_id:     str = Field(default="tenant_default", description="租户 ID")
    session_id:    str = Field(..., description="会话 ID，用于 thread_id 拼接")
    agent_type:    AgentType = Field(..., description="目标 Agent 类型")
    user_message:  str = Field(..., description="用户输入的原始文本")
    context:       dict[str, Any] = Field(default_factory=dict, description="附加上下文（文件路径/历史数据等）")
    pipeline_mode: bool = Field(default=False, description="是否强制走串联 Pipeline")

    @property
    def thread_id(self) -> str:
        """LangGraph Checkpointer 使用的线程 ID（与各 Agent 的 build_thread_id 格式一致）"""
        return f"operator_{self.operator_id}_session_{self.session_id}"


class AgentResponse(BaseModel):
    """所有 Agent 响应的统一出参 Schema"""
    success:       bool = Field(..., description="执行是否成功")
    agent_type:    AgentType = Field(..., description="实际执行的 Agent 类型")
    content:       str = Field(default="", description="主要文本响应内容")
    structured:    Optional[dict[str, Any]] = Field(default=None, description="结构化数据（评分/报告等）")
    fallback_used: bool = Field(default=False, description="是否触发了降级处理")
    error_msg:     Optional[str] = Field(default=None, description="失败时的错误信息")
    metadata:      dict[str, Any] = Field(default_factory=dict, description="附加元数据")


class PipelineResult(BaseModel):
    """多 Agent 串联 Pipeline 的聚合结果（8.3 用到）"""
    steps:    list[AgentResponse] = Field(default_factory=list, description="各步骤结果列表")
    combined: dict[str, Any] = Field(default_factory=dict, description="聚合后的最终数据")

class Orchestrator:
    """
    Agent 编排服务。

    职责：
        - 单 Agent 模式：直接调用对应 Agent 的 LangGraph 图
        - 串联 Pipeline 模式：按顺序调用多个 Agent，前序输出注入后序输入
        - 澄清对话模式：返回结构化追问，等待用户补充信息后重新路由

    所有 Agent 图在首次使用时懒加载，避免启动时全量加载占用资源。
    """

    def __init__(self):
        # Agent 图注册表（懒加载，key=AgentType，value=编译后的 LangGraph）
        self._agent_graphs: dict[AgentType, Any] = {}

        # 串联 Pipeline 定义（触发条件 → Agent 执行顺序）
        self._pipelines: dict[str, list[AgentType]] = {
            # 质量闸门全链路：运行报告审查 → 质疑评审 → 结果汇总
            "opreport_quality_gate": [AgentType.OPREPORT, AgentType.CRITIC, AgentType.SUMMARY],
        }

        logger.info("orchestrator.initialized")

    def _get_agent_graph(self, agent_type: AgentType) -> Any:
        """
        懒加载 Agent 的 LangGraph 编译图。

        读取/写入：self._agent_graphs（图缓存字典）
        首次访问某 Agent 时才 import 并 build 它的图，之后复用缓存。
        各 Agent 图在对应章节（第 4-7 章）已实现，此处只负责按需取用。
        """
        if agent_type not in self._agent_graphs:        # 缓存里没有 → 首次加载
            if agent_type == AgentType.QA:
                from backend.agents.qa.graph import build_qa_graph          # 第 5 章
                self._agent_graphs[agent_type] = build_qa_graph()

            elif agent_type == AgentType.SAFETY_EXAM:
                from backend.agents.safety_exam.graph import build_safety_exam_graph      # 第 6 章
                self._agent_graphs[agent_type] = build_safety_exam_graph()

            elif agent_type == AgentType.OPREPORT:
                from backend.agents.opreport.graph import build_opreport_graph  # 第 4 章
                self._agent_graphs[agent_type] = build_opreport_graph()

            elif agent_type == AgentType.CRITIC:
                from backend.agents.critic.graph import build_critic_graph        # 质疑评审 Agent
                self._agent_graphs[agent_type] = build_critic_graph()

            elif agent_type == AgentType.SUMMARY:
                from backend.agents.summary.graph import build_summary_graph      # 结果汇总 Agent
                self._agent_graphs[agent_type] = build_summary_graph()

            else:
                raise ValueError(f"未知 AgentType: {agent_type}")

            logger.info(
                "orchestrator.agent_graph_loaded",
                agent_type=agent_type.value,
            )

        return self._agent_graphs[agent_type]           # 返回（缓存的）编译图

    async def handle(self, request: AgentRequest) -> AgentResponse:
        """
        统一请求处理入口。

        读取 request：pipeline_mode（决定单 Agent 还是 Pipeline）、agent_type、operator_id
        返回：AgentResponse（统一响应格式，无论成功失败都返回它，不向上抛异常）

        流程：
            1. 判断执行模式（单 Agent / Pipeline）
            2. 分发到对应执行方法
            3. 返回统一格式的 AgentResponse

        【可观测】整个调用包在 orchestrator.handle span 里；
                结束时记 agent 请求数 / 耗时 / 降级次数（Prometheus 指标）。
        """
        agent_name = request.agent_type.value

        # ── 成本闸门：原子预扣估算额度（防并发 TOCTOU 超支），结束在 finally 释放 ──
        budget = get_token_budget()
        reserve_amount = _estimated_tokens_per_request()
        budget_ok = (
            budget.reserve(request.tenant_id, reserve_amount)
            if reserve_amount > 0 else budget.check(request.tenant_id)[0]
        )
        if not budget_ok:
            logger.warning("orchestrator.token_budget_exhausted",
                           tenant_id=request.tenant_id, agent_type=agent_name)
            return AgentResponse(
                success=False,
                agent_type=request.agent_type,
                content="今日 AI 调用额度已用完，请明日再试或联系管理员。",
                fallback_used=True,
                error_msg="llm daily token budget exhausted",
            )

        started = time.perf_counter()
        status = "error"
        agent_token = set_current_agent(agent_name)     # 让 LLM 回调知道当前是哪个 Agent
        tenant_token = set_current_tenant(request.tenant_id)   # 成本记账按租户归属

        try:
            with trace_span("orchestrator.handle", agent=agent_name,
                            operator_id=request.operator_id,
                            tenant_id=request.tenant_id,
                            pipeline=request.pipeline_mode):
                logger.info(
                    "orchestrator.handle_start",
                    agent_type=agent_name,
                    operator_id=request.operator_id,
                    pipeline_mode=request.pipeline_mode,
                )

                try:
                    if request.pipeline_mode:                    # 强制串联模式
                        # 前端"取照全流程辅导"按钮等直接触发
                        result = await self._run_pipeline(request)        # 跑多 Agent（8.3）
                        response = self._aggregate_pipeline(result, request)  # 聚合成统一响应（8.3）
                    else:                                        # 默认：单 Agent 直达
                        response = await self._run_single_agent(request)

                    status = "success" if response.success else "failed"
                    if response.fallback_used:
                        AGENT_FALLBACK_TOTAL.inc({"agent": agent_name})
                    return response

                except Exception as e:                           # 兜底：任何异常都转成失败响应，不抛给上层
                    logger.error(
                        "orchestrator.handle_failed",
                        agent_type=agent_name,
                        error=str(e),
                        exc_info=True,
                    )
                    return AgentResponse(
                        success=False,
                        agent_type=request.agent_type,
                        content="系统处理请求时遇到问题，请稍后再试。",  # 给用户的友好兜底文案
                        error_msg=str(e),
                    )
        finally:
            if reserve_amount > 0:
                budget.release(request.tenant_id, reserve_amount)
            AGENT_REQUESTS_TOTAL.inc({"agent": agent_name, "status": status})
            AGENT_REQUEST_DURATION.observe({"agent": agent_name}, time.perf_counter() - started)
            reset_current_agent(agent_token)
            reset_current_tenant(tenant_token)

    def _build_initial_state(self, request: AgentRequest) -> dict:
        """构建 LangGraph 输入 State（统一三件套 + context 展开），handle/stream 共用。"""
        return {
            "messages": [HumanMessage(content=request.user_message)],  # 用户消息
            "operator_id": request.operator_id,
            "tenant_id": request.tenant_id,
            "session_id": request.session_id,
            **request.context,                           # 附加上下文（如文件路径、运行报告结果）平铺进 State
        }

    def _build_config(self, request: AgentRequest) -> dict:
        """LangGraph 运行配置：thread_id 命中 MemorySaver 检查点。"""
        return {"configurable": {"thread_id": request.thread_id}}

    async def stream_events(self, request: AgentRequest):
        """
        统一流式执行入口（SSE 类接口唯一入口，与 handle() 共享同一套治理）。

        治理项与 handle() 一致：租户 token 预算 → contextvars → trace span →
        两级并发闸门（concurrency_slot）→ Prometheus 指标。

        yield 两类事件：
            {"type": "governance_error", "code": "budget_exhausted" | "busy", "content": 文案}
            {"type": "langgraph", "event": <LangGraph astream_events 原始事件>}
        图执行异常向上抛给调用方（调用方负责转成 SSE error 帧）。
        """
        agent_name = request.agent_type.value

        # ── 成本闸门：原子预扣估算额度，结束在 finally 释放 ──
        budget = get_token_budget()
        reserve_amount = _estimated_tokens_per_request()
        budget_ok = (
            budget.reserve(request.tenant_id, reserve_amount)
            if reserve_amount > 0 else budget.check(request.tenant_id)[0]
        )
        if not budget_ok:
            logger.warning("orchestrator.stream_budget_exhausted",
                           tenant_id=request.tenant_id, agent_type=agent_name)
            AGENT_FALLBACK_TOTAL.inc({"agent": agent_name})
            yield {
                "type": "governance_error",
                "code": "budget_exhausted",
                "content": "今日 AI 调用额度已用完，请明日再试或联系管理员。",
            }
            return

        started = time.perf_counter()
        status = "error"
        agent_token = set_current_agent(agent_name)
        tenant_token = set_current_tenant(request.tenant_id)
        try:
            with trace_span("orchestrator.stream", agent=agent_name,
                            operator_id=request.operator_id,
                            tenant_id=request.tenant_id):
                breaker = get_circuit_breaker(f"agent:{agent_name}")
                attempt = 0
                skip_messages_on_retry = False     # 检查点已写入用户消息时，重试不再重复追加
                while True:
                    streamed_token = False
                    graph = None
                    config = None
                    if not breaker.allow_request():
                        logger.warning("orchestrator.stream_circuit_open", agent_type=agent_name)
                        status = "fallback"
                        AGENT_FALLBACK_TOTAL.inc({"agent": agent_name})
                        yield {
                            "type": "fallback",
                            "code": "circuit_open",
                            "content": fallback_message(agent_name),
                        }
                        break
                    try:
                        async with concurrency_slot(agent_name):
                            graph = self._get_agent_graph(request.agent_type)
                            initial_state = self._build_initial_state(request)
                            if skip_messages_on_retry:
                                initial_state["messages"] = []
                            config = self._build_config(request)
                            async for evt in graph.astream_events(
                                initial_state, config=config, version="v2"
                            ):
                                if evt.get("event") == "on_chat_model_stream":
                                    streamed_token = True
                                yield {"type": "langgraph", "event": evt}
                        breaker.record_success()
                        status = "success"
                        break
                    except ConcurrencyLimitError as e:
                        breaker.record_neutral()
                        logger.warning("orchestrator.stream_concurrency_rejected",
                                       agent_type=agent_name, error=str(e))
                        status = "rejected"
                        AGENT_FALLBACK_TOTAL.inc({"agent": agent_name})
                        yield {
                            "type": "governance_error",
                            "code": "busy",
                            "content": "当前请求量较大，服务繁忙，请稍后重试。",
                        }
                        break
                    except Exception as e:
                        if not is_retryable_error(e):
                            breaker.record_neutral()
                            raise
                        breaker.record_failure()
                        # 流式兜底：已向前端吐出 token 后不能重跑（会拼接重复内容）→ 直接降级；
                        # 次数已满 → 降级；熔断器已打开 → 快速降级；否则指数退避重试。
                        if streamed_token or attempt >= MAX_RETRIES:
                            logger.error(
                                "orchestrator.stream_fallback", agent_type=agent_name,
                                attempt=attempt + 1, error=str(e),
                            )
                            status = "fallback"
                            AGENT_FALLBACK_TOTAL.inc({"agent": agent_name})
                            yield {
                                "type": "fallback",
                                "code": "retryable_exhausted",
                                "content": fallback_message(agent_name),
                                "error": str(e),
                            }
                            break
                        if not breaker.allow_request():
                            logger.warning("orchestrator.stream_circuit_open",
                                           agent_type=agent_name, error=str(e))
                            status = "fallback"
                            AGENT_FALLBACK_TOTAL.inc({"agent": agent_name})
                            yield {
                                "type": "fallback",
                                "code": "circuit_open",
                                "content": fallback_message(agent_name),
                                "error": str(e),
                            }
                            break
                        breaker.record_neutral()   # 只用于探测是否放行，下轮循环顶部会重新申请名额
                        # 重试前检查：若失败尝试已把用户消息写入检查点，重试时不再重复追加
                        if graph is not None and config is not None:
                            try:
                                snap = await graph.aget_state(config)
                                vals = (snap.values if snap else None) or {}
                                msgs = vals.get("messages") or []
                                if msgs:
                                    last = msgs[-1]
                                    text = getattr(last, "content", "") or getattr(last, "text", "")
                                    if str(text) == request.user_message:
                                        skip_messages_on_retry = True
                            except Exception:
                                pass
                        from backend.core.retry import _backoff_delay
                        delay = _backoff_delay(attempt)
                        logger.warning(
                            "orchestrator.stream_retry", agent_type=agent_name,
                            attempt=attempt + 1, delay=round(delay, 3), error=str(e),
                        )
                        attempt += 1
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    except BaseException:
                        # 客户端断开（GeneratorExit）/ 任务取消：归还半开探测名额
                        breaker.record_neutral()
                        raise
        finally:
            if reserve_amount > 0:
                budget.release(request.tenant_id, reserve_amount)
            AGENT_REQUESTS_TOTAL.inc({"agent": agent_name, "status": status})
            AGENT_REQUEST_DURATION.observe({"agent": agent_name}, time.perf_counter() - started)
            reset_current_agent(agent_token)
            reset_current_tenant(tenant_token)

    async def _run_single_agent(self, request: AgentRequest) -> AgentResponse:
        """
        单 Agent 直达模式：直接调用目标 Agent 的 LangGraph 图。

        读取 request：agent_type / user_message / operator_id / tenant_id / session_id / context
        返回：AgentResponse（从 Agent 图最终 State 提取 content + structured + fallback_used）
        使用 with_retry 包装，自动处理重试和降级（来自 3.5）。
        """
        graph = self._get_agent_graph(request.agent_type)    # 懒加载取出目标 Agent 图

        # 构建 LangGraph 输入 State（统一三件套 + context 展开）
        initial_state = self._build_initial_state(request)

        config = self._build_config(request)

        async def _prepare_retry():
            """重试前检查：若上次尝试已把用户消息写入检查点，则重试时不再重复追加。"""
            try:
                snap = await graph.aget_state(config)
                vals = (snap.values if snap else None) or {}
                msgs = vals.get("messages") or []
                if msgs:
                    last = msgs[-1]
                    text = getattr(last, "content", "") or getattr(last, "text", "")
                    if str(text) == request.user_message:
                        initial_state["messages"] = []
            except Exception:
                pass

        # 并发闸门放在每次重试内部：退避等待期间不占用配额（避免慢重试堵死舱壁）
        @with_retry(agent_type=request.agent_type.value, before_retry=_prepare_retry)
        async def _invoke():
            async with concurrency_slot(request.agent_type.value):
                return await graph.ainvoke(initial_state, config=config)  # 真正跑 Agent 图

        try:
            result_state = await _invoke()               # 执行（失败时 with_retry 自动处理）
        except ConcurrencyLimitError as e:
            logger.warning(
                "orchestrator.concurrency_rejected",
                agent_type=request.agent_type.value,
                error=str(e),
            )
            return AgentResponse(
                success=False,
                agent_type=request.agent_type,
                content="当前请求量较大，服务繁忙，请稍后重试。",
                fallback_used=True,
                error_msg=str(e),
            )
        # 从最终 State 提取响应内容：优先取最后一条消息；
        # 降级/兜底返回的是普通 dict（无 messages 或 messages 为空），此时直接用 content 字段
        messages = result_state.get("messages") or []
        if messages:
            last_message = messages[-1]
            content = last_message.text if hasattr(last_message, "text") else str(last_message.content)
        else:
            content = result_state.get("content") or "系统处理请求时遇到问题，请稍后再试。"

        return AgentResponse(
            success=True,
            agent_type=request.agent_type,
            content=content,                             # 主文本响应
            structured=result_state.get("structured_output"),   # 结构化数据（报告/评分，若有）
            fallback_used=result_state.get("fallback_used", False),  # 是否走了降级
        )

    async def run_job(
        self,
        agent_type: AgentType,
        operator_id: str,
        tenant_id: str,
        session_id: str,
        initial_state: dict,
    ) -> dict:
        """后台重任务统一治理执行入口（job_queue handler 调用）。

        与 handle()/stream_events() 共用同一套治理：
          预算预扣 → contextvars → trace → 熔断/重试（并发槽在每次重试内部）→ 指标。
        失败（含重试耗尽进入降级）会抛异常，让 job_queue 按 max_attempts 重试/标 failed。
        """
        agent_name = agent_type.value
        budget = get_token_budget()
        reserve_amount = _estimated_tokens_per_request()
        budget_ok = (
            budget.reserve(tenant_id, reserve_amount)
            if reserve_amount > 0 else budget.check(tenant_id)[0]
        )
        if not budget_ok:
            raise RuntimeError("llm daily token budget exhausted")

        started = time.perf_counter()
        status = "error"
        agent_token = set_current_agent(agent_name)
        tenant_token = set_current_tenant(tenant_id)
        try:
            with trace_span("orchestrator.job", agent=agent_name, operator_id=operator_id,
                            tenant_id=tenant_id):
                graph = self._get_agent_graph(agent_type)
                config = {"configurable": {"thread_id": f"operator_{operator_id}_session_{session_id}"}}

                @with_retry(agent_type=agent_name, total_deadline=_job_total_deadline())
                async def _invoke():
                    async with concurrency_slot(agent_name):
                        return await graph.ainvoke(initial_state, config=config)

                result = await _invoke()
                # with_retry 重试耗尽会返回降级 dict（fallback_used=True 且无 messages）→ 视为失败
                if isinstance(result, dict) and result.get("fallback_used") and not result.get("messages"):
                    raise RuntimeError(str(result.get("content") or "agent fallback"))
                status = "success"
                return result
        finally:
            if reserve_amount > 0:
                budget.release(tenant_id, reserve_amount)
            AGENT_REQUESTS_TOTAL.inc({"agent": agent_name, "status": status})
            AGENT_REQUEST_DURATION.observe({"agent": agent_name}, time.perf_counter() - started)
            reset_current_agent(agent_token)
            reset_current_tenant(tenant_token)

    async def _run_pipeline(self, request: AgentRequest) -> PipelineResult:
        """
        多 Agent 串联 Pipeline 模式。

        读取 request：context["pipeline_key"]（选哪条 Pipeline）、operator_id 等
        返回：PipelineResult（steps=各步 AgentResponse 列表）

        前序 Agent 的 structured_output 自动注入后序 Agent 的 context，
        已完成步骤的结果持久化保存，失败不丢弃前序成果。
        """
        # 根据 context 中的 pipeline_key 选择对应 Pipeline（默认取照全链路）
        pipeline_key = request.context.get("pipeline_key", "opreport_quality_gate")

        if pipeline_key not in self._pipelines:          # 未知 key → 抛 PipelineError（来自 3.3）
            raise PipelineError(f"未知 Pipeline 类型: {pipeline_key}")

        agent_sequence = self._pipelines[pipeline_key]   # 取出该 Pipeline 的 Agent 执行顺序
        result = PipelineResult()                        # 准备收集各步结果

        # 初始上下文：从请求的 context 拷一份，后续逐步往里塞前序结果
        current_context = dict(request.context)

        for idx, agent_type in enumerate(agent_sequence):  # 按序执行每个 Agent
            # 为这一步构造独立的 AgentRequest（session_id 加 _step{idx} 后缀，避免检查点串台）
            step_request = AgentRequest(
                operator_id=request.operator_id,
                tenant_id=request.tenant_id,
                session_id=f"{request.session_id}_step{idx}",
                agent_type=agent_type,
                user_message=request.user_message,
                context=current_context,                 # 带上累积的上下文（含前序结果）
                pipeline_mode=False,                     # 单步内不再触发 Pipeline，防止递归
            )

            logger.info(
                "orchestrator.pipeline_step_start",
                step=idx + 1,
                total=len(agent_sequence),
                agent_type=agent_type.value,
            )

            step_response = await self._run_single_agent(step_request)  # 复用单 Agent 直达跑这一步
            result.steps.append(step_response)           # 记录本步结果

            if not step_response.success:                # 本步失败 → 保留已完成成果，终止后续
                logger.warning(
                    "orchestrator.pipeline_step_failed",
                    step=idx + 1,
                    agent_type=agent_type.value,
                    error=step_response.error_msg,
                )
                break                                    # 不再跑后面的步骤（但前面的结果已保存）

            # ★ 上下文传递：把本步的结构化输出注入累积上下文，供下一步使用
            if step_response.structured:
                current_context[f"{agent_type.value}_result"] = step_response.structured
                logger.info(
                    "orchestrator.pipeline_context_passed",
                    from_agent=agent_type.value,
                    keys=list(step_response.structured.keys()),
                )

                if agent_type == AgentType.OPREPORT:
                    current_context["target_type"] = "opreport"
                    current_context["target_id"] = step_response.structured.get("review_id", "")
                    current_context["target_payload"] = step_response.structured

                elif agent_type == AgentType.CRITIC:
                    # 质疑评审结果作为结果汇总 Agent 的输入；仅 pass 才继续自动汇总
                    current_context["critic_result"] = step_response.structured
                    if step_response.structured.get("verdict") != "pass":
                        logger.info(
                            "orchestrator.pipeline_critic_rejected",
                            target_id=step_response.structured.get("target_id", ""),
                            score=step_response.structured.get("reasonableness_score"),
                        )
                        break  # 质疑未通过 → 停在人在环，等待人工处理

        return result                                    # 返回各步聚合前的原始结果
    def _aggregate_pipeline(
        self,
        pipeline_result: PipelineResult,                # 各步结果
        request: AgentRequest,                          # 原始请求
    ) -> AgentResponse:
        """
        聚合 Pipeline 各步骤结果，返回统一 AgentResponse。

        读取 pipeline_result.steps（各步 AgentResponse）
        返回 AgentResponse：content=各步文本拼接，structured=combined（含每步明细）
        combined 字段包含所有步骤的结构化数据。
        """
        combined = {}                                    # 汇总每步的结构化明细
        all_contents = []                                # 收集每步的文本，最后拼接
        any_success = False                              # 只要有一步成功，整体就算部分成功

        for idx, step in enumerate(pipeline_result.steps):
            step_key = f"step_{idx + 1}"                 # step_1 / step_2 ...
            combined[step_key] = {                       # 记录这一步的元信息
                "agent_type": step.agent_type.value,
                "success": step.success,
                "structured": step.structured,
            }
            if step.success:
                any_success = True
                if step.content:
                    all_contents.append(step.content)    # 成功且有文本 → 收进待拼接列表

        return AgentResponse(
            success=any_success,                         # 任一步成功即 True
            agent_type=request.agent_type,
            content="\n\n---\n\n".join(all_contents),    # 各步文本用分隔线拼成一段
            structured=combined,                         # 结构化里带每步明细
            fallback_used=any(s.fallback_used for s in pipeline_result.steps),  # 任一步降级即标记
        )

# ──────────────────────────────────────────────────────────────
# 模块级单例（应用生命周期内复用）
# ──────────────────────────────────────────────────────────────
_orchestrator_instance: Optional[Orchestrator] = None    # 全局唯一实例（初始为空）


def get_orchestrator() -> Orchestrator:
    """获取 Orchestrator 单例（FastAPI 依赖注入使用）"""
    global _orchestrator_instance
    if _orchestrator_instance is None:                   # 第一次调用才创建
        _orchestrator_instance = Orchestrator()
    return _orchestrator_instance                        # 之后都返回同一个实例


if __name__ == "__main__":
    # 离线 schema 自测（不调用真实图 / 不需要外部服务）
    req = AgentRequest(
        operator_id="stu-001", session_id="sess-abc",
        agent_type=AgentType.QA, user_message="什么是AI？",
    )
    assert req.tenant_id == "tenant_default"
    assert req.pipeline_mode is False
    assert req.thread_id == "operator_stu-001_session_sess-abc"
    resp = AgentResponse(success=True, agent_type=AgentType.QA, content="回答")
    assert resp.fallback_used is False and resp.structured is None
    assert get_orchestrator() is get_orchestrator()
    print("orchestrator schema self-test passed ✅")
