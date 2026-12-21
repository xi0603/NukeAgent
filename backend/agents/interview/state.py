# backend/agents/interview/state.py

from typing import Annotated, Optional
from typing_extensions import TypedDict
from langgraph.graph.message import add_messages
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, Field
from enum import Enum


class InterviewStage(str, Enum):
    """操纵员执照答辩的五个阶段（状态机的状态取值）。"""
    SELF_INTRO        = "self_intro"        # 自我介绍与岗位认知
    THEORY_ORAL       = "theory_oral"       # 基础理论答辩：反应堆物理/热工水力/核安全
    SYSTEM_PROCEDURE  = "system_procedure"  # 系统/规程知识答辩：系统组成/技术规格书/运行规程
    ABNORMAL_HANDLING = "abnormal_handling" # 异常与事故工况处置：EOP/应急响应
    FINISHED          = "finished"          # 终态：触发报告生成


class AnswerQuality(str, Enum):
    """运行人员单次回答的质量标签（驱动追问/换题决策）。"""
    EXCELLENT = "excellent"   # 优秀：有具体规程条文/系统参数/处置依据
    ADEQUATE  = "adequate"    # 基本合格：方向对但缺规程细节
    WEAK      = "weak"        # 较弱：方向偏或太表面
    NO_ANSWER = "no_answer"   # 未作答：明说不知道或为空


class DimensionEval(BaseModel):
    """单个维度的评估结果"""
    dimension:  str       = Field(description="评估维度名称")
    score:      int       = Field(ge=0, le=100, description="得分 0-100")
    comment:    str       = Field(description="1-2句评语")
    highlights: list[str] = Field(default_factory=list, description="亮点列举")
    weaknesses: list[str] = Field(default_factory=list, description="薄弱点列举")


class InterviewReport(BaseModel):
    """执照答辩五维度评估报告"""
    dimensions:         list[DimensionEval]
    overall_score:      int       = Field(ge=0, le=100, description="综合得分 0-100（五维度加权平均）")
    strengths:          list[str] = Field(description="2-3条核心优势（真实答辩表现）")
    improvements:       list[str] = Field(description="2-3条重点提升方向")
    overall_comment:    str       = Field(description="2-3句综合评语")
    recommended_topics: list[str] = Field(description="建议重点复习的3-5个知识点")
    next_step_advice:   str       = Field(description="下一步备考建议（1-2句）")


class InterviewState(TypedDict):
    """操纵员执照答辩 Agent 完整 State（跨轮由 MemorySaver 持久化）"""

    # ── 请求上下文 ─────────────────────────────────────────────
    messages:         Annotated[list[BaseMessage], add_messages]  # 对话消息；add_messages 让新消息自动追加而非覆盖
    operator_id:       str           # 运行人员 ID
    tenant_id:        str           # 租户 ID（多租户隔离）
    session_id:       str           # 会话 ID（API 层生成）
    exam_scope:  str           # 执照类别/考核范围，决定出题方向

    # ── 运行报告联动数据（从运行报告审查结果读取，可为空）──────────────
    opreport_review_id: Optional[str]  # 关联的运行报告审查记录 ID；非空才做事件深挖
    opreport_events:  list[dict]    # 运行报告事件列表（每项 = 名称/角色/系统/参数亮点）
    opreport_authorizations:    list[str]     # 运行报告授权列表

    # ── 答辩阶段控制 ───────────────────────────────────────────
    current_stage:    str           # 当前阶段，InterviewStage 枚举值
    stage_turn_count: int           # 当前阶段已进行的轮数
    total_turn_count: int           # 总轮数（跨阶段累计）
    max_turns:        int           # 轮数上限，默认 40

    # ── 题目管理 ───────────────────────────────────────────────
    question_bank:    list[dict]    # 题库；每项 {id, content, difficulty, tags, asked}
    current_question: Optional[dict] # 当前正在问/追问的题
    events_asked:   list[str]     # 已深挖过的事件名称列表（防重复深挖）

    # ── 回答质量追踪 ───────────────────────────────────────────
    last_answer_quality: str        # 上一条回答的质量标签，AnswerQuality 枚举值
    followup_count:      int        # 当前问题已追问次数（上限 2）

    # ── 记忆管理 ───────────────────────────────────────────────
    existing_summary:    Optional[str]   # 历史对话摘要（DB 持久化，长对话压缩用）
    should_summarize:    bool            # 本轮是否需要触发摘要压缩

    # ── 评估结果（答辩结束后填充）────────────────────────────
    report:              Optional[dict]  # 五维度报告，InterviewReport.model_dump() 的结果
    report_saved:        bool            # 报告是否已成功写入 DB（false 时路由会重试生成/落库）

    # ── 降级标记 ────────────────────────────────────────────────
    fallback_used:       bool            # 是否用过兜底逻辑（如报告生成失败走兜底）
    structured_output:   Optional[dict]  # 供 API 层直接读取的结构化结果（如报告摘要）
