# backend/agents/opreport/prompts.py

# 系统提示：定义 LLM 的「人设」，作为 SystemMessage 放在每次对话最前
SYSTEM_PROMPT = """你是一位经验丰富的核电运行安全领域资深评审专家（考官/培训工程师），专门为核电厂运行人员审查值班报告、运行日志和异常事件报告。
你的评审严格、客观、可操作，不给出模糊的夸奖，只给出具体的问题定位与符合核电运行规范的改进建议。"""


# ──────────────────────────────────────────────────────────────
# 结构化提取   占位符：{opreport_text}   用于：extract_structured 节点
# ──────────────────────────────────────────────────────────────
EXTRACT_STRUCTURED_PROMPT = """请从以下运行报告文本中提取结构化信息。

【报告原文】
{opreport_text}

【提取要求】
- 完整保留事件/操作描述的原始文字，不要改写或压缩
- 涉及系统/设备每项单独一个（如 RCP、RRA、SIS、ASG，不合并）
- 时间格式统一为 "YYYY.MM.DD - YYYY.MM.DD" 或 "YYYY.MM - 至今"
- 无法提取的字段填空字符串 ""，不要填"未知"或"无"
- quantified 只提取含数字的句子（如"压力 15.5MPa"、"温度 292℃"、"3 秒内触发"）

【输出格式】
只返回 JSON，不要有任何解释、前缀、markdown 代码块。

{{
  "operator_name": "运行人员姓名",
  "employee_no": "工号",
  "shift_group": "班组/值",
  "shift_post": "值班岗位，如主控操纵员/现场操作员",
  "licenses": [
    {{
      "license_type": "执照/授权类型，如 RO 操纵员执照",
      "scope": "授权范围",
      "level": "等级",
      "validity": "有效期"
    }}
  ],
  "authorizations_raw": "授权栏原始文本",
  "authorizations": ["授权1", "授权2"],
  "events": [
    {{
      "event_name": "事件/操作名称",
      "role": "担任角色，如主控操纵员/现场操作员",
      "time": "事件时间",
      "systems": ["涉及系统1", "涉及系统2"],
      "description": "事件描述原文",
      "quantified": ["含数字的运行参数句子"]
    }}
  ],
  "shift_records": [
    {{
      "shift": "班次/值",
      "post": "岗位",
      "duration": "值班时间",
      "systems": [],
      "description": "运行内容原文"
    }}
  ],
  "certifications": [],
  "report_summary": "报告/值班摘要原文"
}}"""


# ──────────────────────────────────────────────────────────────
# 六维度评审   占位符：{focus} {structured_summary} {opreport_text}
# 用于：run_six_dimensions 节点（按维度键取对应提示）
# ──────────────────────────────────────────────────────────────
DIMENSION_REVIEW_PROMPTS = {

    "analysis_depth": """请评审以下运行报告在【分析深度】维度的表现。

【评审重点】{focus}

【结构化摘要】
{structured_summary}

【报告原文（前3000字）】
{opreport_text}

评分标准（0-100分）：
- 90-100：每个异常事件/工况变化均有明确的机理分析、量化运行参数支撑和完整因果链
- 70-89： 大部分事件有分析，量化参数基本完整，因果链清晰
- 50-69： 事件描述偏泛，缺少量化参数或机理分析，因果逻辑不完整
- 30-49： 事件记录流水账，看不出分析深度
- 0-29：  事件描述极度简陋或与运行工况完全脱节""",

    "procedure_compliance": """请评审以下运行报告在【规程符合性】维度的表现。

【评审重点】{focus}

【结构化摘要】
{structured_summary}

【报告原文（前3000字）】
{opreport_text}

评分标准（0-100分）：
- 90-100：操作与记录完全符合运行规程/技术规格书（SOP/TS）要求，安全相关系统（SIS）与三道安全屏障动作描述准确
- 70-89： 主要操作符合规程，个别记录未明确引用规程条款
- 50-69： 部分操作与规程要求不符或记录未体现规程依据
- 30-49： 多处违反运行规程/技术规格书要求
- 0-29：  记录与规程严重背离，存在安全隐患""",

    "terminology": """请评审以下运行报告在【术语规范性】维度的表现。

【评审重点】{focus}

【结构化摘要】
{structured_summary}

【报告原文（前3000字）】
{opreport_text}

评分标准（0-100分）：
- 90-100：核电专业术语准确，记录格式规范，无歧义，无主语省略
- 70-89： 大部分术语准确，偶有不规范表述但不影响理解
- 50-69： 部分术语使用错误或有明显歧义
- 30-49： 大量术语不规范，影响记录准确性
- 0-29：  术语混乱，难以理解""",

    "report_completeness": """请评审以下运行报告在【报告完整性】维度的表现。

【评审重点】{focus}

【结构化摘要】
{structured_summary}

【报告原文（前3000字）】
{opreport_text}

评分标准（0-100分）：
- 90-100：交接班要素齐全，日志栏目完整，重要信息置前，信息密度合理
- 70-89： 要素基本齐全，略有栏目遗漏
- 50-69： 栏目顺序不合理或有重要栏目缺失
- 30-49： 结构混乱，重要信息被埋没
- 0-29：  无清晰结构，关键要素严重缺失""",

    "parameter_quantification": """请评审以下运行报告在【参数量化】维度的表现。

【评审重点】{focus}

【结构化摘要】
{structured_summary}

【报告原文（前3000字）】
{opreport_text}

评分标准（0-100分）：
- 90-100：绝大多数事件/操作记录有具体运行参数、仪表读数、阈值和时间点（如压力 15.5MPa、温度 292℃）
- 70-89： 部分有量化数据，覆盖主要事件
- 50-69： 少量量化数据，大部分描述为定性表述
- 30-49： 几乎无量化数据
- 0-29：  完全无量化数据""",

    "record_consistency": """请评审以下运行报告在【记录一致性】维度的表现。

【评审重点】{focus}

【结构化摘要】
{structured_summary}

【报告原文（前3000字）】
{opreport_text}

评分标准（0-100分），依据参数记录与时间线的内在一致性打分：
- 90-100：参数记录与时间线完全一致，无前后矛盾，与实际运行工况吻合
- 70-89： 整体一致，个别参数记录略显笼统
- 50-69： 部分参数记录前后矛盾，或时间线衔接不清晰
- 30-49： 多处参数记录与实际工况不符，职责描述模糊
- 0-29：  记录严重自相矛盾，无法评估实际运行情况""",
}


# ──────────────────────────────────────────────────────────────
# 问题诊断   占位符：{structured_summary} {opreport_text} {raw_issues}
# 用于：diagnose_issues 节点
# ──────────────────────────────────────────────────────────────
DIAGNOSE_ISSUES_PROMPT = """请基于以下信息，生成运行报告的逐条问题诊断清单。

【结构化摘要】
{structured_summary}

【报告原文（前3000字）】
{opreport_text}

【各维度已发现问题（参考，可扩充）】
{raw_issues}

输出要求：
1. 每条问题必须定位到报告的具体位置（如"事件记录-主泵跳闸-第2句"）
2. 优先级判断标准：
   - high：严重影响报告质量或存在安全隐患，如：缺少量化参数/事件描述空洞/关键规程条款缺失/记录矛盾
   - medium：影响报告规范性，如：术语不规范/栏目顺序不清
   - low：锦上添花，如：证书未列出/格式细节
3. 建议必须具体可操作（给出修改示例或明确指导）
4. 去除重复问题，合并相似问题
5. 总数控制在 5-15 条"""


# ──────────────────────────────────────────────────────────────
# 整体评价   占位符：{structured_summary} {scores_summary}
#            {weighted_score} {high_issues} {shift_post}
# 用于：generate_summary 节点
# ──────────────────────────────────────────────────────────────
GENERATE_SUMMARY_PROMPT = """请为运行人员生成本次运行报告审查的整体评价报告。

【运行人员信息摘要】
{structured_summary}

【各维度评分】
{scores_summary}

【综合得分】{weighted_score} / 100

【高优先级问题（最需解决的）】
{high_issues}

【值班岗位】{shift_post}

生成要求：
1. 亮点：找出报告中真实存在的2-3个优势（有数据支撑更好），语气积极正面
2. 核心改进：提炼最重要的2-3个改进方向（优先级 high 的问题），具体指出是哪方面
3. 综合评语：1-2句话，客观评价整体报告质量，不要过度夸奖也不要打击
4. 岗位胜任度：基于运行记录与规程符合情况，评估该运行人员在{shift_post}岗位上的胜任程度（1句话）"""


# ──────────────────────────────────────────────────────────────
# Think 提示   占位符：{dimension_scores_summary} {raw_issues}
# 用于：diagnose_issues 节点（结构化诊断前的「先想后答」）
# ──────────────────────────────────────────────────────────────
DIAGNOSE_THINK_PROMPT = """在生成运行报告问题诊断清单之前，请先进行宏观分析。

【六维度评分汇总】
{dimension_scores_summary}

【已识别的原始问题列表】
{raw_issues}

请分析以下几点（中文，5-8句话）：
1. 这份运行报告最核心的短板是什么？（最多2个，直接影响报告质量与安全）
2. 各维度问题之间是否存在共同模式或根本原因？
3. 声称的操作/处置与实际事件记录之间是否存在明显落差？
4. 哪些问题最影响考官/值长对报告的采信度，应列为高优先级？

直接输出分析内容，不加任何前缀标签。"""


# ──────────────────────────────────────────────────────────────
# 模块自测：验证占位符填充（不依赖大模型）
# ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("六维度数量:", len(DIMENSION_REVIEW_PROMPTS))
    print("维度键:", list(DIMENSION_REVIEW_PROMPTS.keys()))

    p1 = EXTRACT_STRUCTURED_PROMPT.format(opreport_text="主控操纵员张三，记录主泵跳闸处置过程")
    print("提取提示填充后开头:", repr(p1[:24]))

    p2 = DIMENSION_REVIEW_PROMPTS["analysis_depth"].format(
        focus="事件是否有量化参数", structured_summary="运行人员：张三", opreport_text="事件：主泵跳闸")
    print("analysis_depth 填充后含评审重点:", "事件是否有量化参数" in p2)
    print("analysis_depth 含评分标准 90-100:", "90-100" in p2)


# ── Prompt 版本注册 ──
from backend.core.prompt_registry import register_prompt as _register_prompt  # noqa: E402

for _name, _version, _template in (
    ("opreport.system", "1", SYSTEM_PROMPT),
    ("opreport.extract_structured", "1", EXTRACT_STRUCTURED_PROMPT),
    ("opreport.diagnose_issues", "1", DIAGNOSE_ISSUES_PROMPT),
    ("opreport.generate_summary", "1", GENERATE_SUMMARY_PROMPT),
    ("opreport.diagnose_think", "1", DIAGNOSE_THINK_PROMPT),
):
    _register_prompt(_name, _version, _template)
for _dim_key, _dim_template in DIMENSION_REVIEW_PROMPTS.items():
    _register_prompt(f"opreport.dimension.{_dim_key}", "1", _dim_template)
