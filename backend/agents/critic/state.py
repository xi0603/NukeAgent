# backend/agents/critic/state.py
# 质疑评审 Agent（Critic）的 State 与结构化输出 Schema。
# 职责：对运行报告审查 / 安全月考试卷批改的产出逐项"找茬"——质疑、打分、评价合理性，
#       并给出 pass / reject 判定；是否真正放行由代码层确定性阈值卡口决定。

from typing import Annotated, Optional
from typing_extensions import TypedDict
from langgraph.graph.message import add_messages
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, Field


class CriticFinding(BaseModel):
    """一条质疑发现（挑刺点）。"""
    category:    str = Field(description="问题类别：证据不足 / 评分畸高畸低 / 逻辑矛盾 / 遗漏项 / 规则不符 / 表述空泛")
    severity:    str = Field(description="严重程度：high / medium / low")
    target:      str = Field(description="质疑对象：如 维度名 / 第N题 / 总体评价 / 问题清单")
    challenge:   str = Field(description="质疑点：你具体质疑什么、为什么站不住脚")
    evidence:    str = Field(description="依据：原始材料或评分结果中的具体证据")
    suggestion:  str = Field(description="整改建议：应如何复核或修正")


class ItemAssessment(BaseModel):
    """对单个评审对象（维度 / 题目）的独立打分。"""
    item:    str = Field(description="对象名称：六维度名称 / 第N题 / 总体结论")
    score:   int = Field(ge=0, le=100, description="该对象的合理性得分 0-100")
    verdict: str = Field(description="合理性判断：reasonable / questionable / unreasonable")
    comment: str = Field(description="一句话评价依据")


class CriticVerdict(BaseModel):
    """质疑评审 Agent 的结构化输出目标。"""
    reasonableness_score: int = Field(ge=0, le=100, description="对上游产出整体合理性的打分 0-100（越严格越好）")
    verdict:              str = Field(description="初步结论：pass（可放行） / reject（需人工介入）")
    confidence:           float = Field(ge=0.0, le=1.0, description="你对本次判定结论的置信度 0-1")
    overall_comment:      str = Field(description="总体评价：该产出是否合理、最大风险是什么")
    findings:             list[CriticFinding] = Field(default_factory=list, description="质疑发现清单")
    item_assessments:     list[ItemAssessment] = Field(default_factory=list, description="逐项合理性打分")
    strengths:            list[str] = Field(default_factory=list, description="经核验确实站得住脚的优点")


class CriticState(TypedDict, total=False):
    """质疑评审 Agent 的 LangGraph State。"""
    messages: Annotated[list[BaseMessage], add_messages]

    # ── 请求上下文 ──
    operator_id: str
    tenant_id:   str
    session_id:  str

    # ── 待评审对象 ──
    target_type:    str          # "opreport" | "safety_exam"
    target_id:      str          # review_id / submission_id
    target_payload: dict         # 上游 Agent 产出的结构化结果
    source_text:    str          # 上游原始文本（运行报告原文节选 / 试卷题目与作答）

    # ── 中间结果 ──
    evidence_digest:  str        # 整理后的评审材料摘要（送 LLM）
    challenge_result: Optional[dict]   # LLM 原始结构化结论

    # ── 最终判定 ──
    verdict:             str     # pass / reject（代码层确定性卡口后的最终结论）
    reasonableness_score: int
    confidence:          float
    findings:            list[dict]
    item_assessments:    list[dict]
    decision_reasons:    list[str]   # 放行/拦截的具体理由（规则可追溯）
    review_failed:       bool        # 质疑评审自身失败（失败按保守策略转人工）

    fallback_used:     bool
    structured_output: Optional[dict]