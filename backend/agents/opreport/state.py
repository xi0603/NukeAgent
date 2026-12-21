from typing import Annotated, Optional
from typing_extensions import TypedDict
from langgraph.graph.message import add_messages      # 消息列表的「追加」合并器
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, Field


# ──────────────────────────────────────────────────────────────
# 一、结构化提取结果（LLM 输出目标：核电运行报告结构化）
# ──────────────────────────────────────────────────────────────

class LicenseItem(BaseModel):
    """单条执照/授权信息。"""
    license_type: str = Field(description="执照/授权类型，如 RO 操纵员执照、SRO 高级操纵员执照、辐射防护授权")
    scope:        str = Field(description="授权范围，如压水堆、特定系统/区域")
    level:        str = Field(default="", description="执照等级")
    validity:     str = Field(default="", description="有效期，如 2024.01 - 2026.01")


class EventItem(BaseModel):
    """单条事件/操作条目（报告正文中记录的运行事件、设备操作、异常处置等）。"""
    event_name:   str       = Field(description="事件/操作名称")
    role:         str       = Field(description="运行人员在其中担任的角色，如主控操纵员/现场操作员")
    time:         str       = Field(description="事件发生/操作时间")
    systems:      list[str] = Field(default_factory=list, description="涉及的系统/设备，如 RCP、RRA、SIS、ASG 等")
    description:  str       = Field(description="事件/操作描述原文（保留原始表述）")
    quantified:   list[str] = Field(default_factory=list, description="量化参数亮点列表（含数字的运行参数/阈值/时间点）")


class ShiftItem(BaseModel):
    """单条值班/运行经历记录。"""
    shift:        str       = Field(description="班次/值，如白班/中班/夜班或值别")
    post:         str       = Field(description="岗位，如主控操纵员/现场操作员/值长")
    duration:     str       = Field(description="值班时间")
    systems:      list[str] = Field(default_factory=list, description="当值涉及的运行系统")
    description:  str       = Field(description="运行内容原文")


class OpReportStructured(BaseModel):
    """运行报告结构化提取结果（完整 Schema）——extract_structured 节点的输出目标。"""
    # 基本信息
    operator_name:  str  = Field(description="运行人员姓名")
    employee_no:    str  = Field(default="", description="工号")
    shift_group:    str  = Field(default="", description="班组/值")
    shift_post:     str  = Field(default="", description="值班岗位，如主控操纵员/现场操作员")
    # 执照/授权（按有效期倒序）
    licenses:       list[LicenseItem] = Field(default_factory=list)
    # 授权
    authorizations_raw: str       = Field(default="", description="授权栏原始文本")
    authorizations:     list[str] = Field(default_factory=list, description="解析后的授权列表")
    # 事件/操作条目
    events:         list[EventItem] = Field(default_factory=list)
    # 值班/运行经历
    shift_records:  list[ShiftItem] = Field(default_factory=list)
    # 其他
    certifications: list[str] = Field(default_factory=list, description="资质证书列表")
    report_summary: str       = Field(default="", description="报告/值班摘要原文")


# ──────────────────────────────────────────────────────────────
# 二、六维度评审结果
# ──────────────────────────────────────────────────────────────

class DimensionScore(BaseModel):
    """单个评审维度结果。"""
    dimension:   str       = Field(default="", description="维度名称（代码层覆盖，LLM 可留空）")
    score:       int       = Field(ge=0, le=100, description="得分 0-100")
    weight:      float     = Field(default=0.0, description="权重（代码层覆盖，LLM 可填 0）")
    issues:      list[str] = Field(default_factory=list, description="该维度问题列表")
    suggestions: list[str] = Field(default_factory=list, description="改进建议列表")


class IssueItem(BaseModel):
    """单条诊断问题。"""
    priority:    str = Field(description="优先级：high / medium / low")
    dimension:   str = Field(description="所属维度")
    description: str = Field(description="问题描述（1句话）")
    location:    str = Field(description="问题在报告中的定位，如：事件记录-主泵跳闸-第2句")
    suggestion:  str = Field(description="具体修改建议（可操作）")


class IssueList(BaseModel):
    """IssueItem 列表的包装类（with_structured_output 要求顶层是对象而非裸列表）。"""
    items: list[IssueItem]


class OpReportSummary(BaseModel):
    """运行报告整体评价——generate_summary 节点的输出目标。"""
    highlights:        list[str] = Field(description="2-3 条核心亮点")
    core_improvements: list[str] = Field(description="2-3 条最重要的改进方向")
    overall_comment:   str       = Field(description="1-2 句综合评语")
    fit_assessment:    str       = Field(description="对值班岗位胜任度的评估（1句话）")


class OpReportState(TypedDict):
    """运行报告审查 Agent 完整 State。字段按数据流阶段分组，对应各节点的产出。"""

    # ── 请求上下文 ──
    messages:       Annotated[list[BaseMessage], add_messages]  # 对话消息（追加合并）
    operator_id:     str
    tenant_id:      str
    review_id:      str        # opreport_reviews 表的 UUID
    pdf_minio_path: str        # 对象存储路径（本地模式留空，遗留字段）
    pdf_local_path: str        # 本地临时文件路径（真正用的）

    # ── 解析中间结果 ──
    raw_text:       str        # extract_text 产出：PDF 全文
    page_count:     int        # PDF 页数

    # ── 结构化提取结果 ──
    structured:     Optional[dict]   # extract_structured 产出：OpReportStructured.model_dump()

    # ── 六维度评审结果 ──
    dimension_scores: list[dict]     # run_six_dimensions 产出：六维度各一条
    weighted_score:   float          # 加权综合得分 0-100

    # ── 逐条问题诊断 ──
    issues:          list[dict]      # diagnose_issues 产出：IssueItem 列表，按优先级排序

    # ── 整体评价 ──
    summary:         Optional[dict]  # generate_summary 产出：OpReportSummary.model_dump()

    # ── 降级标记 ──
    fallback_used:    bool
    structured_output: Optional[dict]


if __name__ == '__main__':
    from pydantic import ValidationError

    # ① 嵌套构建一份结构化运行报告，并 dump 成字典
    r = OpReportStructured(
        operator_name="张三",
        shift_post="主控操纵员",
        licenses=[LicenseItem(license_type="RO 操纵员执照", scope="压水堆", validity="2024.01-2026.01")],
        authorizations=["反应堆控制", "专设安全设施操作"],
        events=[EventItem(event_name="主泵跳闸处置", role="主控操纵员", time="2025-06-01 03:20",
                          systems=["RCP", "RRA"], description="按规程执行紧急处置并记录参数变化",
                          quantified=["一回路压力 15.5MPa", "主泵转速降至 0 用时 3s"])],
    )
    print("① 结构化报告 operator_name:", r.operator_name, "| 事件数:", len(r.events),
          "| 第一条事件系统:", r.events[0].systems)

    # ④ 校验：缺必填字段会报错
    try:
        LicenseItem(scope="只有范围")   # 缺 license_type
    except ValidationError as e:
        print("④ 缺必填字段校验:", e.error_count(), "个错误（license_type 必填）")
        raise
