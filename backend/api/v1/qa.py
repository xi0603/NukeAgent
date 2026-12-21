# backend/api/v1/qa.py

import json
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from backend.core.memory import build_thread_id
from backend.dependencies import get_current_user
from backend.core.logger import get_logger

router = APIRouter()
logger = get_logger(__name__)


# ── 请求 / 响应模型 ───────────────────────────────────────────

class ChatRequest(BaseModel):
    session_id:        str        = Field(..., min_length=1, max_length=128, description="会话 ID")
    course_id:         str | None = Field(None, max_length=64, description="规程分类 ID（可选，限定检索范围）")
    message:           str        = Field(..., min_length=1, max_length=2000)
    enable_web_search: bool       = Field(False, description="低置信度时是否先走 Web Search 再给 LLM")


class ChatResponse(BaseModel):
    session_id:    str
    answer:        str
    answer_mode:   str        # "rag" / "web_augmented" / "llm_direct" / "general"
    confidence:    float
    sources:       list[str]
    fallback_used: bool


class SessionMessage(BaseModel):
    role:       str   # "user" / "assistant"
    content:    str
    created_at: str


class HistoryResponse(BaseModel):
    session_id:  str
    messages:    list[SessionMessage]
    summary:     str | None
    total_turns: int

@router.post("/chat", response_model=ChatResponse)
async def chat(
    req: ChatRequest,
    current_user: dict = Depends(get_current_user),
):
    """规程问答：发送消息，获取 RAG 或 LLM 直答（非流式）"""
    # 用户级令牌桶限流（与 unified_chat 共用 chat:{user_id} 桶）
    from backend.core.distributed import check_rate_limit
    _allowed, _retry = await check_rate_limit(f"chat:{current_user['user_id']}")
    if not _allowed:
        raise HTTPException(status_code=429, detail=f"请求过于频繁，请 {max(1, int(_retry))} 秒后再试")

    from backend.core.guardrails import guard_input
    _guard = guard_input(req.message)
    if not _guard.allowed:
        logger.warning("guardrail.blocked", category=_guard.category, endpoint="qa.chat")
        return ChatResponse(
            session_id=req.session_id, answer=_guard.safe_reply,
            answer_mode="guardrail_blocked", confidence=0.0,
            sources=[], fallback_used=False,
        )

    # 统一经 Orchestrator.handle() 执行（单入口：预算闸门 / 并发闸门 / trace / 指标 / 重试降级）
    from backend.core.orchestrator import AgentRequest, AgentType, get_orchestrator
    agent_request = AgentRequest(
        operator_id=current_user["user_id"],
        tenant_id=current_user["tenant_id"],
        session_id=req.session_id,
        agent_type=AgentType.QA,
        user_message=req.message,
        context={
            "course_id": req.course_id,
            "query_type": "PRECISE",     # 占位初始值，classify_query_node 内部会动态覆盖
            "enable_web_search": req.enable_web_search,
            "web_search_results": [],    # 每轮重置，防止上轮搜索结果污染本轮 sources
        },
    )

    resp = await get_orchestrator().handle(agent_request)
    if not resp.success:
        err = (resp.error_msg or "").lower()
        code = (status.HTTP_503_SERVICE_UNAVAILABLE
                if ("budget" in err or "concurrency" in err)
                else status.HTTP_500_INTERNAL_SERVER_ERROR)
        logger.error("chat.invoke_error", error=resp.error_msg or resp.content)
        raise HTTPException(
            status_code=code,
            detail={"code": "AGENT_ERROR", "message": resp.content or resp.error_msg or "服务异常"},
        )

    structured = resp.structured or {}
    return ChatResponse(
        session_id=req.session_id,
        answer=resp.content,
        answer_mode=structured.get("answer_mode", "llm_direct"),
        confidence=float(structured.get("confidence", 0.0) or 0.0),
        sources=structured.get("sources", []) or [],
        fallback_used=resp.fallback_used,
    )

@router.post("/chat/stream")
async def chat_stream(
    req: ChatRequest,
    current_user: dict = Depends(get_current_user),
):
    """规程问答流式接口（SSE），与 /chat 入参相同，响应改为流式推送"""
    # 用户级令牌桶限流
    from backend.core.distributed import check_rate_limit
    _allowed, _retry = await check_rate_limit(f"chat:{current_user['user_id']}")
    if not _allowed:
        raise HTTPException(status_code=429, detail=f"请求过于频繁，请 {max(1, int(_retry))} 秒后再试")

    # 统一经 Orchestrator.stream_events() 执行（与 handle() 共享预算/并发/trace/指标治理）
    from backend.core.orchestrator import AgentRequest, AgentType, get_orchestrator
    agent_request = AgentRequest(
        operator_id=current_user["user_id"],
        tenant_id=current_user["tenant_id"],
        session_id=req.session_id,
        agent_type=AgentType.QA,
        user_message=req.message,
        context={
            "course_id": req.course_id,
            "query_type": "PRECISE",
            "enable_web_search": req.enable_web_search,
            "web_search_results": [],    # 每轮重置，防止上轮搜索结果污染本轮 sources
        },
    )
    orchestrator = get_orchestrator()

    # 只对这三个节点做 token 级流式推送
    _GENERATE_NODES = {"generate_rag", "generate_direct", "generate_general"}

    # 节点开始时推送的进度文案
    _PROGRESS_LABELS = {
        "classify_query":      "理解问题中...",
        "hyde_generate":       "理解问题中...",
        "multi_query_rewrite": "改写查询中...",
        "retrieve":            "召回相关文档...",
        "web_search":          "搜索互联网...",
        "generate_general":    "思考中...",
        "verify_groundedness": "校验引用一致性...",
        "repair_answer":       "重新组织回答...",
    }

    async def event_generator():
        answer_mode = "llm_direct"
        confidence  = 0.0
        sources: list[str] = []
        final_answer = ""
        groundedness: dict = {}

        # Prompt 注入护栏（入口拦截）
        from backend.core.guardrails import guard_input
        _guard = guard_input(req.message)
        if not _guard.allowed:
            logger.warning("guardrail.blocked", category=_guard.category, endpoint="qa.stream")
            yield {"data": json.dumps(
                {"type": "token", "content": _guard.safe_reply}, ensure_ascii=False)}
            yield {"data": json.dumps(
                {"type": "meta", "session_id": req.session_id,
                 "answer_mode": "guardrail_blocked", "confidence": 0.0, "sources": []},
                ensure_ascii=False)}
            yield {"data": json.dumps({"type": "done"})}
            return

        try:
            async for item in orchestrator.stream_events(agent_request):
                if item.get("type") == "governance_error":
                    yield {
                        "data": json.dumps(
                            {"type": "error", "message": item.get("content", "服务繁忙，请稍后重试")},
                            ensure_ascii=False,
                        )
                    }
                    return
                if item.get("type") == "fallback":
                    yield {"data": json.dumps(
                        {"type": "token", "content": item.get("content", "服务暂时不可用，请稍后再试。")},
                        ensure_ascii=False)}
                    yield {"data": json.dumps(
                        {"type": "meta", "session_id": req.session_id,
                         "answer_mode": "fallback", "confidence": 0.0, "sources": []},
                        ensure_ascii=False)}
                    yield {"data": json.dumps({"type": "done"})}
                    return

                event = item["event"]
                evt   = event["event"]
                node  = event.get("metadata", {}).get("langgraph_node", "")

                # ── 节点开始：推送进度提示 ──────────────────────
                if evt == "on_chain_start" and node in _PROGRESS_LABELS:
                    yield {
                        "data": json.dumps(
                            {"type": "progress", "stage": _PROGRESS_LABELS[node]},
                            ensure_ascii=False,
                        )
                    }

                # ── LLM 实时 token ──────────────────────────────
                elif evt == "on_chat_model_stream" and node in _GENERATE_NODES:
                    chunk = event["data"].get("chunk")
                    if chunk and chunk.content:
                        yield {
                            "data": json.dumps(
                                {"type": "token", "content": chunk.content},
                                ensure_ascii=False,
                            )
                        }

                # ── 节点结束：捕获元数据 ────────────────────────
                elif evt == "on_chain_end" and node in _GENERATE_NODES:
                    output = event["data"].get("output", {})
                    if isinstance(output, dict):
                        if output.get("answer"):
                            final_answer = output["answer"]
                        _mode = output.get("answer_mode")
                        if _mode:
                            answer_mode = _mode
                        _srcs = output.get("sources")
                        if _srcs is not None:
                            sources = _srcs
                        _so = output.get("structured_output") or {}
                        _conf = _so.get("confidence")
                        if _conf is not None:
                            confidence = _conf
                        if _so.get("groundedness"):
                            groundedness = _so["groundedness"]

                # ── 引用一致性校验结束：捕获最终答案 / 降级后的 answer_mode ──
                elif evt == "on_chain_end" and node == "verify_groundedness":
                    output = event["data"].get("output", {})
                    if isinstance(output, dict):
                        if output.get("answer"):
                            final_answer = output["answer"]
                        _so = output.get("structured_output") or {}
                        if _so.get("answer_mode"):
                            answer_mode = _so["answer_mode"]
                        if _so.get("sources") is not None:
                            sources = _so["sources"]
                        if _so.get("groundedness"):
                            groundedness = _so["groundedness"]

        except Exception as e:
            from backend.core.exceptions import MilvusConnectionError
            if isinstance(e, MilvusConnectionError):
                logger.warning("chat_stream.milvus_unavailable", error=str(e))
                yield {"data": json.dumps(
                    {"type": "token", "content": "⚠️ 知识库检索暂时不可用，请稍后重试或直接联系考官提问。"},
                    ensure_ascii=False)}
                yield {"data": json.dumps(
                    {"type": "meta", "session_id": req.session_id,
                     "answer_mode": "fallback", "confidence": 0.0, "sources": []},
                    ensure_ascii=False)}
                yield {"data": json.dumps({"type": "done"})}
                return
            logger.error("chat_stream.error", error=str(e), exc_info=True)
            yield {
                "data": json.dumps(
                    {"type": "error", "message": "流式输出异常，请使用普通接口重试"},
                    ensure_ascii=False,
                )
            }
            return

        # ── 元数据帧（流结束后一次性推送；answer 为 verify/repair 后的最终文本）──
        meta_payload = {
            "type":        "meta",
            "session_id":  req.session_id,
            "answer_mode": answer_mode,
            "confidence":  confidence,
            "sources":     sources,
        }
        if final_answer:
            meta_payload["answer"] = final_answer
        if groundedness:
            meta_payload["groundedness"] = groundedness
        yield {"data": json.dumps(meta_payload, ensure_ascii=False)}
        yield {"data": json.dumps({"type": "done"})}

    return EventSourceResponse(event_generator())

@router.get("/sessions/{session_id}/history", response_model=HistoryResponse)
async def get_session_history(
    session_id: str,
    current_user: dict = Depends(get_current_user),
):
    """获取会话历史消息与摘要"""
    from sqlalchemy import text as sa_text
    from langchain_core.messages import HumanMessage as LCHuman, AIMessage as LCAi
    from backend.dependencies import AsyncSessionLocal

    operator_id = current_user["user_id"]
    thread_id  = build_thread_id(operator_id, session_id)

    # ── ① 从 DB 读摘要 ────────────────────────────────────────
    summary = None
    try:
        async with AsyncSessionLocal() as db_session:
            result = await db_session.execute(
                sa_text(
                    "SELECT summary FROM qa_sessions "
                    "WHERE thread_id = :tid AND operator_id = :sid"
                ),
                {"tid": thread_id, "sid": operator_id},
            )
            row = result.fetchone()
            if row:
                summary = row[0]
    except Exception as e:
        logger.warning("get_history.db_error", error=str(e))

    # ── ② 从 MemorySaver 读消息历史 ──────────────────────────
    messages: list[SessionMessage] = []
    total_turns = 0
    try:
        # 复用 Orchestrator 缓存的 QA 图，避免每次查历史都重新编译
        from backend.core.orchestrator import AgentType, get_orchestrator
        graph  = get_orchestrator()._get_agent_graph(AgentType.QA)
        config = {"configurable": {"thread_id": thread_id}}
        state  = await graph.aget_state(config)
        if state and state.values:
            for msg in state.values.get("messages", []):
                content = (
                    msg.text
                    if hasattr(msg, "text") and not callable(msg.text)
                    else str(msg.content)
                )
                if isinstance(msg, LCHuman):
                    messages.append(SessionMessage(role="user", content=content, created_at=""))
                elif isinstance(msg, LCAi):
                    messages.append(SessionMessage(role="assistant", content=content, created_at=""))
            total_turns = sum(1 for m in messages if m.role == "user")
    except Exception as e:
        logger.warning("get_history.checkpoint_error", error=str(e))

    return HistoryResponse(
        session_id=session_id,
        messages=messages,
        summary=summary,
        total_turns=total_turns,
    )

