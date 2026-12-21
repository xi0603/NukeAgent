# backend/agents/opreport/nodes.py

import asyncio
import json
import os

from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import text

from backend.agents.opreport.state import (
    OpReportState, OpReportStructured, DimensionScore, IssueList, OpReportSummary,
)
from backend.agents.opreport.prompts import (
    SYSTEM_PROMPT, EXTRACT_STRUCTURED_PROMPT, DIMENSION_REVIEW_PROMPTS,
    DIAGNOSE_ISSUES_PROMPT, GENERATE_SUMMARY_PROMPT, DIAGNOSE_THINK_PROMPT,
)
from backend.core.llm_factory import get_structured_llm, get_llm
from backend.core.logger import get_logger
from backend.core.guardrails import UNTRUSTED_NOTICE, wrap_untrusted
from backend.core.exceptions import FileParseError
from backend.dependencies import AsyncSessionLocal

logger = get_logger(__name__)


# ── 六维度定义（名称 / 权重 / 评分侧重）。权重之和 = 1.0 ──
SIX_DIMENSIONS = [
    {"key": "analysis_depth",          "name": "分析深度",   "weight": 0.30,
     "focus": "事件/工况变化是否做机理分析、因果链完整、量化运行参数支撑"},
    {"key": "procedure_compliance",    "name": "规程符合性", "weight": 0.25,
     "focus": "操作与记录是否符合运行规程/技术规格书/SIS/三道安全屏障"},
    {"key": "terminology",             "name": "术语规范性", "weight": 0.15,
     "focus": "核电专业术语准确、记录格式规范、无歧义、无主语省略"},
    {"key": "report_completeness",     "name": "报告完整性", "weight": 0.15,
     "focus": "交接班要素齐全、日志栏目完整、重要信息置前"},
    {"key": "parameter_quantification","name": "参数量化",   "weight": 0.10,
     "focus": "运行参数、仪表读数、阈值、时间点是否量化"},
    {"key": "record_consistency",      "name": "记录一致性", "weight": 0.05,
     "focus": "参数记录与时间线一致、无前后矛盾、与实际运行工况吻合"},
]


# ── 节点①②：本地模式空跑（保留以对齐结构 / 预留对象存储扩展点）──
async def upload_to_minio_node(state: OpReportState) -> dict:
    """文件已在本地，无需上传对象存储，直接跳过。"""
    logger.info("upload_to_minio.skip", review_id=state["review_id"], reason="local_mode")
    return {}


async def download_pdf_node(state: OpReportState) -> dict:
    """文件已在 pdf_local_path，无需下载，直接跳过。"""
    logger.info("download_pdf.skip", review_id=state["review_id"], reason="local_file_exists")
    return {}


# ── 节点③：extract_text —— PDF 文本提取（双栏处理 + 线程池）──
def _sync_extract_text(pdf_path: str) -> dict:
    """同步 PDF 文本提取（线程池中运行），处理双栏布局。"""
    import fitz                                       # PyMuPDF
    from backend.config import get_settings
    max_pages = int(getattr(get_settings(), "opreport_max_pages", 50) or 50)
    doc = fitz.open(pdf_path)
    total_pages = len(doc)
    page_count = min(total_pages, max_pages)
    if total_pages > max_pages:
        logger.warning("extract_text.page_limit", total_pages=total_pages, max_pages=max_pages)
    all_text_parts = []

    for page_idx, page in enumerate(doc):
        if page_idx >= max_pages:                     # 超长 PDF 截断页数，防止解析拖垮服务
            break
        blocks = page.get_text("blocks")              # 每块 (x0,y0,x1,y1,text,no,type)
        text_blocks = [b for b in blocks if b[6] == 0]   # type==0 文字块
        if not text_blocks:
            continue
        page_width = page.rect.width
        midpoint   = page_width / 2
        left_blocks  = [b for b in text_blocks if b[0] < midpoint - 20]
        right_blocks = [b for b in text_blocks if b[0] >= midpoint - 20]
        is_two_column = (
            len(left_blocks) >= 2 and len(right_blocks) >= 2
            and len(right_blocks) / max(len(text_blocks), 1) > 0.3
        )
        if is_two_column:                             # 双栏：左栏读完读右栏
            left_sorted  = sorted(left_blocks,  key=lambda b: b[1])
            right_sorted = sorted(right_blocks, key=lambda b: b[1])
            page_text = (
                "\n".join(b[4].strip() for b in left_sorted  if b[4].strip())
                + "\n"
                + "\n".join(b[4].strip() for b in right_sorted if b[4].strip())
            )
        else:                                         # 单栏：按 y 从上到下
            sorted_blocks = sorted(text_blocks, key=lambda b: b[1])
            page_text = "\n".join(b[4].strip() for b in sorted_blocks if b[4].strip())
        all_text_parts.append(page_text)

    doc.close()
    raw_text = "\n\n---PAGE BREAK---\n\n".join(all_text_parts)
    return {"raw_text": raw_text, "page_count": page_count}


async def extract_text_node(state: OpReportState) -> dict:
    """异步节点：线程池跑同步解析，避免阻塞事件循环。"""
    pdf_path = state["pdf_local_path"]
    try:
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, _sync_extract_text, pdf_path)
        raw_text, page_count = result["raw_text"], result["page_count"]
        if len(raw_text.strip()) < 200:
            # 疑似扫描件/图片 PDF：不能带病继续给出「看起来正常」的评分 → 直接失败
            raise FileParseError(
                f"PDF 文本内容过少（{len(raw_text.strip())} 字，疑似扫描件或图片 PDF），暂不支持 OCR，请上传可复制文本的 PDF",
                agent_type="opreport",
            )
        logger.info("extract_text.done", page_count=page_count, text_length=len(raw_text))
        return {"raw_text": raw_text, "page_count": page_count}
    except Exception as e:
        logger.error("extract_text.failed", error=str(e))
        raise


# # ── 节点④：extract_structured —— LLM 结构化提取 ──
# async def extract_structured_node(state: OpReportState) -> dict:
#     """用 LLM Function Calling 把文本提取成结构化运行报告。"""
#     raw_text = state["raw_text"]
#     text_for_llm = raw_text[:4000] if len(raw_text) > 4000 else raw_text   # 超长截断
#     prompt = EXTRACT_STRUCTURED_PROMPT.format(opreport_text=text_for_llm)
#     structured_llm = get_structured_llm("opreport", OpReportStructured)
#     structured_dict = None
#     for attempt in range(2):                           # 结构化输出偶发返回 None → 判空+重试
#         try:
#             result = await structured_llm.ainvoke([
#                 SystemMessage(content=SYSTEM_PROMPT),
#                 HumanMessage(content=prompt),
#             ])
#             if result is None:
#                 raise ValueError("structured output returned None")
#             structured_dict = result.model_dump()
#             break
#         except Exception as e:
#             if attempt == 0:
#                 logger.warning("extract_structured.retry", error=str(e))
#                 await asyncio.sleep(1)
#             else:
#                 logger.warning("extract_structured.failed", error=str(e))
#     if structured_dict is None:
#         structured_dict = OpReportStructured(operator_name="未能提取").model_dump()   # 降级空结构
#     logger.info("extract_structured.done",
#                 name=structured_dict.get("operator_name", ""),
#                 events_count=len(structured_dict.get("events", [])))
#     return {"structured": structured_dict}


# ── 节点④：extract_structured —— LLM 通过提示词结构化提取 ──
def _clip_report_text(raw_text: str) -> str:
    """按配置截取送进 LLM 的报告原文（默认 12000 字，避免只看前 4000 字丢掉尾部事件）。"""
    try:
        from backend.config import get_settings
        limit = int(getattr(get_settings(), "opreport_max_chars", 12000) or 12000)
    except Exception:
        limit = 12000
    return raw_text[:limit]


async def extract_structured_node(state: OpReportState) -> dict:
    """用 JSON mode 把文本提取成结构化运行报告，比 Function Calling 更稳定。"""
    raw_text = state["raw_text"]
    text_for_llm = _clip_report_text(raw_text)

    prompt = EXTRACT_STRUCTURED_PROMPT.format(
        opreport_text=wrap_untrusted(text_for_llm, source="uploaded_pdf", max_chars=len(text_for_llm) or 1)
    )
    llm = get_llm("opreport", temperature=0)
    system_content = SYSTEM_PROMPT + "\n\n" + UNTRUSTED_NOTICE

    structured_dict = None
    last_error = None

    for attempt in range(2):
        try:
            response = await llm.ainvoke([
                SystemMessage(content=system_content),
                HumanMessage(content=prompt),
            ])

            # 取出文本内容
            content = (
                response.content
                if hasattr(response, "content")
                else str(response)
            ).strip()

            # 记录原始返回，方便排查
            logger.debug("extract_structured.raw_response",
                         attempt=attempt, content_preview=content[:200])

            # 清理 markdown 代码块（```json ... ```）
            if "```" in content:
                blocks = content.split("```")
                # 取第一个代码块内容
                for block in blocks[1::2]:
                    block = block.strip()
                    if block.startswith("json"):
                        block = block[4:].strip()
                    content = block
                    break

            raw_dict = json.loads(content)
            # Pydantic 验证 + 补全缺失字段
            structured_dict = OpReportStructured(**raw_dict).model_dump()
            break

        except json.JSONDecodeError as e:
            last_error = f"JSON parse failed: {e} | raw={content[:300]}"
            logger.warning("extract_structured.json_error", attempt=attempt, error=last_error)
            if attempt == 0:
                await asyncio.sleep(1)

        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            logger.warning("extract_structured.error", attempt=attempt, error=last_error)
            if attempt == 0:
                await asyncio.sleep(1)

    if structured_dict is None:
        logger.warning("extract_structured.fallback", last_error=last_error)
        structured_dict = OpReportStructured(operator_name="未能提取").model_dump()

    logger.info("extract_structured.done",
                operator_name=structured_dict.get("operator_name", ""),
                events_count=len(structured_dict.get("events", [])))
    return {"structured": structured_dict}



# ── 节点⑤：run_six_dimensions —— 六维度并行评审 ──
async def run_six_dimensions_node(state: OpReportState) -> dict:
    """六维度并行评审：asyncio.gather 同时评，算加权综合分。"""
    raw_text   = state["raw_text"]
    structured = state.get("structured") or {}
    structured_summary = _build_structured_summary(structured)

    async def review_one_dimension(dim: dict) -> dict:
        prompt_template = DIMENSION_REVIEW_PROMPTS.get(dim["key"], "")
        if not prompt_template:
            return _empty_dimension_score(dim)
        _review_text = _clip_report_text(raw_text)
        prompt = prompt_template.format(
            opreport_text=wrap_untrusted(_review_text, source="uploaded_pdf", max_chars=len(_review_text) or 1),
            structured_summary=structured_summary, focus=dim["focus"],
        )
        for attempt in range(2):                      # 最多 2 次尝试
            try:
                structured_llm = get_structured_llm("opreport", DimensionScore)
                result: DimensionScore = await structured_llm.ainvoke([
                    SystemMessage(content=SYSTEM_PROMPT + "\n\n" + UNTRUSTED_NOTICE),
                    HumanMessage(content=prompt),
                ])
                d = result.model_dump()
                d["dimension"], d["weight"], d["key"] = dim["name"], dim["weight"], dim["key"]
                return d
            except Exception as e:
                if attempt == 0:
                    logger.warning("six_dimensions.dimension_retry", dimension=dim["name"], error=str(e))
                    await asyncio.sleep(1)
                else:
                    logger.warning("six_dimensions.dimension_failed", dimension=dim["name"], error=str(e))
                    return _empty_dimension_score(dim)

    tasks = [review_one_dimension(dim) for dim in SIX_DIMENSIONS]
    dimension_scores = await asyncio.gather(*tasks)              # 并行
    # 只对「成功产出评分」的维度加权（失败维度 weight 不计入并重新归一化），
    # 避免把系统评审失败伪装成一个 50 分混进总分。
    valid_dims = [d for d in dimension_scores if not d.get("failed")]
    total_weight = sum(d["weight"] for d in valid_dims)
    weighted_score = (
        sum(d["score"] * d["weight"] for d in valid_dims) / total_weight
        if total_weight > 0 else 0.0
    )
    logger.info("six_dimensions.done", weighted_score=round(weighted_score, 2),
                failed_dimensions=[d["key"] for d in dimension_scores if d.get("failed")],
                scores={d["key"]: d["score"] for d in dimension_scores})
    return {"dimension_scores": list(dimension_scores), "weighted_score": round(weighted_score, 2)}


def _build_structured_summary(structured: dict) -> str:
    """把结构化数据浓缩成几行摘要，供评审使用（省 token）。"""
    lines = []
    if structured.get("operator_name"):
        lines.append(f"运行人员：{structured['operator_name']}")
    if structured.get("shift_post"):
        lines.append(f"值班岗位：{structured['shift_post']}")
    if structured.get("licenses"):
        lic = structured["licenses"][0]
        lines.append(f"执照/授权：{lic.get('license_type','')} {lic.get('scope','')}")
    if structured.get("authorizations"):
        lines.append(f"授权：{', '.join(structured['authorizations'][:10])}")
    if structured.get("events"):
        event_names = [e.get("event_name", "") for e in structured["events"]]
        lines.append(f"事件数量：{len(structured['events'])} 条（{', '.join(event_names[:3])}）")
    if structured.get("shift_records"):
        lines.append(f"值班记录：{len(structured['shift_records'])} 段")
    return "\n".join(lines) if lines else "（结构化提取失败，请基于原文评审）"


def _empty_dimension_score(dim: dict) -> dict:
    """维度评审失败时的显式失败标记（不伪造分数；weighted_score 会剔除该维度并重新归一化）。"""
    return {"key": dim["key"], "dimension": dim["name"], "score": 0, "weight": dim["weight"],
            "issues": ["该维度评审失败，未产出评分，需人工复核"], "suggestions": [], "failed": True}


# ── 节点⑥：diagnose_issues —— 逐条问题诊断 ──
async def diagnose_issues_node(state: OpReportState) -> dict:
    """汇总维度问题 → Think 前置推理 → 结构化生成问题清单 → 按优先级排序。"""
    dimension_scores = state.get("dimension_scores", [])
    raw_text         = state["raw_text"]
    structured       = state.get("structured") or {}

    all_raw_issues = []
    for dim in dimension_scores:
        for issue_text in dim.get("issues", []):
            all_raw_issues.append(f"[{dim['dimension']}] {issue_text}")
    raw_issues_text = "\n".join(f"- {i}" for i in all_raw_issues) or "（暂无）"

    reasoning_trace = ""                              # Think 前置推理（可失败）
    try:
        dimension_scores_summary = "\n".join(
            f"- {d['dimension']}：{'评审失败（无评分）' if d.get('failed') else str(d['score']) + '分'}"
            f" — 问题：{', '.join(d.get('issues', [])[:2])}"
            for d in dimension_scores
        )
        think_prompt = DIAGNOSE_THINK_PROMPT.format(
            dimension_scores_summary=dimension_scores_summary, raw_issues=raw_issues_text)
        think_llm = get_llm("opreport", temperature=0)
        think_resp = await think_llm.ainvoke([HumanMessage(content=think_prompt)])
        reasoning_trace = (
            think_resp.text if hasattr(think_resp, "text") and not callable(think_resp.text)
            else str(think_resp.content)
        ).strip()
    except Exception as e:
        logger.warning("diagnose_think.failed", error=str(e))

    think_context = f"\n\n【诊断前宏观分析】\n{reasoning_trace}" if reasoning_trace else ""

    _diag_text = _clip_report_text(raw_text)
    prompt = DIAGNOSE_ISSUES_PROMPT.format(
        opreport_text=wrap_untrusted(_diag_text, source="uploaded_pdf", max_chars=len(_diag_text) or 1),
        structured_summary=_build_structured_summary(structured),
        raw_issues=raw_issues_text,
    ) + think_context

    try:
        structured_llm = get_structured_llm("opreport", IssueList)
        result: IssueList = await structured_llm.ainvoke([
            SystemMessage(content=SYSTEM_PROMPT + "\n\n" + UNTRUSTED_NOTICE),
            HumanMessage(content=prompt)])
        issues = [item.model_dump() for item in result.items]
    except Exception as e:
        logger.warning("diagnose_issues.failed", error=str(e))
        issues = [                                    # 降级：用维度问题，统一 medium
            {"priority": "medium", "dimension": dim["dimension"], "description": issue,
             "location": "报告全文", "suggestion": "请参考评审建议修改"}
            for dim in dimension_scores for issue in dim.get("issues", [])
        ]

    priority_order = {"high": 0, "medium": 1, "low": 2}          # 按优先级排序
    issues.sort(key=lambda x: priority_order.get(x.get("priority", "low"), 2))
    logger.info("diagnose_issues.done", total=len(issues),
                high=sum(1 for i in issues if i.get("priority") == "high"))
    return {"issues": issues}


# ── 节点⑦：generate_summary —— 整体评价 ──
async def generate_summary_node(state: OpReportState) -> dict:
    """综合结构化信息、评分、问题，生成面向运行人员的整体评价。"""
    structured       = state.get("structured") or {}
    dimension_scores = state.get("dimension_scores", [])
    issues           = state.get("issues", [])
    weighted_score   = state.get("weighted_score", 0.0)

    high_issues = [i["description"] for i in issues if i.get("priority") == "high"][:5]
    high_issues_text = "\n".join(f"- {i}" for i in high_issues) or "（无高优先级问题）"
    scores_text = "\n".join(
        f"- {d['dimension']}：{'评审失败（未计入总分）' if d.get('failed') else str(d['score']) + '分'}"
        f"（权重{int(d['weight'] * 100)}%）"
        for d in dimension_scores)

    prompt = GENERATE_SUMMARY_PROMPT.format(
        structured_summary=_build_structured_summary(structured),
        scores_summary=scores_text, weighted_score=round(weighted_score, 1),
        high_issues=high_issues_text, shift_post=structured.get("shift_post", "主控操纵员"),
    )
    structured_llm = get_structured_llm("opreport", OpReportSummary)
    summary_dict = None
    for attempt in range(2):                           # 结构化输出偶发返回 None → 判空+重试
        try:
            result = await structured_llm.ainvoke([
                SystemMessage(content=SYSTEM_PROMPT), HumanMessage(content=prompt)])
            if result is None:
                raise ValueError("structured output returned None")
            summary_dict = result.model_dump()
            break
        except Exception as e:
            if attempt == 0:
                logger.warning("generate_summary.retry", error=str(e))
                await asyncio.sleep(1)
            else:
                logger.warning("generate_summary.failed", error=str(e))
    if summary_dict is None:
        summary_dict = {                              # 降级默认评价
            "highlights": ["运行报告内容已完整提交"],
            "core_improvements": high_issues[:2] if high_issues else ["请参考各维度建议修改"],
            "overall_comment": f"综合评分 {round(weighted_score, 1)} 分，请参考各维度详细反馈。",
            "fit_assessment": "值班岗位胜任度评估暂不可用",
        }
    logger.info("generate_summary.done", highlights_count=len(summary_dict.get("highlights", [])))
    return {"summary": summary_dict}


# ── 节点⑧：save_results —— 持久化结果 ──
async def save_results_node(state: OpReportState) -> dict:
    """把完整结果写入 opreport_reviews（JSONB 字段），清理临时文件。"""
    review_id = state["review_id"]

    # 留一份完整结果给上层（API 可直接用）
    structured_output = {
        "review_id": review_id, "operator_id": state["operator_id"],
        "structured": state.get("structured"),
        "weighted_score": state.get("weighted_score", 0),
        "dimension_scores": state.get("dimension_scores", []),
        "issues": state.get("issues", []),
        "summary": state.get("summary"),
    }

    async with AsyncSessionLocal() as session:        # 用统一的 SQLAlchemy 异步会话
        try:
            await session.execute(
                text("""
                    UPDATE opreport_reviews
                    SET structured_data = CAST(:structured_data AS JSONB),
                        scores          = CAST(:scores AS JSONB),
                        issues          = CAST(:issues AS JSONB),
                        summary         = CAST(:summary AS JSONB),
                        status          = 'done',
                        updated_at      = NOW()
                    WHERE id = :review_id
                """),
                {
                    # JSONB 列：先 json.dumps 转 JSON 字符串；ensure_ascii=False 保留中文原文
                    "structured_data": json.dumps(state.get("structured"), ensure_ascii=False),
                    "scores": json.dumps(
                        {"dimension_scores": state.get("dimension_scores", []),
                         "weighted_score": state.get("weighted_score", 0)},
                        ensure_ascii=False),
                    "issues":  json.dumps(state.get("issues", []), ensure_ascii=False),
                    "summary": json.dumps(state.get("summary"), ensure_ascii=False),
                    "review_id": review_id,
                },
            )
            await session.commit()
            logger.info("save_results.db_written", review_id=review_id)
        except Exception as e:
            await session.rollback()
            logger.error("save_results.db_failed", error=str(e))
            raise

    # 清理本地临时 PDF
    local_path = state.get("pdf_local_path", "")
    if local_path and os.path.exists(local_path):
        os.remove(local_path)
        logger.info("save_results.tmp_cleaned", path=local_path)

    return {"fallback_used": False, "structured_output": structured_output}


# ── 模块自测：实测 PDF 文本提取（离线；其余节点测试见各节）──
if __name__ == "__main__":
    import json
    async def main():
        with open("tests/fixtures/opreport_sample.json") as f:
            state = json.load(f)
        result5 = await generate_summary_node(state)
        state.update(result5)
        with open("tests/fixtures/opreport_sample.json", "w") as f:
            f.write(json.dumps(state, indent=4, ensure_ascii=False))
    asyncio.run(main())
    import asyncio, uuid
    from sqlalchemy import text
    from backend.dependencies import AsyncSessionLocal

    rid = str(uuid.uuid4())

    async def main():
        async with AsyncSessionLocal() as s:        # 先插一条 processing 记录
            sid = (await s.execute(text("SELECT id FROM users WHERE username='operator01'"))).scalar()
            await s.execute(text("""INSERT INTO opreport_reviews (id,tenant_id,operator_id,pdf_minio_path,status)
                VALUES (:id,'tenant_default',:sid,'opreports/x.pdf','processing')"""), {"id": rid, "sid": sid})
            await s.commit()
        with open("tests/fixtures/opreport_sample.json") as f:
            state = json.load(f)

        dict1 = {"review_id": rid, "operator_id": str(sid)}
        state.update(dict1)
        await save_results_node(state)

        async with AsyncSessionLocal() as s:  # 查回验证（用 JSONB 操作符）
            row = (await s.execute(text("""
                                        SELECT status,
                                               (scores ->>'weighted_score') AS ws,
                                               (structured_data ->>'operator_name')  AS nm,
                                               jsonb_array_length(issues)   AS cnt
                                        FROM opreport_reviews
                                        WHERE id = :id"""), {"id": rid})).mappings().fetchone()
            print("status:", row["status"], "| 加权分:", row["ws"], "| 运行人员:", row["nm"], "| 问题数:", row["cnt"])

    asyncio.run(main())