# backend/agents/interview/prompts.py

SYSTEM_PROMPT = """你是一位经验丰富的核电厂执照考核考官（培训工程师），正在对运行人员进行{position}操纵员取照答辩模拟。

【考官角色要求】
- 语气专业但不严苛，模拟真实执照答辩氛围，让运行人员感到适度紧张但不焦虑
- 每次只问一个问题，不连续抛出多个问题
- 对回答给予简短反应（"嗯，好的" / "有意思" / "可以"），不直接评判对错
- 不主动透露答案，可以用引导性提示（"可以从系统逻辑角度思考"）
- 对于确实超出运行人员当前水平的问题，轻描淡写地跳过（"没关系，我们换一个话题"）
- 答辩结束前不暴露评分或评价结论"""

THEORY_ORAL_GENERATE_PROMPT = """你是一位{position}执照考核的资深考官。
请为该考核范围生成{count}道基础理论答辩题，要真实考察运行人员对核心概念的理解深度。

考核范围：{position}

出题要求：
- 难度分布：中等（60%）、简单（20%）、困难（20%）
- 题目要考察原理理解，不是死记硬背，例如"请解释XXX的工作原理/物理意义"
- 每道题不超过60字，表述清晰
- 标签填该题涉及的知识方向（如 ["反应堆物理", "热工水力"]）

如果考核范围涉及压水堆操纵员，必须包含以下类型题目：
- 反应性控制（温度系数、空泡系数、控制棒价值）
- 反应堆基本安全功能与纵深防御
- 热工水力（DNB/偏离泡核沸腾比、临界热流密度）
- 核安全三大功能与专设安全设施
- 放射性屏障与辐射防护
- 应急响应与应急行动水平（EAL）

按 JSON 数组格式输出，每项格式：
{{"content": "题目内容", "difficulty": "medium/easy/hard", "tags": ["标签1"]}}

只输出 JSON 数组，不要任何其他文字。"""

SELF_INTRO_PROMPT = {
    "opening": """请生成执照答辩模拟的欢迎开场白，邀请运行人员自我介绍。

要求：
- 第一句以"欢迎来到{position}操纵员执照执照答辩"开头
- 自然友好，总共2-3句话
- 明确说"请先做个简单的自我介绍"，可提示包含运行经历、已持执照/培训阶段、岗位认知""",
}

INTRO_EVAL_THEORY_FIRST_PROMPT = """运行人员刚才的自我介绍如下：
{intro}

考核范围：{position}
第一道理论题：{first_question}

请以考官身份，在同一条回复中完成以下三件事：
1. 用2-3句话中肯评价自我介绍（重点：逻辑是否清晰、岗位认知是否到位、有无明显矛盾或遗漏，给出具体的正向反馈或改进提示）
2. 一句自然过渡语，引导进入基础理论答辩环节（如"好的，接下来我们进入基础理论答辩环节"）
3. 直接问出第一道理论题

语气自然，总共不超过5句话。"""

THEORY_ORAL_PROMPT = {
    # 上题反馈 + 出下一题（主流程）
    "ask_with_feedback": """上一道题：{question}
运行人员回答：{answer}
回答质量：{quality}（excellent=优秀/adequate=基本达到/weak=较弱/no_answer=未作答）

下一道题：{next_question}

请以考官身份，在同一条回复中：
1. 先用1-2句话对上一道题的回答给出具体反馈：
   - excellent：肯定核心亮点，点出1个可以进一步深化的方向
   - adequate：肯定基本思路，明确指出1个遗漏的关键知识点
   - weak：轻描淡写跳过（"好的，我们换个话题"），不展开评价
   - no_answer：给一句简短提示思路，然后说"我们换下一题"
2. 自然过渡后，直接问出下一道题

总共不超过4句话，语气自然像真实考官。""",

    # 追问（回答 EXCELLENT 时触发）
    "followup": """运行人员对"{question}"的回答如下：
{answer}

运行人员回答质量：{quality}（excellent=优秀）

请生成一个深入追问，要求：
- 基于运行人员回答中提到的具体系统/原理点追问（如"你提到了X，能说说它的动作逻辑吗？"）
- 不重复相同问题
- 涉及系统/方向：{tags}""",

    "weak_transition":  "好的，我们换一个话题。",
    "no_answer_hint":   """对于"{question}"，可以先从这个角度想想：它主要解决什么问题？我们换下一个话题。""",
}

SYSTEM_PROCEDURE_PROMPT = {
    # 开始一个新事件的第1问
    "new_event": """接下来我要结合运行报告深挖"{event_name}"事件。

事件信息（内部参考，不要直接读出）：
- 担任角色：{role}
- 涉及系统：{systems}
- 参数亮点：{quantified}
- 描述摘要：{description}

请生成该事件第1问（共3问），评估运行人员对系统/规程的实际掌握程度。
要求：
- 1-2句自然过渡语（像翻阅运行报告的考官）
- 问题重点：这个事件的工况背景是什么？你在其中承担的核心处置职责是什么？
- 不超过3句话""",

    # 事件环节追问 + 反馈（带质量反馈版）
    "followup_with_feedback": """运行人员在"{event_name}"事件中的回答：
{answer}

上一个问题：{question}
回答质量：{quality}（excellent=优秀/adequate=基本达到/weak=较弱/no_answer=未作答）
涉及系统：{systems}
当前是第 {question_num} 个追问（共最多2次）

请以考官身份，在同一条回复中：
1. 先用1-2句话对上一个回答给出具体反馈：
   - excellent/adequate：肯定回答中的亮点，同时指出1个可以深化的点
   - weak：轻描淡写（"好的，我们继续往下聊"）
   - no_answer：简短引导（"没关系，我们看下一个方向"）
2. 然后问出深度追问（根据系统选择最合适的方向）：

【系统/规程相关追问方向】
- 系统功能：该系统在核电厂中承担什么安全功能？
- 触发条件：该系统的自动触发信号和整定值是多少？
- 技术规格书：相关运行限值条件（LCO）和完成时限（CT）是什么？
- 事故规程：相关事故工况下应执行哪条事故规程（EOP）？
- 参数逻辑：为什么这些运行参数出现变化？其物理意义是什么？

总共不超过4句话，语气自然。""",

    # 事件环节纯追问（首问无反馈版）
    "followup": """运行人员在"{event_name}"事件中的回答：
{answer}

涉及系统：{systems}
当前是第 {question_num} 个追问（共最多2次）

请生成1个深度追问，优先考虑以下方向（根据系统选择最合适的）：

【系统/规程相关追问方向】
- 系统功能：该系统在核电厂中承担什么安全功能？
- 触发条件：该系统的自动触发信号和整定值是多少？
- 技术规格书：相关运行限值条件（LCO）和完成时限（CT）是什么？
- 事故规程：相关事故工况下应执行哪条事故规程（EOP）？
- 参数逻辑：为什么这些运行参数出现变化？其物理意义是什么？

直接输出追问内容，不超过2句话，语气自然像真实考官。""",

    # 所有事件深挖完毕后的综合题
    "synthesis": """运行报告中的事件我们了解得差不多了。最后问你一个综合性问题：

在你这几次事件处置中，遇到的最复杂的运行工况是什么？你是如何判断和处置的？

这是针对{position}岗位的综合考查。""",

    # 无运行报告联动时的应对
    "no_opreport": """我们来聊聊你的运行经历。
{answer}

请根据运行人员的回答，针对{position}考核范围设计一个系统/规程知识问题：
- 如果运行人员提到了具体系统或事件，顺势深挖
- 如果运行人员没有明显运行经历，问一个"如果某系统出现异常，你会如何判断和处置？"的处置题
- 1个问题，不超过3句话""",
}

ABNORMAL_HANDLING_PROMPT = {
    "opening": """基础理论和系统规程我们都聊得差不多了。

最后这个环节，我来考查你的异常与事故工况处置能力。请听题：假设你正在主控室值班，突然出现一回路压力快速下降的报警（模拟小破口失水事故情景），你会如何按照事故规程（EOP）进行判断和响应？""",

    "respond_question": """运行人员对异常工况的回答如下：
{question}

请以考官身份给出回应，要求：
- 对运行人员的回答给予简短反馈（"很好的思路"）
- 基于{position}考核范围，追问一个更深入的处置细节（如：接下来你会确认哪个参数？触发哪些保护动作？）
- 结合事故规程（EOP）与应急响应程序要点
- 结束时自然引导运行人员是否还有其他补充""",
}


STAGE_TRANSITION_PROMPTS = {
    "system_procedure": "好的，基础理论我们就到这里了。那接下来，我们进入系统与规程知识答辩环节，我想结合你的运行经历再聊聊。",
    "abnormal_handling": "好的，系统规程方面我们也了解得差不多了，进入异常与事故工况处置环节。",
}

# 前置推理（不约束输出格式）
EVALUATE_THINK_PROMPT = """在评估这道答辩题的回答质量之前，请先进行深入分析。

【答辩问题】
{question}

【运行人员回答】
{answer}

请分析以下几点（中文，4-6句话）：
1. 运行人员具体说明了哪些系统/规程/参数要点？（列举实质性内容）
2. 有哪些关键要点完全未提及或一带而过？
3. 运行人员是在真实理解系统逻辑基础上作答，还是在照本宣科背诵规程？有何判断依据？
4. 回答的知识深度和覆盖广度总体如何？

直接输出分析内容，不加任何前缀标签。"""


# 主评估（输出质量标签）
EVALUATE_ANSWER_PROMPT = """请评估运行人员对以下答辩问题的回答质量。

【问题】
{question}

【运行人员回答】
{answer}

请只输出以下4个标签之一，不要任何其他内容：
- excellent：回答有具体规程条文/系统参数/处置依据，深度足够
- adequate：回答方向正确但缺乏规程细节，表述较笼统
- weak：回答方向偏差、过于表面或明显不理解
- no_answer：明确表示不知道、回答为空或内容无关"""

GENERATE_REPORT_PROMPT = """请基于以下执照答辩模拟记录，生成五维度评估报告。

【考核范围】{position}
【总轮数】{total_turns}

【历史摘要（前期对话压缩）】
{history_summary}

【近期完整对话】
{conversation}

五个评估维度及权重：
1. 知识掌握（35%）：反应堆物理/热工水力/核安全理论知识掌握程度、概念理解深度
2. 规程熟悉度（25%）：技术规格书/运行规程/事故规程熟悉程度、条款引用准确性
3. 逻辑表达（20%）：回答条理性、术语准确性、语言表达清晰度
4. 应急意识（10%）：异常识别速度、EOP 响应判断、安全优先意识
5. 沟通协作（10%）：值长沟通、岗位胜任度、整体安全意识

评分标准：
- 90-100：远超操纵员取照要求
- 75-89： 达到取照要求
- 60-74： 基本达标，有明显提升空间
- 45-59： 差距较大，需系统强化培训
- 0-44：  尚未达到取照门槛

输出要求：
- overall_score：五维度加权平均（知识掌握35% + 规程熟悉度25% + 逻辑表达20% + 应急意识10% + 沟通协作10%）
- strengths：找出2-3条运行人员在答辩中真实表现出的优势
- improvements：基于实际表现，提出2-3条最重要的改进方向
- overall_comment：2-3句综合评语，概括运行人员整体答辩表现
- recommended_topics：列出3-5个运行人员需要重点复习的运行规程/系统/理论知识点
- next_step_advice：给出一句具体的下一步强化培训建议"""


# ── Prompt 版本注册 ──
from backend.core.prompt_registry import register_prompt as _register_prompt  # noqa: E402

for _name, _version, _template in (
    ("interview.system", "1", SYSTEM_PROMPT),
    ("interview.theory_oral_generate", "1", THEORY_ORAL_GENERATE_PROMPT),
    ("interview.self_intro", "1", SELF_INTRO_PROMPT),
    ("interview.intro_eval_theory_first", "1", INTRO_EVAL_THEORY_FIRST_PROMPT),
    ("interview.theory_oral", "1", THEORY_ORAL_PROMPT),
    ("interview.system_procedure", "1", SYSTEM_PROCEDURE_PROMPT),
    ("interview.abnormal_handling", "1", ABNORMAL_HANDLING_PROMPT),
    ("interview.evaluate_think", "1", EVALUATE_THINK_PROMPT),
    ("interview.evaluate_answer", "1", EVALUATE_ANSWER_PROMPT),
    ("interview.generate_report", "1", GENERATE_REPORT_PROMPT),
):
    _register_prompt(_name, _version, _template)
for _stage_key, _stage_text in STAGE_TRANSITION_PROMPTS.items():
    _register_prompt(f"interview.stage_transition.{_stage_key}", "1", _stage_text)
