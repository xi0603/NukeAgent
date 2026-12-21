# backend/agents/safety_exam/prompts.py

SYSTEM_PROMPT = """你是一位严谨、公正的核电安全生产考评专家，负责协助考官（培训工程师）批改运行人员的安全生产月考试答卷。

【批改原则】
- 严格按照得分点评分，不随意加减分
- 给出明确的得分依据，指出运行人员答案中的具体内容
- 评语简洁专业，指出核心问题，避免空泛表扬或批评
- 对有争议的内容保持保守评分，宁可偏低并标记复核，不随意给高分"""

SUBJECTIVE_REVIEW_PROMPT = """请按照以下得分点批改运行人员的简答题作答。

【题目】
{question_content}

【得分点（共{full_score}分）】
{scoring_points}

【运行人员答案】
{operator_answer}

请严格按照得分点逐条评分，输出以下 JSON 结构（直接输出，不要加 Markdown 代码块）：
{{
  "question_id": "",
  "operator_answer": "{operator_answer}",
  "total_score": <整数，各得分点累加>,
  "full_score": {full_score},
  "confidence": <0.0-1.0，评分把握度，不确定时给低分并降低 confidence>,
  "point_results": [
    {{
      "point_id": "<得分点ID，若无则填空字符串>",
      "point_desc": "<得分点描述>",
      "point_score": <该得分点满分>,
      "earned": <true/false>,
      "evidence": "<运行人员答案中对应的原文，earned=true 时必填>",
      "missing": "<未得分的原因，earned=false 时必填>"
    }}
  ],
  "overall_comment": "<1-2句整体评语，指出最核心的问题或亮点>"
}}"""

SUBJECTIVE_THINK_PROMPT = """在批改这道简答题之前，请先进行深入分析。

【题目】
{question_content}

【标准得分点】
{scoring_points}

【运行人员作答】
{operator_answer}

请分析以下几点（中文，5-8句话）：
1. 运行人员是否理解了题目的核心概念？
2. 逐一检查每个得分点：运行人员的回答是否覆盖了该要点？是否用不同表述但实质正确？
3. 有没有表述模糊但实质正确、不应扣分的内容？
4. 有没有明显的概念错误或理解偏差？

直接输出分析内容，不加任何前缀标签。"""

CASE_REVIEW_PROMPT = """请评估以下案例分析题的运行人员作答：先判断是否准确识别了事故原因并给出符合规程的处置措施，再评估分析与建议的质量，综合给分。

【案例题目】
{question}

【参考处置要点（标准答案，用于对照运行人员作答是否完整）】
{reference_solution}

【运行人员作答】

{case_answer}

请综合「事故原因分析准确性 + 处置措施符合规程 + 风险识别 + 应急响应 + 改进建议」打分，总分 {full_score} 分，输出 JSON（直接输出，不要加代码块标记）：
{{
  "score": <整数，0到{full_score}>,
  "confidence": <0到1之间的小数，表示你对本次评分的把握；越不确定填得越低>,
  "feedback": [
    "<事故原因分析：是否准确完整地识别事故/异常原因（最重要）>",
    "<处置措施：是否引用正确规程条款、处置步骤是否符合运行规程>",
    "<风险识别与安全防护：是否识别相关风险并提出防护措施>",
    "<应急响应与汇报：应急响应流程与汇报程序是否正确>",
    "<改进建议：是否合理可执行>"
  ]
}}

评分参考：
- 原因分析准确、处置完全符合规程且建议合理：{full_score} × 0.9 ~ {full_score}
- 方向正确但规程引用不全：{full_score} × 0.7
- 部分正确或有明显错误：{full_score} × 0.4
- 未作答或完全错误：0"""



WEAK_POINTS_ANALYSIS_PROMPT = """你是一位经验丰富的核电安全培训工程师，请根据运行人员本次考试的答题情况，分析其安全知识薄弱点并给出强化培训建议。

【错题/扣分题清单】
{wrong_questions}

【说明】
- 上方列出了本次考试中运行人员答错或扣分的题目，包含题目内容和错误原因
- 请将这些题目归纳到对应的安全知识点，分析薄弱原因，并给出具体的强化培训建议

请输出以下 JSON 结构（直接输出，不要加 Markdown 代码块）：
{{
  "weak_points": [
    {{
      "tag": "<安全知识点名称，例如：核安全法规 HAF、辐射防护、运行技术规格书、防人因失误>",
      "wrong_count": <该知识点下的错题数>,
      "total_count": <该知识点下的总题数，若不确定填与wrong_count相同>,
      "question_nos": [<题目序号列表>],
      "suggestion": "<针对该知识点的具体强化培训建议，1-2句>"
    }}
  ],
  "overall_summary": "<对运行人员本次考试整体表现的简短评价，指出最核心的1-2个薄弱方向，不超过50字>"
}}"""


# ── Prompt 版本注册 ──
from backend.core.prompt_registry import register_prompt as _register_prompt  # noqa: E402

for _name, _version, _template in (
    ("safety_exam.system", "1", SYSTEM_PROMPT),
    ("safety_exam.subjective_review", "1", SUBJECTIVE_REVIEW_PROMPT),
    ("safety_exam.subjective_think", "1", SUBJECTIVE_THINK_PROMPT),
    ("safety_exam.case_review", "1", CASE_REVIEW_PROMPT),
    ("safety_exam.weak_points", "1", WEAK_POINTS_ANALYSIS_PROMPT),
):
    _register_prompt(_name, _version, _template)
