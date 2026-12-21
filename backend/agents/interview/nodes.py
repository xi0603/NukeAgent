# backend/agents/interview/nodes.py

import asyncio
import json
import uuid

from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from sqlalchemy import text

from backend.agents.interview.state import (
    InterviewState, InterviewStage, AnswerQuality, InterviewReport,
)
from backend.agents.interview.prompts import (
    SYSTEM_PROMPT, SELF_INTRO_PROMPT, INTRO_EVAL_THEORY_FIRST_PROMPT,
    THEORY_ORAL_PROMPT, SYSTEM_PROCEDURE_PROMPT, ABNORMAL_HANDLING_PROMPT,
    STAGE_TRANSITION_PROMPTS, EVALUATE_ANSWER_PROMPT,
    EVALUATE_THINK_PROMPT, GENERATE_REPORT_PROMPT,
    THEORY_ORAL_GENERATE_PROMPT,
)
from langchain_core.messages import BaseMessage

from backend.core.llm_factory import get_llm, get_structured_llm
from backend.core.memory import (
    build_thread_id, should_trigger_summary,
    compress_to_summary, trim_messages_to_window,
)
from backend.core.logger import get_logger
from backend.core.guardrails import UNTRUSTED_NOTICE, wrap_untrusted
from backend.dependencies import AsyncSessionLocal

logger = get_logger(__name__)            # 本模块日志器

DEFAULT_MAX_TURNS = 40                    # 一场答辩的总轮数上限（兜底防止无限进行）
MAX_FOLLOWUP_PER_QUESTION = 2            # 同一道题最多追问几次

# 各阶段「最少 / 最多」轮数（check_stage 用，详见 7.5）
STAGE_MIN_TURNS = {
    InterviewStage.SELF_INTRO.value:    1,   # 自我介绍至少 1 轮（自我介绍完即可推进）
    InterviewStage.THEORY_ORAL.value: 6,   # 基础理论环节至少 6 轮
    InterviewStage.SYSTEM_PROCEDURE.value:   2,   # 事件环节至少 2 轮
    InterviewStage.ABNORMAL_HANDLING.value:   2,   # 异常处置环节至少 2 轮
}
STAGE_MAX_TURNS = {
    InterviewStage.SELF_INTRO.value:    4,   # 自我介绍最多 4 轮（避免卡住）
    InterviewStage.THEORY_ORAL.value: 12,  # 基础理论环节最多 12 轮
    InterviewStage.SYSTEM_PROCEDURE.value:   14,  # 事件环节最多 14 轮
    InterviewStage.ABNORMAL_HANDLING.value:   4,   # 异常处置环节最多 4 轮
}


def _msg_text(msg: BaseMessage) -> str:
    """安全提取消息文本，兼容 str 和 list（多模态）content。"""
    content = msg.content                 # 取出消息内容（可能是 str 或 list）
    if isinstance(content, list):         # 多模态消息：content 是片段列表
        return "".join(                   # 把各片段的文本拼起来
            p.get("text", "") if isinstance(p, dict) else str(p)  # dict 取 text 字段，否则 str()
            for p in content
        )
    return str(content)                   # 普通字符串直接返回


async def _generate_questions_by_llm(exam_scope: str, count: int = 8) -> list:
    """
    根据目标考核范围用 LLM 动态生成理论答辩题，作为 DB 题库的替代/补充。

    参数：exam_scope（考核范围，决定出题方向）、count（题数，默认 8）
    返回：题目字典列表，每项 = {id, content, difficulty, tags, asked}；失败返回 []。
    """
    try:                                            # 出题失败不应让整个加载崩，包 try
        llm = get_llm("interview", temperature=0.3) # 取模型（温度 0.3，出题略有多样性）
        prompt = THEORY_ORAL_GENERATE_PROMPT.format(  # 拼出题 Prompt
            position=exam_scope,               # 填考核范围
            count=count,                            # 填题数
        )
        response = await llm.ainvoke([HumanMessage(content=prompt)])  # 调大模型
        text = _msg_text(response).strip()          # 安全取出回复文本

        # 兼容 LLM 有时用 ```json ... ``` 包裹输出：把里面以 [ 开头的那段抠出来
        if "```" in text:
            parts = text.split("```")               # 按围栏切开
            for part in parts:
                stripped = part.strip()
                if stripped.startswith("json"):     # 去掉可能的 "json" 语言标记
                    stripped = stripped[4:].strip()
                if stripped.startswith("["):        # 找到以 [ 开头的题目数组
                    text = stripped
                    break

        questions_raw = json.loads(text)            # 解析成 Python 列表
        result = []                                 # 收集规整后的题目
        for i, q in enumerate(questions_raw):       # 逐题处理
            if not isinstance(q, dict) or not q.get("content"):  # 跳过格式不对/无题干的
                continue
            result.append({                         # 规整成统一结构
                "id":         f"llm_{i}",           # LLM 题用 llm_0/llm_1... 当 id
                "content":    q["content"],         # 题干
                "difficulty": q.get("difficulty", "medium"),     # 难度（缺省 medium）
                "tags":       q.get("tags", [exam_scope]),  # 标签（缺省用考核范围名）
                "asked":      False,                # 初始都没问过
            })
        logger.info("generate_questions_llm.done", count=len(result), position=exam_scope)
        return result                               # 返回题库
    except Exception as e:                          # 出题失败（LLM 报错/JSON 解析失败等）
        logger.warning("generate_questions_llm.failed", error=str(e))
        return []                                   # 返回空，让 load_context 降级到纯 DB 题库


async def load_context_node(state: InterviewState) -> dict:
    """
    上下文加载节点（每轮第一个执行）。

    读取 state：
        operator_id / session_id        定位会话（拼 thread_id）
        total_turn_count               判断是否首轮（==0 即首轮）
        opreport_review_id               首轮用它读运行报告联动数据（可为空）
        exam_scope                首轮用它生成/查询题库
        opreport_events / opreport_authorizations 首轮的兜底初始值
    返回（合并进 state）：
        首轮：current_stage / 各计数 / question_bank / opreport_events / opreport_authorizations
              / existing_summary 等一整套初始化
        非首轮：只刷新 existing_summary

    每轮都执行：加载历史摘要（from DB）。
    首轮额外执行：初始化 State、加载运行报告联动数据、从题库拉题。
    """
    operator_id = state.get("operator_id") or ""       # 取运行人员 ID
    session_id = state.get("session_id") or ""       # 取会话 ID
    tenant_id = state.get("tenant_id") or ""         # 取租户 ID（多租户隔离）
    if not operator_id or not session_id:             # 缺 ID 无法定位会话 → 返回空
        logger.error("load_context.missing_ids", state_keys=list(state.keys()))
        return {}
    thread_id = build_thread_id(operator_id, session_id)  # 拼 thread_id（摘要表/检查点的 key）

    is_first_turn = state.get("total_turn_count", 0) == 0  # 总轮数为 0 = 首轮
    updates: dict = {}                               # 收集要写回 state 的更新

    # ── 内部查询函数（各自独立 session，可并行执行）──────────

    async def _fetch_opreport(opreport_review_id: str) -> dict:
        # 按 opreport_review_id 去 opreport_reviews 表读运行报告结构化数据（第4章运行报告Agent写的）
        try:
            async with AsyncSessionLocal() as s:     # 独立 DB 会话
                result = await s.execute(
                    text("SELECT structured_data FROM opreport_reviews "
                         "WHERE id = :id AND tenant_id = :tid AND operator_id = :oid"),
                    {"id": opreport_review_id, "tid": tenant_id, "oid": operator_id},
                )
                row = result.mappings().fetchone()
            if row and row["structured_data"]:       # 读到数据
                structured = (                       # structured_data 可能已是 dict 或 JSON 字符串
                    row["structured_data"]
                    if isinstance(row["structured_data"], dict)
                    else json.loads(row["structured_data"])
                )
                return {                             # 只取事件和技能两项
                    "opreport_events": structured.get("events", []),
                    "opreport_authorizations":   structured.get("authorizations", []),
                }
        except Exception as e:                       # 读失败不影响答辩，记日志返回空
            logger.warning("load_context.opreport_load_failed", error=str(e))
        return {}

    async def _fetch_questions(target: str) -> list:
        # 从 interview_questions 表查考核范围题库（匹配该考核范围或 general 通用题）
        try:
            async with AsyncSessionLocal() as s:
                result = await s.execute(
                    text("""
                        SELECT id, content, difficulty, tags
                        FROM interview_questions
                        WHERE tenant_id = :tid
                          AND (exam_scope = :target OR exam_scope = 'general')
                          AND is_active = TRUE
                        ORDER BY
                            CASE difficulty
                                WHEN 'medium' THEN 1
                                WHEN 'easy'   THEN 2
                                ELSE 3
                            END,
                            RANDOM()
                        LIMIT 20
                    """),
                    {"target": target, "tid": tenant_id},
                )
                rows = result.mappings().all()
            return [                                 # 规整成统一题目结构
                {
                    "id":         str(r["id"]),
                    "content":    r["content"],
                    "difficulty": r["difficulty"],
                    "tags":       r["tags"] if isinstance(r["tags"], list) else (r["tags"] or []),
                    "asked":      False,             # 初始都没问过
                }
                for r in rows
            ]
        except Exception as e:
            logger.warning("load_context.question_bank_failed", error=str(e))
            return []

    async def _fetch_summary() -> str | None:
        # 读历史对话摘要（长对话压缩后存在 interview_sessions.summary）
        try:
            async with AsyncSessionLocal() as s:
                result = await s.execute(
                    text("SELECT summary FROM interview_sessions WHERE thread_id = :tid"),
                    {"tid": thread_id},
                )
                row = result.mappings().fetchone()
            return row["summary"] if row else None
        except Exception as e:
            logger.warning("load_context.summary_load_failed", error=str(e))
            return None

    # ── 并行执行所有查询 ─────────────────────────────────────
    if is_first_turn:                                # 首轮：完整初始化
        updates.update({                             # 一次性写入所有起始字段
            "current_stage":       InterviewStage.SELF_INTRO.value,   # 起始阶段 = 自我介绍
            "stage_turn_count":    0,                # 当前阶段轮数清零
            "total_turn_count":    0,                # 总轮数清零
            "followup_count":      0,                # 追问次数清零
            "events_asked":      [],               # 已深挖事件清空
            "last_answer_quality": AnswerQuality.ADEQUATE.value,  # 上轮质量给中性初值
            "max_turns":           DEFAULT_MAX_TURNS,# 轮数上限 40
            "report":              None,             # 报告未生成
            "should_summarize":    False,            # 暂不压缩
            "opreport_events":     state.get("opreport_events") or [],  # 运行报告事件兜底空
            "opreport_authorizations":       state.get("opreport_authorizations") or [],    # 运行报告授权兜底空
        })

        opreport_review_id = state.get("opreport_review_id")  # 运行报告联动 ID（可能为空）
        target = state.get("exam_scope", "")         # 目标考核范围

        async def _noop_opreport():                    # 没有运行报告 ID 时的占位协程（返回空）
            return {}

        # 四路 I/O 各起一个协程：运行报告 / DB题库 / LLM出题 / 历史摘要
        opreport_coro    = _fetch_opreport(opreport_review_id) if opreport_review_id else _noop_opreport()
        questions_coro = _fetch_questions(target)
        llm_q_coro     = _generate_questions_by_llm(target)
        summary_coro   = _fetch_summary()

        import asyncio
        # gather 同时发起四路、等全部完成（总耗时≈最慢的 LLM 出题，详见 7.4.4）
        opreport_data, db_questions, llm_questions, existing_summary = await asyncio.gather(
            opreport_coro, questions_coro, llm_q_coro, summary_coro
        )

        # LLM 生成题优先（考核范围精准），DB 题兜底/补充
        if llm_questions:
            question_bank = llm_questions + (db_questions if db_questions else [])  # LLM 题在前，DB 题补后
        else:
            question_bank = db_questions             # LLM 出题失败 → 纯用 DB 题

        if opreport_data:                              # 读到了运行报告联动数据
            updates["opreport_events"] = opreport_data.get("opreport_events", [])
            updates["opreport_authorizations"]   = opreport_data.get("opreport_authorizations", [])
            logger.info("load_context.opreport_loaded", events=len(updates["opreport_events"]))

        updates["question_bank"]    = question_bank  # 写入题库
        updates["existing_summary"] = existing_summary  # 写入历史摘要
        logger.info("load_context.question_bank_loaded", count=len(question_bank))
    else:                                            # 非首轮：只刷新摘要
        updates["existing_summary"] = await _fetch_summary()

    return updates                                   # 返回更新，写回 state


async def check_stage_node(state: InterviewState) -> dict:
    """
    阶段推进节点（纯逻辑，不调 LLM）：判断当前阶段是否要推进 / 强制结束。

    读取 state：
        current_stage / stage_turn_count / total_turn_count / max_turns / messages
        （THEORY_ORAL 还看 question_bank，SYSTEM_PROCEDURE 还看 opreport_events/events_asked）
    返回（写回 state）：
        推进时：{current_stage: 新阶段, stage_turn_count:0, followup_count:0, current_question:None}
        不推进：{}（空 dict，什么都不改）

    阶段推进条件：
        SELF_INTRO → THEORY_ORAL: turns >= 1（运行人员完成自我介绍）
        THEORY_ORAL → SYSTEM_PROCEDURE: stage_turns >= 6 或题库问完
        SYSTEM_PROCEDURE → ABNORMAL_HANDLING:   stage_turns >= 2 或事件全覆盖
        任意 → FINISHED(强制): total_turns >= max-2 或发送结束关键词
        ABNORMAL_HANDLING → FINISHED:  stage_turns >= 2
    """
    current_stage = state.get("current_stage", InterviewStage.SELF_INTRO.value)  # 当前阶段
    stage_turns   = state.get("stage_turn_count", 0)    # 当前阶段已进行轮数
    total_turns   = state.get("total_turn_count", 0)    # 总轮数
    max_turns     = state.get("max_turns", DEFAULT_MAX_TURNS)  # 轮数上限
    messages      = state.get("messages", [])           # 对话消息列表

    # 已结束则不再处理（直接交给后面的条件路由去生成报告）
    if current_stage == InterviewStage.FINISHED.value:
        return {}

    # 从后往前找运行人员最后一条消息（用于检测"结束答辩"关键词）
    latest_operator_msg = ""
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):               # 找到第一条 Human 消息
            latest_operator_msg = _msg_text(msg)
            break

    # 强制结束判断：总轮数快到上限，或运行人员主动说要结束 → 直接跳 FINISHED（跳过 ABNORMAL_HANDLING）
    force_end_keywords = ["结束答辩", "不想继续", "答辩结束", "结束吧", "到此为止"]
    is_forced_end = (
        total_turns >= max_turns - 2                    # 轮数 ≥ 上限-2
        or any(kw in latest_operator_msg for kw in force_end_keywords)  # 或命中关键词
    )

    if is_forced_end:                                   # 触发强制结束
        logger.info("check_stage.forced_to_finished", reason="keyword_or_max_turns")
        return {"current_stage": InterviewStage.FINISHED.value}

    # ABNORMAL_HANDLING → FINISHED（异常处置环节满 2 轮就结束）
    if current_stage == InterviewStage.ABNORMAL_HANDLING.value:
        if stage_turns >= STAGE_MIN_TURNS[InterviewStage.ABNORMAL_HANDLING.value]:
            logger.info("check_stage.advance", from_stage="abnormal_handling", to_stage="finished")
            return {"current_stage": InterviewStage.FINISHED.value}
        return {}                                       # 还没满 2 轮，继续 abnormal_handling

    # 常规阶段推进：取当前阶段的最小/最大轮数
    stage_min = STAGE_MIN_TURNS.get(current_stage, 2)   # 至少问几轮才允许推进
    stage_max = STAGE_MAX_TURNS.get(current_stage, 10)  # 问满几轮就强制推进

    should_advance = False
    if stage_turns >= stage_max:                        # 到上限 → 强制推进
        should_advance = True
    elif stage_turns >= stage_min:                      # 到下限 → 看是否满足内容条件
        should_advance = _check_advance_condition(current_stage, state, latest_operator_msg)

    if should_advance:                                  # 决定推进
        next_stage = _next_stage(current_stage)         # 算出下一阶段
        logger.info("check_stage.advance", from_stage=current_stage, to_stage=next_stage)
        return {
            "current_stage":    next_stage,             # 切到新阶段
            "stage_turn_count": 0,                      # 新阶段轮数从 0 开始
            "followup_count":   0,                      # 追问计数清零
            "current_question": None,                   # 清掉当前题，让新阶段重新选题
        }

    return {}                                           # 不推进，保持当前阶段

def _check_advance_condition(stage: str, state: InterviewState, latest_msg: str) -> bool:
    """判断当前阶段「内容上」是否满足推进条件（轮数已达下限后才调用）。"""
    if stage == InterviewStage.SELF_INTRO.value:
        # SELF_INTRO min=1，运行人员发任意消息即视为完成自我介绍，立即推进
        return True

    if stage == InterviewStage.THEORY_ORAL.value:
        bank = state.get("question_bank", [])                       # 取题库
        asked_count = sum(1 for q in bank if q.get("asked", False)) # 数已问过的题
        return asked_count >= min(8, len(bank))   # 至少问过 8 道题（或题库全问完）

    if stage == InterviewStage.SYSTEM_PROCEDURE.value:
        events       = state.get("opreport_events", [])           # 运行报告事件
        events_asked = state.get("events_asked", [])            # 已深挖的事件名
        if not events:
            return True   # 无运行报告事件，直接推进
        return len(events_asked) >= len(events)  # 所有事件都深挖过

    return False                                                    # 其它阶段不在这里判断


def _next_stage(current: str) -> str:
    """返回下一个阶段的枚举值字符串（按固定顺序往后走一格）。"""
    order = [                                                       # 阶段固定顺序
        InterviewStage.SELF_INTRO.value,
        InterviewStage.THEORY_ORAL.value,
        InterviewStage.SYSTEM_PROCEDURE.value,
        InterviewStage.ABNORMAL_HANDLING.value,
        InterviewStage.FINISHED.value,
    ]
    try:
        idx = order.index(current)                                 # 找当前阶段位置
        return order[idx + 1] if idx + 1 < len(order) else InterviewStage.FINISHED.value  # 下一个；到尾就 FINISHED
    except ValueError:                                             # current 不在表里（异常）
        return InterviewStage.ABNORMAL_HANDLING.value                        # 兜底切到 abnormal_handling


def _get_last_operator_answer(messages: list) -> str:
    """提取消息列表中最后一条运行人员（Human）消息的文本。"""
    for msg in reversed(messages):                                 # 从后往前找
        if isinstance(msg, HumanMessage):
            return _msg_text(msg)
    return ""                                                      # 没有运行人员消息就返回空串

async def evaluate_answer_node(state: InterviewState) -> dict:
    """
    评估运行人员上一轮回答质量（EXCELLENT / ADEQUATE / WEAK / NO_ANSWER）。

    读取 state：
        total_turn_count / current_stage  判断是否跳过评估
        messages                          取运行人员最后一条回答
        current_question                  取当前题干（评估时作上下文）
        stage_turn_count                  用于 +1
    返回（写回 state）：
        last_answer_quality  本轮质量标签（给 generate_response 决定追问/换题）
        total_turn_count / stage_turn_count  各 +1（轮次真实发生）

    首轮和自我介绍阶段不评估，直接返回 ADEQUATE。
    """
    total_turns   = state.get("total_turn_count", 0)    # 当前总轮数
    current_stage = state.get("current_stage", InterviewStage.SELF_INTRO.value)  # 当前阶段
    messages      = state.get("messages", [])           # 对话消息

    # 首轮或自我介绍阶段跳过评估：直接给中性标签 ADEQUATE，但计数照常 +1
    if total_turns == 0 or current_stage == InterviewStage.SELF_INTRO.value:
        return {
            "last_answer_quality": AnswerQuality.ADEQUATE.value,    # 默认质量
            "total_turn_count":    total_turns + 1,                # 总轮数 +1
            "stage_turn_count":    state.get("stage_turn_count", 0) + 1,  # 阶段轮数 +1
        }
    operator_answer = _get_last_operator_answer(messages)   # 取运行人员最后一条回答文本

    # 明确未作答：空回答，或直说"不知道/不清楚/没学过" → 直接 NO_ANSWER，省一次 LLM
    if not operator_answer.strip() or operator_answer.strip() in ["不知道", "不清楚", "没学过"]:
        return {
            "last_answer_quality": AnswerQuality.NO_ANSWER.value,  # 标记未作答
            "total_turn_count":    total_turns + 1,               # 计数照常 +1
            "stage_turn_count":    state.get("stage_turn_count", 0) + 1,
        }

    current_q     = state.get("current_question") or {}   # 当前题（可能为空 dict）
    question_text = current_q.get("content", "上一个问题") # 题干（缺省占位）
    answer_text   = operator_answer[:800]                  # 回答截断到 800 字，控制 token
    # 运行人员回答是不可信输入：包裹数据边界，防止回答里夹带「给优秀」类评分指令
    untrusted_answer = wrap_untrusted(answer_text, source="operator_answer", max_chars=800)

    # ── 第一步：Think Tool 推理分析（不约束格式，让 LLM 写判断依据）──
    reasoning_trace = ""
    try:
        think_prompt = UNTRUSTED_NOTICE + "\n\n" + EVALUATE_THINK_PROMPT.format(      # 拼推理 Prompt
            question=question_text,
            answer=untrusted_answer,
        )
        think_llm  = get_llm("qa", temperature=0)         # 取模型（温度0，评估要稳定）
        think_resp = await think_llm.ainvoke([HumanMessage(content=think_prompt)])  # 调 LLM 推理
        reasoning_trace = _msg_text(think_resp).strip()   # 取出推理文本（"内心独白"）
        logger.debug("evaluate_think.done", stage=current_stage)
    except Exception as e:                                # 推理失败不致命，继续走主评估
        logger.warning("evaluate_think.failed", error=str(e))

    # ── 第二步：主评估，把第一步的推理结论注入 prompt 末尾 ───────
    think_context = (
        f"\n\n【评估前分析】\n{reasoning_trace}" if reasoning_trace else ""  # 有推理才追加
    )
    prompt = UNTRUSTED_NOTICE + "\n\n" + EVALUATE_ANSWER_PROMPT.format(               # 拼主评估 Prompt
        question=question_text,
        answer=untrusted_answer,
    ) + think_context                                     # 末尾接上推理依据

    try:
        llm = get_llm("qa", temperature=0)                # 同样温度0
        response = await llm.ainvoke([HumanMessage(content=prompt)])  # 调 LLM 打标签
        quality_str = _msg_text(response).strip().lower() # 取文本转小写，便于匹配

        # 用 in 匹配（LLM 可能带空格/换行），命中哪个就用哪个标签
        if "excellent" in quality_str or "优秀" in quality_str:
            quality = AnswerQuality.EXCELLENT.value
        elif "weak" in quality_str or "较弱" in quality_str:
            quality = AnswerQuality.WEAK.value
        elif "no_answer" in quality_str or "未作答" in quality_str:
            quality = AnswerQuality.NO_ANSWER.value
        else:
            quality = AnswerQuality.ADEQUATE.value        # 兜底：模糊情况按基本及格
    except Exception as e:                                # 评估失败 → 兜底 ADEQUATE
        logger.warning("evaluate_answer.failed", error=str(e))
        quality = AnswerQuality.ADEQUATE.value

    logger.info(
        "evaluate_answer.done",
        stage=current_stage,
        quality=quality,
        total_turns=total_turns + 1,
    )

    return {
        "last_answer_quality": quality,                   # 本轮质量标签
        "total_turn_count":    total_turns + 1,           # 总轮数 +1
        "stage_turn_count":    state.get("stage_turn_count", 0) + 1,  # 阶段轮数 +1
    }
async def generate_response_node(state: InterviewState) -> dict:
    """
    分派主函数：根据当前阶段调用对应子函数生成考官回应。

    读取 state：
        current_stage    决定分派到哪个 _respond_*
        stage_turn_count 判断是否刚切换阶段（==1 → 插过渡语）
        messages         传给子函数 + 判断是否触发摘要
    返回（写回 state）：
        messages          考官这一轮的回复（AIMessage）
        should_summarize  本轮是否要触发摘要压缩
        以及各 _respond_* 子函数返回的字段（如 current_question / events_asked / followup_count）

    SYSTEM_PROCEDURE/ABNORMAL_HANDLING 阶段刚切换时（stage_turns==1）插入静态过渡语；
    THEORY_ORAL 的过渡（介绍评价+第一题）由 _respond_theory_oral 内部处理。
    """
    current_stage = state.get("current_stage", InterviewStage.SELF_INTRO.value)  # 当前阶段
    stage_turns   = state.get("stage_turn_count", 0)    # 当前阶段轮数
    messages      = state.get("messages", [])           # 对话消息

    # 阶段刚切换时（stage_turns==1）插入静态过渡语；只 SYSTEM_PROCEDURE 和 ABNORMAL_HANDLING 用
    transition_prefix = ""
    if stage_turns == 1 and current_stage not in (
        InterviewStage.SELF_INTRO.value, InterviewStage.THEORY_ORAL.value
    ):
        transition_prefix = STAGE_TRANSITION_PROMPTS.get(current_stage, "")  # 取该阶段过渡语

    # 按阶段分派到对应子函数，各自返回 (回复文本, 要写回的 updates)
    if current_stage == InterviewStage.SELF_INTRO.value:
        response_text, updates = await _respond_self_intro(state)
    elif current_stage == InterviewStage.THEORY_ORAL.value:
        response_text, updates = await _respond_theory_oral(state)
    elif current_stage == InterviewStage.SYSTEM_PROCEDURE.value:
        response_text, updates = await _respond_system_procedure(state)
    elif current_stage == InterviewStage.ABNORMAL_HANDLING.value:
        response_text, updates = await _respond_abnormal_handling(state)
    else:                                               # FINISHED 等：兜底文案
        response_text = "感谢您参加本次执照答辩，请稍等，正在生成评估报告..."
        updates = {}

    if transition_prefix:                               # 有过渡语就拼到回复开头
        response_text = transition_prefix + "\n\n" + response_text

    updates["messages"]         = [AIMessage(content=response_text)]  # 考官回复（追加进 messages）
    updates["should_summarize"] = should_trigger_summary(messages)   # 判断是否该压缩摘要

    logger.info(
        "generate_response.done",
        stage=current_stage,
        response_length=len(response_text),
    )

    return updates                                      # 返回更新，写回 state


def _build_system_with_summary(state: InterviewState) -> str:
    """构建包含历史摘要的 System Prompt（有摘要就追加，让考官"记得"早前对话）。"""
    position = state.get("exam_scope", "压水堆操纵员")  # 考核范围
    system   = SYSTEM_PROMPT.format(position=position)    # 渲染系统提示词
    summary  = state.get("existing_summary")              # 历史摘要（可能为空）
    if summary:                                           # 有摘要才追加
        system += f"\n\n【运行人员答辩历史摘要】\n{summary}"
    return system


def _build_messages(
    system: str,            # System Prompt 文本
    history: list,          # 完整对话历史
    current_prompt: str,    # 本轮要让 LLM 做的"任务描述"
    window: int = 10,       # 滑动窗口大小（保留最近几条历史）
) -> list:
    """
    构建发送给 LLM 的消息列表：
        [SystemMessage] + 滑动窗口历史（排除最后一条运行人员消息）+ current_prompt
    """
    result = [SystemMessage(content=system)]             # 第一条永远是 System
    # history[:-1] 排除最后一条运行人员消息（它已在 evaluate_answer 处理过，且 current_prompt 已涵盖）
    windowed = trim_messages_to_window(history[:-1], window_size=window)  # 截取最近 window 条
    for msg in windowed:
        if not isinstance(msg, SystemMessage):           # 跳过历史里的 System（避免重复）
            result.append(msg)
    result.append(HumanMessage(content=current_prompt))  # 末尾追加本轮任务描述
    return result

async def _respond_self_intro(state: InterviewState) -> tuple[str, dict]:
    """破冰自我介绍阶段：只生成欢迎开场白，邀请自我介绍（SELF_INTRO 仅 1 轮）。"""
    messages = state.get("messages", [])                 # 对话历史
    position = state.get("exam_scope", "压水堆操纵员") # 考核范围
    system   = _build_system_with_summary(state)         # 带摘要的 System Prompt

    prompt = SELF_INTRO_PROMPT["opening"].format(position=position)  # 开场白 Prompt
    llm = get_llm("interview", temperature=0.7)          # 温度0.7，开场白更自然
    response = await llm.ainvoke(_build_messages(system, messages, prompt, window=4))  # 调 LLM
    return _msg_text(response).strip(), {}               # 返回(回复文本, 空updates)

async def _respond_theory_oral(state: InterviewState) -> tuple[str, dict]:
    """
    基础理论阶段：出题或追问。

    读取 state：
        last_answer_quality  上轮质量（EXCELLENT 才追问）
        followup_count       当前题已追问次数（上限 2）
        current_question     当前题（None 表示要出新题）
        question_bank        题库（按 asked 标记选下一题）
        stage_turn_count     ==1 表示刚从 SELF_INTRO 切来
        exam_scope      考核范围
    返回 (回复文本, updates)，updates 可能含：
        question_bank（标记 asked）/ current_question / followup_count
    """
    messages       = state.get("messages", [])           # 对话历史
    quality        = state.get("last_answer_quality", AnswerQuality.ADEQUATE.value)  # 上轮质量
    followup_count = state.get("followup_count", 0)      # 当前题已追问次数
    current_q      = state.get("current_question")       # 当前题
    bank           = state.get("question_bank", [])      # 题库
    stage_turns    = state.get("stage_turn_count", 0)    # 本阶段轮数
    position       = state.get("exam_scope", "压水堆操纵员")  # 考核范围
    system         = _build_system_with_summary(state)   # 带摘要的 System Prompt
    updates: dict  = {}                                  # 收集要写回的字段

    # ── 路径1·特殊：刚从 SELF_INTRO 推进而来（stage_turns==1，尚无 current_question）──
    if stage_turns == 1 and current_q is None:
        unasked = [q for q in bank if not q.get("asked", False)]  # 未问过的题
        if not unasked:                                  # 题库空：给一句兜底
            return ("感谢你的自我介绍！接下来我们开始基础理论环节。", {})

        first_q  = unasked[0]                            # 取第一道题
        new_bank = [                                     # 把这道题标记成 asked=True（生成新list）
            {**q, "asked": True} if q["id"] == first_q["id"] else q
            for q in bank
        ]
        updates["question_bank"]    = new_bank           # 写回更新后的题库
        updates["current_question"] = first_q            # 设为当前题
        updates["followup_count"]   = 0                  # 追问计数清零

        intro_text = _get_last_operator_answer(messages)  # 运行人员的自我介绍文本
        prompt = INTRO_EVAL_THEORY_FIRST_PROMPT.format(    # 过渡 Prompt：评价介绍 + 问第一题
            intro=intro_text[:500],
            position=position,
            first_question=first_q["content"],
        )
        llm = get_llm("interview", temperature=0.5)      # 温度0.5
        response = await llm.ainvoke(_build_messages(system, messages, prompt, window=4))
        return _msg_text(response).strip(), updates

    # ── 判断是否追问当前题：只有回答 EXCELLENT 且没追问满 2 次才追问 ──
    should_followup = (
        current_q is not None
        and followup_count < MAX_FOLLOWUP_PER_QUESTION
        and quality == AnswerQuality.EXCELLENT.value     # 基础理论环节门槛高：仅 EXCELLENT
    )

    if should_followup:                                  # 路径2·追问当前题
        tags_str = ", ".join(current_q.get("tags", []))  # 把标签拼成系统/方向串
        prompt = THEORY_ORAL_PROMPT["followup"].format(
            question=current_q["content"],
            answer=_get_last_operator_answer(messages)[:600],
            quality=quality,
            tags=tags_str,
        )
        updates["followup_count"] = followup_count + 1   # 追问次数 +1
    else:                                                # 路径3·出下一道题
        unasked = [q for q in bank if not q.get("asked", False)]  # 未问过的题
        if not unasked:                                  # 题问完了 → 提示进入事件环节
            return (
                "好的，基础理论问题我们就聊到这里，接下来我想了解一下你的运行经历。",
                {"current_question": None},              # 清空当前题
            )

        next_q = unasked[0]                              # 取下一道题
        new_bank = [                                     # 标记成 asked=True
            {**q, "asked": True} if q["id"] == next_q["id"] else q
            for q in bank
        ]
        updates["question_bank"]    = new_bank           # 写回题库
        updates["current_question"] = next_q             # 设为当前题
        updates["followup_count"]   = 0                  # 追问计数清零

        prev_question = current_q["content"] if current_q else ""  # 上一题题干
        prev_answer   = _get_last_operator_answer(messages)[:600]    # 上一题回答
        prompt = THEORY_ORAL_PROMPT["ask_with_feedback"].format(     # 反馈上题 + 问下题
            question=prev_question,
            answer=prev_answer,
            quality=quality,
            next_question=next_q["content"],
        )

    llm = get_llm("interview", temperature=0.4)          # 温度0.4
    response = await llm.ainvoke(_build_messages(system, messages, prompt, window=8))  # window=8
    return _msg_text(response).strip(), updates          # 返回(回复文本, updates)

async def _respond_system_procedure(state: InterviewState) -> tuple[str, dict]:
    """
    事件深挖阶段：基于运行报告事件针对性追问。

    读取 state：
        last_answer_quality  上轮质量（EXCELLENT 或 ADEQUATE 都可追问，门槛比基础理论环节低）
        followup_count       当前事件已追问次数（上限 2）
        opreport_events      运行报告事件列表
        events_asked       已深挖过的事件名
        current_question     当前正在深挖的事件（动态构造的 dict）
        exam_scope      考核范围
    返回 (回复文本, updates)，updates 可能含：
        followup_count / current_question / events_asked
    """
    messages       = state.get("messages", [])           # 对话历史
    quality        = state.get("last_answer_quality", AnswerQuality.ADEQUATE.value)  # 上轮质量
    followup_count = state.get("followup_count", 0)      # 当前事件已追问次数
    events       = state.get("opreport_events", [])    # 运行报告事件
    events_asked = state.get("events_asked", [])     # 已深挖的事件名
    current_q      = state.get("current_question")       # 当前事件（dict）
    position       = state.get("exam_scope", "操纵员")  # 考核范围
    system         = _build_system_with_summary(state)   # 带摘要的 System Prompt
    updates: dict  = {}                                  # 收集要写回的字段

    if events:                                           # 有运行报告联动
        # 找下一个还没深挖过的事件
        next_event = None
        for p in events:
            if p.get("event_name") not in events_asked:
                next_event = p
                break

        # 事件环节追问门槛更低：EXCELLENT 或 ADEQUATE 均可追问
        should_followup = (
            current_q is not None
            and followup_count < MAX_FOLLOWUP_PER_QUESTION
            and quality in (AnswerQuality.EXCELLENT.value, AnswerQuality.ADEQUATE.value)
        )

        if should_followup:                              # 路径1·追问当前事件
            systems_str = ", ".join(current_q.get("systems", []))  # 系统串
            prompt = SYSTEM_PROCEDURE_PROMPT["followup_with_feedback"].format(
                event_name=current_q.get("event_name", ""),
                question=current_q["content"],
                answer=_get_last_operator_answer(messages)[:600],
                quality=quality,
                systems=systems_str,
                question_num=followup_count + 1,
            )
            updates["followup_count"] = followup_count + 1   # 追问次数 +1

        elif next_event:                                 # 路径2·切到新事件，问第1问
            systems_str = ", ".join(next_event.get("systems", []))
            quantified_str = "\n".join(                  # 把量化参数拼成多行
                f"- {h}" for h in next_event.get("quantified", [])
            ) or "（无量化数据）"

            prompt = SYSTEM_PROCEDURE_PROMPT["new_event"].format(
                event_name=next_event["event_name"],
                role=next_event.get("role", "运行人员"),
                systems=systems_str,
                quantified=quantified_str,
                description=next_event.get("description", "")[:200],
            )
            updates["current_question"] = {              # 动态构造当前事件 dict（非题库题）
                "content":      f"事件深挖：{next_event['event_name']}",
                "event_name": next_event["event_name"],
                "systems":   next_event.get("systems", []),
            }
            updates["events_asked"] = events_asked + [next_event["event_name"]]  # 记入已深挖
            updates["followup_count"] = 0                # 新事件追问计数清零

        else:                                            # 路径3·所有事件都深挖完 → 综合题
            prompt = SYSTEM_PROCEDURE_PROMPT["synthesis"].format(position=position)

    else:                                                # 路径4·无运行报告联动
        # 基于运行人员自述出系统/规程题（或处置设计题）
        prompt = SYSTEM_PROCEDURE_PROMPT["no_opreport"].format(
            position=position,
            answer=_get_last_operator_answer(messages)[:400],
        )

    llm = get_llm("interview", temperature=0.5)          # 温度0.5
    response = await llm.ainvoke(_build_messages(system, messages, prompt, window=10))  # window=10
    return _msg_text(response).strip(), updates          # 返回(回复文本, updates)

async def _respond_abnormal_handling(state: InterviewState) -> tuple[str, dict]:
    """
    异常处置收尾阶段：开放运行人员提问。

    读取 state：
        stage_turn_count  ≤1 发提问邀请，>1 回应运行人员的具体问题
        messages          取运行人员的提问
        exam_scope   回应时带上考核范围上下文
    返回 (回复文本, {})——本阶段不更新状态字段。
    """
    messages    = state.get("messages", [])              # 对话历史
    stage_turns = state.get("stage_turn_count", 0)       # 本阶段轮数
    position    = state.get("exam_scope", "操纵员")  # 考核范围
    system      = _build_system_with_summary(state)      # 带摘要的 System Prompt

    if stage_turns <= 1:                                 # 刚进 ABNORMAL_HANDLING：邀请运行人员提问
        prompt = ABNORMAL_HANDLING_PROMPT["opening"]
    else:                                                # 运行人员已提问：回应其问题
        last_answer = _get_last_operator_answer(messages) # 运行人员的提问
        prompt = ABNORMAL_HANDLING_PROMPT["respond_question"].format(
            question=last_answer[:300],
            position=position,
        )

    llm = get_llm("interview", temperature=0.6)          # 温度0.6，回应更灵活
    response = await llm.ainvoke(_build_messages(system, messages, prompt, window=4))  # window=4
    return _msg_text(response).strip(), {}               # 返回(回复文本, 空updates)
async def generate_report_node(state: InterviewState) -> dict:
    """
    基于完整对话记录和历史摘要，生成五维度结构化评估报告。

    读取 state：
        messages           完整对话（取最近 40 条格式化）
        existing_summary   历史摘要（早期对话压缩，作全局视角）
        exam_scope    考核范围
        total_turn_count   总轮数（写进 Prompt 和 structured_output）
        session_id         写进 structured_output
    返回（写回 state）：
        report             五维度报告 dict（给 save_report 存库）
        messages           答辩结束通知（AIMessage）
        structured_output  给 API 层直接读的摘要数据
    """
    messages  = state.get("messages", [])                # 完整对话
    summary   = state.get("existing_summary", "")        # 历史摘要
    position  = state.get("exam_scope", "压水堆操纵员") # 考核范围

    # 取最近 40 条对话，只保留运行人员/考官消息，格式化成文本
    recent_messages = [
        msg for msg in messages[-40:]                    # 最近 40 条
        if isinstance(msg, (HumanMessage, AIMessage))    # 只要人/AI 消息
    ]
    conversation_text = "\n".join([                      # 拼成"角色：内容"多行文本
        f"{'考官' if isinstance(m, AIMessage) else '运行人员'}："
        f"{_msg_text(m)}"
        for m in recent_messages
    ])

    prompt = GENERATE_REPORT_PROMPT.format(              # 拼报告 Prompt（双层输入）
        position=position,
        history_summary=summary or "（无历史摘要）",      # 早期对话用摘要
        conversation=wrap_untrusted(conversation_text[-4000:], source="interview_transcript", max_chars=4000),
        total_turns=state.get("total_turn_count", 0),
    )

    structured_llm = get_structured_llm("interview", InterviewReport)

    report_dict = None
    for attempt in range(2):                             # function_calling 偶发返回 None → 判空+重试
        try:
            result: InterviewReport = await structured_llm.ainvoke([
                SystemMessage(content=SYSTEM_PROMPT.format(position=position) + "\n\n" + UNTRUSTED_NOTICE),
                HumanMessage(content=prompt),
            ])
            if result is None:
                raise ValueError("structured output returned None")
            report_dict = result.model_dump()
            break
        except Exception as e:
            if attempt == 0:
                logger.warning("generate_report.retry", error=str(e))
                await asyncio.sleep(1)
            else:
                logger.warning("generate_report.failed", error=str(e))

    if report_dict is None:                              # 两次均失败 → 明确失败，绝不伪造评分
        raise RuntimeError("答辩报告生成失败（模型返回异常/分数越界），请稍后重试")

    overall_score = report_dict.get("overall_score", 0)  # 取综合分
    closing_message = (                                   # 拼答辩结束通知（展示给前端）
        f"好的，本次执照答辩到这里就结束了，感谢你的参与！\n\n"
        f"下面是你的整体表现总结：\n\n"
        f"**综合评分：{overall_score} / 100**\n\n"
        f"详细的各维度分析和改进建议可以在答辩记录中查看。"
    )

    logger.info(
        "generate_report.done",
        overall_score=overall_score,
        dimensions=len(report_dict.get("dimensions", [])),
    )

    return {
        "report":   report_dict,                          # 给 save_report 存库
        "messages": [AIMessage(content=closing_message)], # 结束通知（追加进 messages）
        "structured_output": {                            # 给 API 层直接读的摘要
            "session_id":  state["session_id"],
            "report":      report_dict,
            "total_turns": state.get("total_turn_count", 0),
        },
    }
async def save_report_node(state: InterviewState) -> dict:
    """
    将 InterviewReport 写入 interview_sessions，更新 status=finished。

    读取 state：
        operator_id / session_id  拼 thread_id 定位会话行
        report                   7.9 生成的报告 dict
    返回：{}（不改 state，只落库）
    """
    thread_id = build_thread_id(state["operator_id"], state["session_id"])  # 定位会话的 key
    report    = state.get("report", {})                  # 取报告 dict

    async with AsyncSessionLocal() as session:           # 开异步 DB 会话
        try:
            result = await session.execute(              # UPDATE（行已在 POST /sessions 插过）
                text("""
                    UPDATE interview_sessions
                    SET report        = CAST(:report AS JSONB),
                        overall_score = :overall_score,
                        status        = 'finished',
                        finished_at   = NOW(),
                        updated_at    = NOW()
                    WHERE thread_id = :thread_id
                """),
                {
                    "report":        json.dumps(report, ensure_ascii=False),  # dict→JSON 字符串（中文不转义）
                    "overall_score": report.get("overall_score", 0),          # 综合分单独存一列
                    "thread_id":     thread_id,
                },
            )
            if getattr(result, "rowcount", 0) == 0:
                raise RuntimeError(f"会话记录不存在: thread_id={thread_id}")
            await session.commit()                       # 提交
            logger.info("save_report.done", thread_id=thread_id)
        except Exception as e:                           # 落库失败必须抛出：不能吞掉导致状态永远 in_progress
            await session.rollback()
            logger.error("save_report.db_failed", error=str(e), exc_info=True)
            raise

    return {"report_saved": True}

async def save_memory_node(state: InterviewState) -> dict:
    """
    按需触发摘要压缩，将最新摘要 UPSERT 到 interview_sessions。

    读取 state：
        messages / operator_id / session_id / tenant_id / exam_scope / opreport_review_id
        existing_summary   现有摘要（压缩时与之合并）
        should_summarize   是否触发压缩
    返回：{}（不改 state，只落库）

    ON CONFLICT (thread_id) 需要表上有 UNIQUE(thread_id) 约束。
    """
    messages   = state.get("messages", [])               # 对话历史
    operator_id = state["operator_id"]                     # 运行人员 ID
    session_id = state["session_id"]                     # 会话 ID
    tenant_id  = state["tenant_id"]                      # 租户 ID
    thread_id  = build_thread_id(operator_id, session_id) # 定位 key
    summary    = state.get("existing_summary")           # 现有摘要

    # 按需压缩：should_summarize 为 True 时调 LLM 把对话压成新摘要
    if state.get("should_summarize", False):
        try:
            summary = await compress_to_summary(messages, summary)  # 与旧摘要合并压缩
        except Exception as e:
            logger.warning("save_memory.compress_failed", error=str(e))

    async with AsyncSessionLocal() as session:           # 开异步 DB 会话
        try:
            await session.execute(                       # UPSERT：存在则更新摘要，不存在则插入
                text("""
                    INSERT INTO interview_sessions
                        (id, tenant_id, operator_id, session_id, thread_id,
                         exam_scope, opreport_review_id, summary, status)
                    VALUES
                        (:id, :tenant_id, :operator_id, :session_id, :thread_id,
                         :exam_scope, :opreport_review_id, :summary, 'in_progress')
                    ON CONFLICT (thread_id) DO UPDATE
                        SET summary    = EXCLUDED.summary,
                            updated_at = NOW()
                """),
                {
                    "id":               str(uuid.uuid4()),              # 插入时的新主键
                    "tenant_id":        tenant_id,
                    "operator_id":       operator_id,
                    "session_id":       session_id,
                    "thread_id":        thread_id,
                    "exam_scope":  state.get("exam_scope", ""),
                    "opreport_review_id": state.get("opreport_review_id"),
                    "summary":          summary,                        # 最新摘要
                },
            )
            await session.commit()                       # 提交
        except Exception as e:                           # 失败回滚 + 记日志
            await session.rollback()
            logger.warning("save_memory.db_failed", error=str(e))

    return {}