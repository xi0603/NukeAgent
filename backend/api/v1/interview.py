# backend/api/v1/interview.py

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import text

from backend.agents.interview.graph import build_interview_graph
from backend.agents.interview.state import InterviewStage
from backend.core.logger import get_logger
from backend.core.memory import build_thread_id, build_config
from backend.dependencies import AsyncSessionLocal, get_current_user

router = APIRouter()
logger = get_logger(__name__)
_graph = None  # 懒加载：等 lifespan 初始化完 checkpointer 后再编译（首次请求时）

def _get_graph():
    global _graph
    if _graph is None:
        _graph = build_interview_graph()
    return _graph


class StartSessionRequest(BaseModel):
    exam_scope:  str = Field(..., min_length=1, max_length=64)   # 目标岗位（必填）
    opreport_review_id: str | None = Field(None, max_length=64)  # 运行报告审查记录 ID（可选，做项目联动）


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)      # 运行人员这一轮发的消息

@router.post("/sessions", status_code=201)
async def start_session(
    req: StartSessionRequest,                            # 请求体：岗位 + 可选运行报告 ID
    current_user: dict = Depends(get_current_user),      # 依赖注入：当前登录用户
):
    """
    创建新答辩会话，触发首轮开场白（同步等待 LLM 返回）。

    请求：{exam_scope, opreport_review_id?}
    响应：201 + {session_id, exam_scope, status, message(开场白)}
    """
    operator_id = current_user["user_id"]                 # 运行人员 ID
    tenant_id  = current_user["tenant_id"]               # 租户 ID
    # 用户级令牌桶限流
    from backend.core.distributed import check_rate_limit
    _allowed, _retry = await check_rate_limit(f"chat:{operator_id}")
    if not _allowed:
        raise HTTPException(status_code=429, detail=f"请求过于频繁，请 {max(1, int(_retry))} 秒后再试")
    from backend.core.guardrails import guard_input
    _scope_guard = guard_input(req.exam_scope)
    if not _scope_guard.allowed:
        raise HTTPException(status_code=400, detail=_scope_guard.safe_reply)
    session_id = str(uuid.uuid4())                       # 生成会话 ID
    thread_id  = build_thread_id(operator_id, session_id) # 拼 MemorySaver 的 key

    # 1. 写入初始会话记录（status=in_progress）
    async with AsyncSessionLocal() as session:
        await session.execute(
            text("""
                INSERT INTO interview_sessions
                    (id, tenant_id, operator_id, session_id, thread_id,
                     exam_scope, opreport_review_id, status)
                VALUES
                    (:id, :tenant_id, :operator_id, :session_id, :thread_id,
                     :exam_scope, :opreport_review_id, 'in_progress')
            """),
            {
                "id":               str(uuid.uuid4()),
                "tenant_id":        tenant_id,
                "operator_id":       operator_id,
                "session_id":       session_id,
                "thread_id":        thread_id,
                "exam_scope":  req.exam_scope,
                "opreport_review_id": req.opreport_review_id,
            },
        )
        await session.commit()

    # 2. 构造完整 context（首轮检查点不存在，必须传全量 22 字段）
    #    统一经 Orchestrator.handle() 执行（预算闸门 / 并发闸门 / trace / 指标 / 重试降级）
    from backend.core.orchestrator import AgentRequest, AgentType, get_orchestrator
    agent_request = AgentRequest(
        operator_id=operator_id,
        tenant_id=tenant_id,
        session_id=session_id,
        agent_type=AgentType.INTERVIEW,
        user_message="[开始答辩]",                       # 触发图执行的特殊消息
        context={
            "exam_scope":              req.exam_scope,
            "opreport_review_id":      req.opreport_review_id,
            "opreport_events":         [],
            "opreport_authorizations": [],
            "current_stage":           InterviewStage.SELF_INTRO.value,  # 从自我介绍开始
            "stage_turn_count":        0,
            "total_turn_count":        0,                # 0 → load_context 走首轮初始化
            "max_turns":               40,
            "question_bank":           [],
            "current_question":        None,
            "events_asked":            [],
            "last_answer_quality":     "adequate",
            "followup_count":          0,
            "existing_summary":        None,
            "should_summarize":        False,
            "report":                  None,
            "report_saved":            False,
            "fallback_used":           False,
            "structured_output":       None,
        },
    )
    resp = await get_orchestrator().handle(agent_request)
    if not resp.success:
        err = (resp.error_msg or "").lower()
        code = 503 if ("budget" in err or "concurrency" in err) else 500
        raise HTTPException(status_code=code, detail=resp.content or resp.error_msg or "答辩启动失败")

    # 3. 读检查点拿到本轮后的完整 State（开场白）
    config = build_config(operator_id, session_id)        # 带 thread_id 的运行配置
    _snap = await _get_graph().aget_state(config)
    result = dict(_snap.values or {}) if _snap else {}
    messages = result.get("messages", [])                 # 取结果消息
    opening_msg = resp.content if resp.fallback_used else _get_last_ai_message(messages)  # 考官开场白

    logger.info("interview.session_started", session_id=session_id,
                exam_scope=req.exam_scope)

    return {                                              # 返回会话信息 + 开场白
        "session_id":      session_id,
        "exam_scope": req.exam_scope,
        "status":          "in_progress",
        "message":         opening_msg,
    }

@router.post("/sessions/{session_id}/chat")
async def chat(
    session_id: str,
    req: ChatRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    运行人员发送消息，考官生成回应。
    MemorySaver 通过 thread_id 自动恢复历史 State，只需传入新消息。

    请求：{message}
    响应：{session_id, reply, current_stage, total_turns, is_finished, report_summary?}
    """
    operator_id = current_user["user_id"]                 # 运行人员 ID
    tenant_id  = current_user["tenant_id"]               # 租户 ID
    # 用户级令牌桶限流
    from backend.core.distributed import check_rate_limit
    _allowed, _retry = await check_rate_limit(f"chat:{operator_id}")
    if not _allowed:
        raise HTTPException(status_code=429, detail=f"请求过于频繁，请 {max(1, int(_retry))} 秒后再试")

    # 验证 session 归属（防止越权访问别人的会话）
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT status FROM interview_sessions
                WHERE session_id = :session_id
                  AND tenant_id  = :tenant_id
                  AND operator_id = :operator_id
            """),
            {"session_id": session_id, "tenant_id": tenant_id, "operator_id": operator_id},
        )
        _row = result.fetchone()
        if not _row:                                    # 查不到 → 不属于该用户
            raise HTTPException(status_code=404, detail="答辩会话不存在")
        if _row[0] == "finished":                        # 已结束的答辩不可继续发消息（防重复生成报告）
            raise HTTPException(status_code=409, detail="本次答辩已结束，请新建答辩会话")

    config = build_config(operator_id, session_id)        # 带 thread_id 的运行配置

    # Prompt 注入护栏：拦截越狱/套提示词，不进入图，也不计入轮次
    from backend.core.guardrails import guard_input
    _guard = guard_input(req.message)
    if not _guard.allowed:
        logger.warning("guardrail.blocked", category=_guard.category, endpoint="interview.chat")
        _snap = await _get_graph().aget_state(config)
        _vals = (_snap.values if _snap and _snap.values else {}) or {}
        return {
            "session_id":    session_id,
            "reply":         _guard.safe_reply,
            "current_stage": _vals.get("current_stage", InterviewStage.SELF_INTRO.value),
            "total_turns":   _vals.get("total_turn_count", 0),
            "is_finished":   False,
        }

    # 统一经 Orchestrator.handle() 执行（预算闸门 / 并发闸门 / trace / 指标 / 重试降级）
    from backend.core.orchestrator import AgentRequest, AgentType, get_orchestrator
    agent_request = AgentRequest(
        operator_id=operator_id,
        tenant_id=tenant_id,
        session_id=session_id,
        agent_type=AgentType.INTERVIEW,
        user_message=req.message,
        context={},
    )
    resp = await get_orchestrator().handle(agent_request)
    if not resp.success:
        err = (resp.error_msg or "").lower()
        code = 503 if ("budget" in err or "concurrency" in err) else 500
        raise HTTPException(status_code=code, detail=resp.content or resp.error_msg or "答辩服务异常")

    # 从检查点读取本轮后的完整 State（阶段 / 轮数 / 报告）
    _snap = await _get_graph().aget_state(config)
    result = dict(_snap.values or {}) if _snap else {}

    current_stage = result.get("current_stage", InterviewStage.SELF_INTRO.value)  # 当前阶段
    total_turns   = result.get("total_turn_count", 0)    # 总轮数
    is_finished   = current_stage == InterviewStage.FINISHED.value  # 是否已结束
    reply         = resp.content if resp.fallback_used else _get_last_ai_message(result.get("messages", []))

    response = {
        "session_id":    session_id,
        "reply":         reply,
        "current_stage": current_stage,
        "total_turns":   total_turns,
        "is_finished":   is_finished,
    }

    # 答辩结束时附带报告摘要（前端可直接展示）
    if is_finished:
        report = result.get("report") or {}
        response["report_summary"] = {
            "overall_score": report.get("overall_score", 0),
            "strengths":     report.get("strengths", []),
            "improvements":  report.get("improvements", []),
        }

    return response


@router.get("/sessions/{session_id}/report")
async def get_report(
    session_id: str,
    current_user: dict = Depends(get_current_user),
):
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT session_id, exam_scope, status,
                       overall_score, report, finished_at
                FROM interview_sessions
                WHERE session_id = :session_id
                  AND operator_id = :operator_id
                  AND tenant_id = :tenant_id
            """),
            {"session_id": session_id, "operator_id": current_user["user_id"],
             "tenant_id": current_user["tenant_id"]},
        )
        row = result.mappings().fetchone()           # 取会话行

    if not row:                                       # 不存在或不属于该运行人员
        raise HTTPException(status_code=404, detail="答辩记录不存在")

    if row["status"] != "finished":                   # 还没结束 → 报告未生成
        raise HTTPException(status_code=400, detail="答辩尚未结束，报告生成中")

    # report 存在 JSONB 列：ORM 可能返回 dict（已解析）或字符串（需 json.loads），两种都兼容
    report = (
        row["report"]
        if isinstance(row["report"], dict)
        else (json.loads(row["report"]) if row["report"] else {})
    )

    return {                                           # 摊平成给前端的完整报告
        "session_id":         session_id,
        "exam_scope":    row["exam_scope"],
        "overall_score":      row["overall_score"],
        "dimensions":         report.get("dimensions", []),
        "strengths":          report.get("strengths", []),
        "improvements":       report.get("improvements", []),
        "overall_comment":    report.get("overall_comment", ""),
        "recommended_topics": report.get("recommended_topics", []),
        "next_step_advice":   report.get("next_step_advice", ""),
    }

@router.get("/sessions")
async def list_sessions(current_user: dict = Depends(get_current_user)):
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("""
                SELECT session_id, exam_scope, overall_score,
                       status, finished_at, created_at
                FROM interview_sessions
                WHERE operator_id = :operator_id AND tenant_id = :tenant_id
                ORDER BY created_at DESC
                LIMIT 50
            """),
            {"operator_id": current_user["user_id"], "tenant_id": current_user["tenant_id"]},
        )
        rows = result.mappings().all()

    items = [
        {
            "session_id":      row["session_id"],
            "exam_scope": row["exam_scope"],
            "overall_score":   row["overall_score"],
            "status":          row["status"],
            "finished_at":     row["finished_at"].isoformat() if row["finished_at"] else None,
            "created_at":      row["created_at"].isoformat() if row["created_at"] else None,
        }
        for row in rows
    ]

    return {"items": items, "total": len(items)}


@router.post("/sessions/{session_id}/chat/stream")
async def chat_stream(
    session_id: str,
    req: ChatRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    SSE 流式接口，适配语音交互模式（边生成边推 token）。

    请求：{message}
    响应：text/event-stream，逐条 data: 事件——
          type=token（考官回复的每个片段）/ type=done（结束+最终状态）/ type=error
    """
    operator_id = current_user["user_id"]                 # 运行人员 ID
    tenant_id  = current_user["tenant_id"]               # 租户 ID
    # 用户级令牌桶限流
    from backend.core.distributed import check_rate_limit
    _allowed, _retry = await check_rate_limit(f"chat:{operator_id}")
    if not _allowed:
        raise HTTPException(status_code=429, detail=f"请求过于频繁，请 {max(1, int(_retry))} 秒后再试")

    async with AsyncSessionLocal() as db:                # 验证会话归属（租户 + operator 本人）
        result = await db.execute(
            text("SELECT status FROM interview_sessions "
                 "WHERE session_id = :sid AND tenant_id = :tid AND operator_id = :oid"),
            {"sid": session_id, "tid": tenant_id, "oid": operator_id},
        )
        _row = result.fetchone()
        if not _row:
            raise HTTPException(status_code=404, detail="答辩会话不存在")
        if _row[0] == "finished":
            raise HTTPException(status_code=409, detail="本次答辩已结束，请新建答辩会话")

    config = build_config(operator_id, session_id)        # 带 thread_id 的运行配置

    # 统一经 Orchestrator.stream_events() 执行（与 handle() 共用预算/并发/trace/指标治理）
    from backend.core.orchestrator import AgentRequest, AgentType, get_orchestrator
    agent_request = AgentRequest(
        operator_id=operator_id,
        tenant_id=tenant_id,
        session_id=session_id,
        agent_type=AgentType.INTERVIEW,
        user_message=req.message,
        context={},
    )
    orchestrator = get_orchestrator()

    async def event_generator():                         # 异步生成器：逐个 yield SSE 事件
        # Prompt 注入护栏：命中则直接返回安全拒答，不进入图
        from backend.core.guardrails import guard_input
        _guard = guard_input(req.message)
        if not _guard.allowed:
            logger.warning("guardrail.blocked", category=_guard.category, endpoint="interview.stream")
            yield {"data": json.dumps({"type": "token", "content": _guard.safe_reply},
                                      ensure_ascii=False)}
            yield {"data": json.dumps({"type": "done"})}
            return
        try:
            # stream_events 流式跑图（治理已由 Orchestrator 统一包裹），逐个事件回调
            async for item in orchestrator.stream_events(agent_request):
                if item.get("type") == "governance_error":
                    yield {"data": json.dumps(
                        {"type": "error", "message": item.get("content", "服务繁忙，请稍后重试")},
                        ensure_ascii=False)}
                    return
                if item.get("type") == "fallback":
                    yield {"data": json.dumps(
                        {"type": "token", "content": item.get("content", "服务暂时不可用，请稍后再试。")},
                        ensure_ascii=False)}
                    yield {"data": json.dumps({"type": "done"})}
                    return

                event = item["event"]
                evt  = event["event"]                    # 事件类型
                node = event.get("metadata", {}).get("langgraph_node", "")  # 事件来自哪个节点

                # 只对 generate_response 节点的 token 流做转发（考官回复）
                # 其他节点（check_stage/evaluate_answer 等）的 LLM 输出不暴露给前端
                if evt == "on_chat_model_stream" and node == "generate_response":
                    chunk = event["data"].get("chunk")   # 取本次 token 片段
                    if chunk and chunk.content:
                        yield {                          # 推一个 token 事件
                            "data": json.dumps(
                                {"type": "token", "content": chunk.content},
                                ensure_ascii=False,      # 中文不转义
                            )
                        }

            # 流结束后用 aget_state 读最终 State，组装 done 事件
            final         = await _get_graph().aget_state(config)  # 读检查点最新状态
            state         = final.values if final else {}
            current_stage = state.get("current_stage", InterviewStage.SELF_INTRO.value)
            total_turns   = state.get("total_turn_count", 0)
            is_finished   = current_stage == InterviewStage.FINISHED.value
            reply         = _get_last_ai_message(state.get("messages", []))  # 完整回复（给前端兜底）

            done_payload: dict = {                       # done 事件：带最终状态
                "type":          "done",
                "reply":         reply,
                "current_stage": current_stage,
                "total_turns":   total_turns,
                "is_finished":   is_finished,
            }
            if is_finished:                              # 结束则附报告摘要
                report = state.get("report") or {}
                done_payload["report_summary"] = {
                    "overall_score": report.get("overall_score", 0),
                    "strengths":     report.get("strengths", []),
                    "improvements":  report.get("improvements", []),
                }

            yield {"data": json.dumps(done_payload, ensure_ascii=False)}  # 推 done 事件

        except Exception as e:                           # 出错推一个 error 事件
            logger.error("interview.chat_stream_error", error=str(e), exc_info=True)
            yield {
                "data": json.dumps(
                    {"type": "error", "message": "流式输出异常，请重试"},
                    ensure_ascii=False,
                )
            }

    return EventSourceResponse(event_generator())        # 用 SSE 响应包装生成器

def _get_last_ai_message(messages: list) -> str:
    """提取消息列表中最后一条考官（AI）消息的文本。"""
    for msg in reversed(messages):                    # 从后往前找
        if isinstance(msg, AIMessage):                # 找到最后一条 AI 消息
            content = msg.content
            if isinstance(content, list):             # 多模态：拼接各片段文本
                return "".join(
                    p.get("text", "") if isinstance(p, dict) else str(p)
                    for p in content
                )
            return str(content)                       # 普通字符串直接返回
    return "答辩已开始，请等待考官回应..."           # 没有 AI 消息时的兜底文案