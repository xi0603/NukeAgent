# backend/agents/summary/state.py
# 结果汇总 Agent（Result Summary）的 State 与结构化输出 Schema。
# 职责：把「上游 Agent 原始产出 + 质疑评审结论 + 人工决策」汇总为最终可交付结果。

from typing import Annotated, Optional
from typing_extensions import TypedDict
from langgraph.graph.message import add_messages
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, Field


class FinalResult(BaseModel):
    """最终结果的结构化输出目标。"""
    title:                 str = Field(description="最终结果标题，如「运行报告审查最终结论」")
    final_score:           float = Field(description="最终综合得分（与上游口径一致；人工改分时以人工为准）")
    final_conclusion:      str = Field(description="最终结论：面向运行人员的 2-4 句综合结论")
    critic_verdict_summary: str = Field(description="对质疑评审过程的概括：合理性得分、主要质疑点及处置")
    human_decision_summary: str = Field(description="人工处理说明：无人工介入 / 人工放行 / 人工修改了哪些内容")
    key_findings:          list[str] = Field(default_factory=list, description="最终保留的关键发现（原问题+质疑确认项）")
    required_actions:      list[str] = Field(default_factory=list, description="运行人员/考官需要执行的整改或复核动作")
    risk_level:            str = Field(description="最终风险等级：low / medium / high")


class SummaryState(TypedDict, total=False):
    """结果汇总 Agent 的 LangGraph State。"""
    messages: Annotated[list[BaseMessage], add_messages]

    # ── 请求上下文 ──
    operator_id: str
    tenant_id:   str
    session_id:  str

    # ── 汇总输入 ──
    target_type:    str        # "opreport" | "safety_exam"
    target_id:      str
    target_payload: dict       # 上游 Agent 原始产出
    critic_result:  dict       # 质疑评审 Agent 的 structured_output
    human_decision: Optional[dict]   # 人工处理决定（None 表示自动放行）

    # ── 中间结果与输出 ──
    evidence_digest:   Optional[str]
    final_output:      Optional[dict]
    fallback_used:     bool
    structured_output: Optional[dict]