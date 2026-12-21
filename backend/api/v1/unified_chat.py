# backend/api/v1/unified_chat.py
# 统一 AI 助手入口：意图识别 → 路由决策可视化 → Agent 执行
#
# SSE 事件类型：
#   routing_decision  路由决策结果（agent_type / confidence / reason / execution_mode）
#   progress          QA 流水线进度提示（检索知识库...等）
#   token             QA Agent 流式 token
#   guidance          非 QA 意图的引导消息（含跳转链接）
#   pipeline_plan     多 Agent 协同计划（steps 数组，含各步 label/desc/action_url）
#   meta              QA 回答完毕后的元数据（answer_mode / sources 等）
#   done              流结束信号
#   error             异常

import json
import re
from dataclasses import dataclass
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse
from langchain_core.messages import HumanMessage

from backend.core.orchestrator import AgentType, ExecutionMode   # 8.2 定义的枚举
from backend.core.llm_factory import get_llm, get_structured_llm  # 3.4 的 LLM 工厂
from backend.core.route_policy import resolve_route_policy
from backend.dependencies import get_current_user                # 3.6 的认证依赖
from backend.core.logger import get_logger

router = APIRouter()
logger = get_logger(__name__)


# ── Agent 中文名映射（路由卡片展示用）──────────────────────────
_AGENT_DISPLAY = {
    AgentType.QA:        "规程问答",
    AgentType.SAFETY_EXAM:      "安全月考",
    AgentType.OPREPORT:    "运行报告审查",
    AgentType.INTERVIEW: "执照答辩",
}

# ── 非 QA 意图的引导消息和跳转路径 ─────────────────────────────
# safety_exam/opreport/interview 需要专门的页面（上传文件/选执照类别），统一入口不直接执行，
# 而是返回引导卡片，让前端把用户导到对应功能页。
_GUIDANCE = {
    AgentType.SAFETY_EXAM: {
        "message": "检测到您需要进行安全月考。请前往「安全月考」页面上传 Word 格式答卷，AI 将自动完成三轨批改并分析知识薄弱点。",
        "action_label": "前往安全月考",
        "action_url": "/safety_exam",
    },
    AgentType.OPREPORT: {
        "message": "检测到您需要进行运行报告审查。请前往「运行报告审查」页面上传 PDF 格式运行报告，AI 将从六个维度进行评分并给出改进建议。",
        "action_label": "前往运行报告审查",
        "action_url": "/opreport",
    },
    AgentType.INTERVIEW: {
        "message": "检测到您需要进行执照答辩。请前往「执照答辩」页面选择执照类别和考核范围，AI 将进行基础理论与系统规程双轨考察。",
        "action_label": "前往执照答辩",
        "action_url": "/interview",
    },
}

# ── QA Agent 节点进度提示（与 qa.py 保持一致，8.5 用到）────────
_PROGRESS_LABELS = {
    "classify_query":        "理解问题中...",
    "retrieve":              "召回相关文档...",
    "hyde_generate":         "理解问题中...",
    "multi_query_rewrite":   "改写查询中...",
    "generate_general":      "思考中...",
    "verify_groundedness":   "校验引用一致性...",
    "repair_answer":         "重新组织回答...",
}
_GENERATE_NODES = {"generate_rag", "generate_direct", "generate_general"}  # QA 的三个生成节点
# ── 去除末尾标点空白，用于关键词精确比对 ──────────────────────────
_STRIP_TAIL_RE = re.compile(r"[\s!！?？。~～,.，。]+$")

# ── 类别一：问候（你好 / 在吗）────────────────────────────────────
_HELLO_KEYWORDS = frozenset([
    "你好", "您好", "hi", "hello", "hey", "哈喽", "嗨",
    "在吗", "在不在", "在线吗", "有人吗",
])

# ── 类别二：感谢（谢谢 / 辛苦了 / 太棒了）────────────────────────
_THANKS_KEYWORDS = frozenset([
    "谢谢", "感谢", "多谢", "谢了", "非常感谢", "万分感谢",
    "辛苦了", "辛苦", "麻烦了", "不好意思",
    "太棒了", "太好了", "厉害", "厉害了", "牛", "牛啊", "牛逼",
    "好的好的", "明白了", "懂了", "知道了", "收到",
])

# ── 类别三：道别（再见 / bye）──────────────────────────────────────
_BYE_KEYWORDS = frozenset([
    "再见", "拜拜", "拜", "88", "886", "bye", "goodbye", "byebye",
    "下次见", "下次再聊", "先走了", "先撤了", "溜了", "闪了",
])

# ── 类别四：身份询问（你是谁 / 介绍你自己）── 正则匹配 ──────────────
_IDENTITY_RE = re.compile(
    r"(你|您)(是谁|叫什么|的名字|是什么|是.*AI|是.*机器人|是.*助手)"
    r"|介绍.{0,4}(你自己|自己|一下)"
    r"|你是谁"
    r"|你叫(啥|什么名)",
    re.IGNORECASE,
)

# ── 类别五：功能询问（你能做什么 / 怎么用）── 正则匹配 ──────────────
_CAPABILITY_RE = re.compile(
    r"(你|您)(能|可以|会).{0,6}(做|帮|干)"
    r"|(你|您).{0,4}(功能|用途|能力|特点)"
    r"|怎么(用|使用)(你|您|这个)?"
    r"|(使用说明|帮助菜单)"
    r"|你能帮(我|忙)吗",
    re.IGNORECASE,
)
# 英文 help/usage 只在「整句就是该词」时命中，避免 "help me understand LOCA" 被误判为功能询问
_CAPABILITY_EXACT_RE = re.compile(
    r"^\s*(help|usage|帮助|使用说明|帮助菜单)\s*[!！。.?？]*\s*$", re.IGNORECASE
)


# ── 多 Agent 能力说明（HELLO / IDENTITY / CAPABILITY 共享结尾）────
_MULTI_AGENT_TIP = (
    "- **多 Agent 协同**：描述综合需求（如「帮我准备取照」），"
    "AI 将自动串联运行报告审查 + 执照答辩两个 Agent 协同为您服务\n"
)

# ── 五类回复模板（节选问候，其余结构相同）──────────────────────────
_REPLY_HELLO = (
    "您好！我是 NukeAgent AI 助手。\n\n"
    "我可以帮您：\n"
    "- **规程问答**：直接输入问题，我会从知识库中检索并解答\n"
    "- **安全月考**：告诉我「我要提交考核卷」，AI 完成三轨批改和知识薄弱点分析\n"
    "- **运行报告审查**：告诉我「帮我看看运行报告」，AI 给出六维度评分与改进建议\n"
    "- **执照答辩**：告诉我「我要执照答辩」，开启基础理论与系统规程双轨考察\n"
    + _MULTI_AGENT_TIP
    + "\n请问有什么可以帮到您？"
)

_REPLY_THANKS = (
    "不客气，很高兴能帮到您！\n\n"
    "如果还有其他问题，随时告诉我，我随时在线。"
)

_REPLY_BYE = (
    "再见！希望今天的培训对您有所帮助，期待下次与您交流。\n\n"
    "祝您工作顺利！"
)

_REPLY_IDENTITY = (
    "我是 **NukeAgent AI 助手**，一个面向 核电运行安全的智能辅助平台。\n\n"
    "我由多个专业 Agent 协同构成：\n"
    "- **规程问答 Agent**：基于 RAG 知识库，7x24 即时解答规程问题\n"
    "- **安全月考 Agent**：AI 三轨并行批改 + 知识薄弱点分析\n"
    "- **运行报告审查 Agent**：六维度质量评审，提供原文定位的修改建议\n"
    "- **执照答辩 Agent**：基础理论 + 系统规程双轨考察，生成结构化报告\n"
    + _MULTI_AGENT_TIP
    + "\n有什么可以帮到您吗？"
)

_REPLY_CAPABILITY = (
    "我能为您提供以下功能：\n\n"
    "**单 Agent 直达**\n"
    "- 直接输入规程问题 → 规程问答（RAG 知识库检索）\n"
    "- 「提交安全月考」 → 上传 Word 答卷，AI 完成批改并分析薄弱点\n"
    "- 「审查我的运行报告」 → 上传 PDF 运行报告，六维度评分 + 改进建议\n"
    "- 「开始执照答辩」 → 选择执照类别，进入双轨答辩考察\n\n"
    "**多 Agent 协同**\n"
    + _MULTI_AGENT_TIP
    + "\n直接告诉我您的需求，我会自动路由到最合适的 Agent。"
)

def _pre_filter(text: str) -> str | None:
    """
    规则前置拦截，返回模板回复字符串；无命中返回 None（继续正常路由）。
    五类社交/元场景均为零 Token 消耗（不调 LLM）。
    """
    t = text.strip()
    t_lower = _STRIP_TAIL_RE.sub("", t.lower())      # 转小写 + 去末尾标点，得到比对用文本
    # 类别一：问候（精确匹配整句）
    if t_lower in _HELLO_KEYWORDS:
        return _REPLY_HELLO

    # 类别二：感谢（精确匹配整句）
    if t_lower in _THANKS_KEYWORDS:
        return _REPLY_THANKS

    # 类别三：道别（精确匹配整句）
    if t_lower in _BYE_KEYWORDS:
        return _REPLY_BYE

    # 类别四：身份询问（正则，用原文 t 而非去标点的 t_lower）
    if _IDENTITY_RE.search(t):
        return _REPLY_IDENTITY

    # 类别五：功能询问（正则）
    if _CAPABILITY_RE.search(t) or _CAPABILITY_EXACT_RE.match(t):
        return _REPLY_CAPABILITY

    return None                                      # 五类都没命中 → 交给 LLM 路由

# ── LLM 路由 Prompt：让模型把用户输入归到 6 类之一，返回 JSON ──
_ROUTE_PROMPT = """判断用户需求应路由到哪个功能。

可选功能：
- qa          : 规程知识问答（用户直接提问，不涉及文件上传）
- safety_exam        : 考核卷/作业批改（需上传 Word 答卷，用户提到"批改""答卷""提交考核卷"等）
- opreport      : 运行报告审查（需上传 PDF 运行报告，用户提到"运行报告""帮我看看运行报告"等）
- interview   : 执照答辩（用户提到"答辩""练习答辩""执照答辩"等）
- multi_agent : 综合取照准备（用户同时提到运行报告 + 答辩，或"全套""一条龙""取照准备"等）
- clarify     : 意图不明确，无法判断，需要追问

严格按以下 JSON 格式返回，不要有其他内容：
{{"label": "功能名", "confidence": 0.0-1.0, "reason": "一句话说明判断依据"}}

用户输入：{message}"""

# 结构化输出（function calling）版路由 Prompt：label/confidence/reason 由 Pydantic schema 约束
_ROUTE_PROMPT_STRUCTURED = """判断用户需求应路由到哪个功能，并给出路由置信度（0~1，越不确定越低）。

可选功能：
- qa          : 规程知识问答（用户直接提问，不涉及文件上传）
- safety_exam : 考核卷/作业批改（需上传 Word 答卷，用户提到"批改""答卷""提交考核卷"等）
- opreport    : 运行报告审查（需上传 PDF 运行报告，用户提到"运行报告""帮我看看运行报告"等）
- interview   : 执照答辩（用户提到"答辩""练习答辩""执照答辩"等）
- multi_agent : 综合取照准备（用户同时提到运行报告 + 答辩，或"全套""一条龙""取照准备"等）
- clarify     : 意图不明确，无法判断，需要追问

用户输入：{message}"""


class RouteDecision(BaseModel):
    """LLM 路由的结构化输出 Schema（label 合法性/置信度范围/长度由 Pydantic 约束）。"""
    label: str = Field(..., description="qa | safety_exam | opreport | interview | multi_agent | clarify")
    confidence: float = Field(default=0.0, ge=0.0, le=1.0, description="路由置信度 0~1")
    reason: str = Field(default="", max_length=300, description="一句话判断依据")


# Prompt 版本注册（改 prompt 内容必须升 version，见 prompt_registry 规则）
from backend.core.prompt_registry import register_prompt as _register_prompt  # noqa: E402

_register_prompt("router.intent", "1", _ROUTE_PROMPT_STRUCTURED)

# label → AgentType 映射（multi_agent / clarify 用 QA 占位）
_LABEL_TO_AGENT: dict[str, AgentType] = {
    "qa":          AgentType.QA,
    "safety_exam":        AgentType.SAFETY_EXAM,
    "opreport":      AgentType.OPREPORT,
    "interview":   AgentType.INTERVIEW,
    "multi_agent": AgentType.QA,   # pipeline 入口，以 QA 作占位
    "clarify":     AgentType.QA,
}

# label → ExecutionMode 映射
_LABEL_TO_MODE: dict[str, ExecutionMode] = {
    "qa":          ExecutionMode.SINGLE,
    "safety_exam":        ExecutionMode.SINGLE,
    "opreport":      ExecutionMode.SINGLE,
    "interview":   ExecutionMode.SINGLE,
    "multi_agent": ExecutionMode.PIPELINE,
    "clarify":     ExecutionMode.CLARIFY,
}

_VALID_LABELS = frozenset(_LABEL_TO_AGENT.keys())    # 合法 label 集合（校验 LLM 输出用）


@dataclass
class _RouteResult:
    """LLM 路由结果，对齐前端展示需要的字段。"""
    label:          str            # "qa"|"safety_exam"|"opreport"|"interview"|"multi_agent"|"clarify"
    agent_type:     AgentType      # 由 label 映射
    execution_mode: ExecutionMode  # 由 label 映射
    confidence:     float          # LLM 返回的路由置信度 [0,1]（低置信度会转 clarify）
    reason:         str            # 一句话判断依据


def _resolve_route_decision(label: str, confidence: float, reason: str) -> _RouteResult:
    """把 LLM 原始返回套上路由策略（枚举校验 / 置信度 clamp / 低置信度转 clarify）。"""
    threshold = 0.6
    try:
        from backend.config import get_settings
        threshold = float(getattr(get_settings(), "router_confidence_threshold", 0.6))
    except Exception:
        pass
    label, conf, reason = resolve_route_policy(label, confidence, reason, threshold=threshold)
    return _RouteResult(
        label=label,
        agent_type=_LABEL_TO_AGENT[label],
        execution_mode=_LABEL_TO_MODE[label],
        confidence=conf,
        reason=reason,
    )


async def _llm_route(message: str) -> _RouteResult:
    """
    调用 LLM 对用户输入做跨 Agent 路由判断。

    优先走结构化输出（function calling → RouteDecision：label + confidence + reason）；
    网关不支持 structured output 时退回「提示词 JSON + json.loads」；
    调用/解析失败降级返回 qa 路由，不阻断 SSE 流。

    路由策略（route_policy）：非法 label 回退 qa；低置信度（< 阈值）且非 clarify → 转 clarify 追问。
    指标：nuke_router_decisions_total{label,result}。
    """
    from backend.core.observability import ROUTER_DECISIONS_TOTAL
    from backend.core.prompt_registry import bind_prompt_to_trace

    label, confidence, reason = "qa", 0.0, "路由判断异常，默认转入规程问答"
    try:
        from backend.core.guardrails import wrap_untrusted
        safe_message = wrap_untrusted(message, source="user_message", max_chars=2000)
        try:
            bind_prompt_to_trace("router.intent")
            structured_llm = get_structured_llm("intent", RouteDecision)
            decision: RouteDecision = await structured_llm.ainvoke([
                HumanMessage(content=_ROUTE_PROMPT_STRUCTURED.format(message=safe_message))
            ])
            label, confidence, reason = decision.label, decision.confidence, (decision.reason or "LLM 路由判断")
        except Exception as e_structured:
            # 兼容不支持 function calling 的 OpenAI 兼容网关：退回「提示词 JSON + json.loads」
            logger.warning("unified_chat.llm_route_structured_failed_fallback_json", error=str(e_structured))
            llm = get_llm("intent", temperature=0)
            resp = await llm.ainvoke([
                HumanMessage(content=_ROUTE_PROMPT.format(message=safe_message))
            ])
            raw = resp.text.strip()
            parsed = json.loads(raw)
            label = parsed.get("label", "qa")
            confidence = parsed.get("confidence", 0.6)
            reason = parsed.get("reason", "LLM 路由判断")

        result = _resolve_route_decision(label, confidence, reason)
        ROUTER_DECISIONS_TOTAL.inc({
            "label": result.label,
            "result": "clarify" if result.label == "clarify" else "routed",
        })
        logger.info(
            "unified_chat.llm_route_result",
            label=result.label, confidence=round(result.confidence, 3), reason=result.reason,
        )
        return result
    except Exception as e:                            # 调用/解析失败 → 降级 qa，不阻断流
        logger.warning("unified_chat.llm_route_failed", error=str(e), fallback="qa")
        ROUTER_DECISIONS_TOTAL.inc({"label": "qa", "result": "fallback_error"})
        return _RouteResult(
            label="qa",
            agent_type=AgentType.QA,
            execution_mode=ExecutionMode.SINGLE,
            confidence=0.0,
            reason="路由判断异常，默认转入规程问答",
        )

class UnifiedChatRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128, description="会话 ID")
    message:    str = Field(..., min_length=1, max_length=2000, description="用户输入")  # 非空、限长


def _sse(data: dict) -> dict:
    """把 dict 包成 sse_starlette 要的格式：{"data": "<JSON字符串>"}。ensure_ascii=False 保留中文。"""
    return {"data": json.dumps(data, ensure_ascii=False)}

@router.post("/stream")
async def unified_chat_stream(
    req: UnifiedChatRequest,                          # 请求体：session_id + message
    current_user: dict = Depends(get_current_user),   # 认证依赖（3.6）
):
    """
    统一 AI 助手流式接口（SSE）。

    请求：{session_id, message}
    响应：text/event-stream，事件序列随路由结果不同而不同

    流程：
        1. 规则前置拦截（五类社交/元场景，零 Token 直接返回）
        2. LLM 路由判断（_llm_route，DeepSeek 直接分类，无本地模型）
        3. 推送 routing_decision 事件（前端显示路由卡片）
        4a. qa 路由      → 流式执行 QA Agent
        4b. safety_exam/opreport/interview → 推送 guidance 引导跳转
        4c. multi_agent  → 推送取照全链路 pipeline 计划
        4d. clarify      → 推送追问提示
    """

    async def event_generator():                      # 异步生成器：逐个 yield SSE 事件
        # ── Step -1：用户级令牌桶限流（Redis 可用则多实例共享，否则本地）──────
        from backend.core.distributed import check_rate_limit
        allowed, retry_after = await check_rate_limit(f"chat:{current_user['user_id']}")
        if not allowed:
            yield _sse({
                "type": "error",
                "message": f"请求过于频繁，请 {max(1, int(retry_after))} 秒后再试",
            })
            yield _sse({"type": "done"})
            return

        # ── 成本闸门：租户今日 token 预算 ──────────────────────────
        from backend.core.cost_guard import get_token_budget
        budget_ok, _ = get_token_budget().check(current_user.get("tenant_id", "tenant_default"))
        if not budget_ok:
            yield _sse({"type": "error", "message": "今日 AI 调用额度已用完，请明日再试或联系管理员"})
            yield _sse({"type": "done"})
            return

        # ── Prompt 注入护栏（入口拦截：越狱 / 套取系统提示词 / 伪造分隔符）──
        from backend.core.guardrails import guard_input
        _guard = guard_input(req.message)
        if not _guard.allowed:
            logger.warning("guardrail.blocked", category=_guard.category,
                           user_id=current_user.get("user_id", ""))
            yield _sse({"type": "token", "content": _guard.safe_reply})
            yield _sse({"type": "done"})
            return

        # ── Step 0：规则前置拦截（零 Token，五类模板回复）──────────
        pre_reply = _pre_filter(req.message)          # 命中则返回模板字符串，否则 None
        if pre_reply is not None:
            yield _sse({"type": "token", "content": pre_reply})  # 模板内容当作一个 token 事件推出
            yield _sse({"type": "done"})              # 直接结束
            return                                    # 不再走路由（省 LLM）

        # ── Step 1：LLM 路由判断（纳入租户上下文 + 预算预扣，token 记到正确租户）──
        from backend.core.observability import (
            reset_current_agent,
            reset_current_tenant,
            set_current_agent,
            set_current_tenant,
        )
        from backend.core.cost_guard import get_token_budget
        tenant_id = current_user.get("tenant_id", "tenant_default")
        _budget = get_token_budget()
        _route_reserve = 800
        if not _budget.reserve(tenant_id, _route_reserve):
            yield _sse({"type": "error", "message": "今日 AI 调用额度已用完，请明日再试或联系管理员"})
            yield _sse({"type": "done"})
            return
        _agent_tok = set_current_agent("intent")
        _tenant_tok = set_current_tenant(tenant_id)
        try:
            decision = await _llm_route(req.message)  # 得到 _RouteResult（label/agent_type/mode/...）
        finally:
            reset_current_agent(_agent_tok)
            reset_current_tenant(_tenant_tok)
            _budget.release(tenant_id, _route_reserve)

        # ── Step 2：推送路由决策卡片（前端显示"已转接到 XX"）──────
        yield _sse({
            "type":           "routing_decision",
            "agent_type":     decision.agent_type.value,
            "agent_display":  _AGENT_DISPLAY.get(decision.agent_type, ""),  # 中文名
            "confidence":     round(decision.confidence, 4),
            "reason":         decision.reason,
            "execution_mode": decision.execution_mode.value,
        })

        # ── Step 3：按路由结果分发处理 ──────────────────────
        label = decision.label                        # 用 label 决定走哪条分支

        # ── 3a：qa → 流式执行 QA Agent ──────────────────────
        if label == "qa":
            async for event in _stream_qa_agent(req, current_user):  # 把 QA 的流式事件透传出去
                yield event

        # ── 3b：safety_exam / opreport / interview → 引导跳转 ────────
        elif label in ("safety_exam", "opreport", "interview"):
            guidance = _GUIDANCE.get(decision.agent_type, {})    # 取对应引导文案
            yield _sse({
                "type":         "guidance",
                "message":      guidance.get("message", "请前往对应功能页面操作"),
                "action_label": guidance.get("action_label", ""),
                "action_url":   guidance.get("action_url", "/dashboard"),
            })

        # ── 3c：multi_agent → 取照全链路 Pipeline 计划 ──────
        elif label == "multi_agent":
            yield _sse({
                "type":     "pipeline_plan",
                "title":    "取照全链路",
                "intro":    "已为您规划「取照全链路」，建议按顺序完成以下两个步骤，"
                            "运行报告审查结果将作为执照答辩的参考依据。",
                "steps": [
                    {
                        "step":         1,
                        "agent_type":   "opreport",
                        "label":        "运行报告审查",
                        "desc":         "上传 PDF 运行报告，AI 从六个维度评分并给出带原文定位的改进建议",
                        "action_label": "开始运行报告审查",
                        "action_url":   "/opreport",
                        "tip":          "建议先完成此步骤，审查结果将作为答辩的参考依据",
                    },
                    {
                        "step":         2,
                        "agent_type":   "interview",
                        "label":        "执照答辩",
                        "desc":         "基于运行报告背景，进行基础理论 + 系统规程双轨考察，生成结构化雷达图报告",
                        "action_label": "开始执照答辩",
                        "action_url":   "/interview",
                        "tip":          "完成运行报告审查后进行效果更佳",
                    },
                ],
            })

        # ── 3d：clarify → 追问提示 ───────────────────────────
        else:
            yield _sse({
                "type":    "guidance",
                "message": "您的问题我还不太确定应该用哪个功能来帮您，能否描述得更具体一些？"
                           "例如：您是想咨询规程知识、提交安全月考、审查运行报告，还是进行执照答辩？",
                "action_label": "",
                "action_url":   "",
            })

        yield _sse({"type": "done"})                  # 所有分支最终都推一个 done 收尾

    return EventSourceResponse(event_generator())     # 用 SSE 响应包装生成器


async def _stream_qa_agent(req: UnifiedChatRequest, current_user: dict):
    """
    在统一入口中流式执行 QA Agent。

    不再直接读 graph：一律经 Orchestrator.stream_events() 进入
    （与 handle() 共用同一套治理：token 预算、并发闸门、trace、指标、contextvars）。

    读取：req.message / req.session_id、current_user
    yield：progress / token / meta / error 四类 SSE 事件
    """
    from backend.core.orchestrator import AgentRequest, get_orchestrator   # 懒加载取编排器单例

    orchestrator = get_orchestrator()
    agent_request = AgentRequest(
        operator_id=current_user["user_id"],
        tenant_id=current_user.get("tenant_id", "tenant_default"),
        session_id=req.session_id,
        agent_type=AgentType.QA,
        user_message=req.message,
        context={
            "course_id": None,
            "query_type": "PRECISE",          # QA 的查询类型（见第 5 章）
            "enable_web_search": False,        # 每轮重置：不继承上一轮请求的联网开关
            "web_search_results": [],          # 每轮重置：防上一轮 Web 结果串进本轮回答
        },
    )

    answer_mode = None
    confidence  = 0.0
    sources: list[str] = []                    # 引用来源
    final_answer = ""                          # 最终答案（含 verify / repair 后的版本）
    groundedness: dict = {}                    # 答案级引用一致性校验结果

    try:
        # stream_events 流式跑 QA 图（治理已由 Orchestrator 统一包裹），逐事件处理
        async for item in orchestrator.stream_events(agent_request):
            if item.get("type") == "governance_error":
                yield _sse({"type": "error", "message": item.get("content", "服务繁忙，请稍后重试")})
                return
            if item.get("type") == "fallback":
                # 流式重试耗尽后的统一降级文案（已按 Agent 区分）
                yield _sse({"type": "token", "content": item.get("content", "服务暂时不可用，请稍后再试。")})
                return

            event = item["event"]              # 原始 LangGraph 事件
            evt   = event["event"]             # 事件类型
            node  = event.get("metadata", {}).get("langgraph_node", "")  # 来自哪个节点

            # ① 节点开始且在进度表里 → 推 progress（"检索知识库..."等）
            if evt == "on_chain_start" and node in _PROGRESS_LABELS:
                yield _sse({"type": "progress", "stage": _PROGRESS_LABELS[node]})

            # ② 生成节点的 token 流 → 推 token（答案逐字）
            elif evt == "on_chat_model_stream" and node in _GENERATE_NODES:
                chunk = event["data"].get("chunk")
                if chunk and chunk.content:
                    yield _sse({"type": "token", "content": chunk.content})

            # ③ 生成节点结束 → 回填 answer_mode / sources / confidence（供最后 meta 用）
            elif evt == "on_chain_end" and node in _GENERATE_NODES:
                output = event["data"].get("output", {})
                if not isinstance(output, dict):
                    continue
                if output.get("answer"):
                    final_answer = output["answer"]
                # 仅在值非空时更新，防止后续 on_chain_end 覆盖已捕获的 "rag" 值
                if output.get("answer_mode"):
                    answer_mode = output["answer_mode"]
                if output.get("sources"):
                    sources = output["sources"]
                _so = output.get("structured_output") or {}
                confidence = _so.get("confidence", confidence)
                if _so.get("groundedness"):
                    groundedness = _so["groundedness"]

            # ④ 引用一致性校验结束 → 回填最终答案 / 降级后的 answer_mode / groundedness
            elif evt == "on_chain_end" and node == "verify_groundedness":
                output = event["data"].get("output", {})
                if not isinstance(output, dict):
                    continue
                if output.get("answer"):
                    final_answer = output["answer"]
                _so = output.get("structured_output") or {}
                if _so.get("answer_mode"):
                    answer_mode = _so["answer_mode"]
                if _so.get("sources") is not None:
                    sources = _so["sources"]
                if _so.get("groundedness"):
                    groundedness = _so["groundedness"]

    except Exception as e:                                   # QA 执行异常 → 推 error 并结束
        from backend.core.exceptions import MilvusConnectionError
        if isinstance(e, MilvusConnectionError):
            # 检索基础设施异常：明确提示降级，而不是伪装成「低置信度直答」
            logger.warning("unified_chat.qa_stream_milvus_unavailable", error=str(e))
            yield _sse({"type": "token", "content": "⚠️ 知识库检索暂时不可用，请稍后重试或直接联系考官提问。"})
            yield _sse({"type": "done"})
            return
        logger.error("unified_chat.qa_stream_error", error=str(e), exc_info=True)
        yield _sse({"type": "error", "message": "问答服务异常，请稍后重试"})
        return

    # ④ QA 答完 → 推 meta（答案模式 / 来源 / 置信度 / 最终答案 / 一致性校验），前端据此回填
    if answer_mode:
        meta_payload = {
            "type": "meta", "answer_mode": answer_mode,
            "confidence": confidence, "sources": sources,
        }
        if final_answer:
            meta_payload["answer"] = final_answer
        if groundedness:
            meta_payload["groundedness"] = groundedness
        yield _sse(meta_payload)


if __name__ == '__main__':
    print(_pre_filter(text="你好."))