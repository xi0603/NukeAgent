"""
把「安全生产月标准考核卷」（题目 + 正确答案 + 得分点）灌进数据库 safety_exams / questions / scoring_points。
这是安全考试考核批改前的「数据准备」——库里有了这份标准卷，load_questions_meta 才有东西可读。

- 用 SQLAlchemy + text()，复用项目的 AsyncSessionLocal（与课件正文节点代码同一种写法）
- 幂等：先按固定 safety_exam_id 删除（级联清掉 questions/scoring_points），再插入
用法：
    conda activate nuke_agent
    python scripts/seed_safety_exam.py
"""
import asyncio
import json

from sqlalchemy import text
from backend.dependencies import AsyncSessionLocal

TENANT = "tenant_default"

# ── 固定 ID（幂等 + 方便测试脚本引用）──────────────────────────
EXAM_ID = "e0000001-0000-0000-0000-000000000001"
Q = {  # question_no -> 固定 question_id
    1: "e0000001-0000-0000-0000-0000000000a1",
    2: "e0000001-0000-0000-0000-0000000000a2",
    3: "e0000001-0000-0000-0000-0000000000a3",
    4: "e0000001-0000-0000-0000-0000000000a4",
    5: "e0000001-0000-0000-0000-0000000000a5",
}

# ── 标准考核卷：安全生产月考核卷（5 题，总分 35）────────────────────
QUESTIONS = [
    # (no, type, content, correct_answer, score, knowledge_tag)
    (1, "single_choice",
     "依据核安全法规 HAF001《核电厂质量保证安全规定》，核电厂运行单位对核安全承担（ ）责任。\n"
     "A. 全面责任\nB. 部分责任\n"
     "C. 仅对运行人员负责\nD. 由监管部门承担",
     "A", 5, "核安全法规 HAF"),
    (2, "multi_choice",
     "辐射防护中，落实 ALARA（合理可行尽量低）原则应采取的措施包括（多选）\n"
     "A. 缩短受照时间\nB. 增大与放射源的距离\n"
     "C. 设置屏蔽\nD. 增加个人剂量限值",
     "ABC", 6, "辐射防护"),
    (3, "judge", "判断：运行人员可凭记忆直接执行设备隔离操作，无需核对设备编码和书面程序。", "错误", 4, "防人因失误"),
    (4, "short_answer", "请简述工作票办理的完整流程，并说明隔离票中隔离与锁定（LOTO）的基本要求。", "", 10, "工作票/隔离票"),
    (5, "case_analysis",
     "某运行人员在对某泵组进行隔离时，未核对设备编码即执行了隔离操作，导致误隔离了相邻运行中的设备，险些造成机组瞬态。请分析事故原因，给出正确的处置措施与改进建议。",
     # 案例分析题 correct_answer 按 schema 约定存 JSON 参考处置要点（供 LLM 对照评分，不自动判题）
     json.dumps({"原因": ["未执行三向交流", "未核对设备编码", "防人因失误工具未落实"],
                 "处置": ["立即恢复误隔离设备", "按事件报告程序上报", "保护现场并记录"],
                 "改进": ["强化防人因失误培训", "严格执行隔离票工作票制度", "落实 STAR 自我核对法"]},
                ensure_ascii=False),
     10, "防人因失误"),
]

# ── 第4题（简答）得分点，共 10 分 ─────────────────────────────
SCORING_POINTS = [
    ("正确说明工作票从申请、签发、许可到终结销票的完整流程", 4),
    ("说明隔离票中隔离与锁定（LOTO）的基本要求：挂牌上锁、设备编码核对", 3),
    ("说明隔离操作前必须核对设备编码并落实防人因失误措施", 3),
]


async def main():
    # AsyncSessionLocal 是项目里统一的异步会话工厂，连接配置已在项目内配好，这里直接用
    async with AsyncSessionLocal() as session:
        # 幂等：先删（questions / scoring_points 靠外键 ON DELETE CASCADE 自动清掉）
        await session.execute(text("DELETE FROM safety_exams WHERE id = :id"), {"id": EXAM_ID})

        await session.execute(
            text("""INSERT INTO safety_exams (id, tenant_id, title, description, is_active)
                    VALUES (:id, :tenant, :title, :desc, TRUE)"""),
            {
                "id": EXAM_ID, "tenant": TENANT,
                "title": "安全生产月考核标准卷",
                "desc": "覆盖单选/多选/判断/简答/案例分析五种题型，总分 35",
            },
        )

        for no, qtype, content, correct, score, tag in QUESTIONS:
            await session.execute(
                text("""INSERT INTO questions
                            (id, tenant_id, safety_exam_id, question_no, question_type,
                             content, correct_answer, score, knowledge_tag)
                        VALUES (:id, :tenant, :safety_exam_id, :no, :qtype,
                                :content, :correct, :score, :tag)"""),
                {
                    "id": Q[no], "tenant": TENANT, "safety_exam_id": EXAM_ID, "no": no,
                    "qtype": qtype, "content": content, "correct": correct,
                    "score": score, "tag": tag,
                },
            )

        for desc, pts in SCORING_POINTS:
            await session.execute(
                text("""INSERT INTO scoring_points
                            (question_id, point_desc, point_score, is_active)
                        VALUES (:qid, :desc, :pts, TRUE)"""),
                {"qid": Q[4], "desc": desc, "pts": pts},
            )

        await session.commit()  # SQLAlchemy 需要显式提交，写入才会落库

        # 自检
        total = (await session.execute(
            text("SELECT SUM(score) FROM questions WHERE safety_exam_id = :id"),
            {"id": EXAM_ID})).scalar()
        n_q = (await session.execute(
            text("SELECT COUNT(*) FROM questions WHERE safety_exam_id = :id"),
            {"id": EXAM_ID})).scalar()
        n_sp = (await session.execute(
            text("SELECT COUNT(*) FROM scoring_points WHERE question_id = :qid"),
            {"qid": Q[4]})).scalar()

    print(f"✅ 已写入标准卷：safety_exam_id={EXAM_ID}")
    print(f"   题目 {n_q} 道，总分 {total}；简答题得分点 {n_sp} 个")
    print("   把测试脚本里的 EXAM_ID 设成上面这个，即可提交批改")


if __name__ == "__main__":
    asyncio.run(main())
