# seed_interview_questions.py
# 向 interview_questions 表插入 10 道 压水堆操纵员（RO）执照答辩题
# 运行：conda activate nuke_agent && python scripts/manual_tests/seed_interview_questions.py

import sys, asyncio, json
sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv(".env.local")

from sqlalchemy import text
from backend.dependencies import AsyncSessionLocal

EXAM_SCOPE = "压水堆操纵员（RO）"

QUESTIONS = [
    {
        "content": "反应堆有哪些基本安全功能？请简述反应性控制中温度系数与空泡系数的物理意义。",
        "difficulty": "medium",
        "tags": ["反应堆物理", "反应性控制", "核安全"],
    },
    {
        "content": "请简述一回路系统（RCS）的组成，及其在正常满功率运行下的主要运行参数。",
        "difficulty": "medium",
        "tags": ["一回路", "RCS", "运行参数"],
    },
    {
        "content": "技术规格书（TS）中的运行限值条件（LCO）和完成时限（CT）分别指什么？为什么必须严格遵守？",
        "difficulty": "easy",
        "tags": ["技术规格书", "LCO", "CT"],
    },
    {
        "content": "专设安全设施（ESF）包含哪些系统？各自的自动触发信号是什么？",
        "difficulty": "medium",
        "tags": ["专设安全设施", "ESF", "触发信号"],
    },
    {
        "content": "发生一回路小破口失水事故（SBLOCA）时，操纵员应如何按事故规程（EOP）顺序响应？",
        "difficulty": "hard",
        "tags": ["失水事故", "SBLOCA", "事故规程"],
    },
    {
        "content": "请简述 DNBR（偏离泡核沸腾比）的物理意义及其限值保护逻辑。",
        "difficulty": "medium",
        "tags": ["热工水力", "DNBR", "限值保护"],
    },
    {
        "content": "蒸汽发生器传热管破裂（SGTR）事故的判断依据与处置要点是什么？",
        "difficulty": "hard",
        "tags": ["SGTR", "事故判断", "处置"],
    },
    {
        "content": "什么是纵深防御？在运行人员层面如何落实纵深防御原则？",
        "difficulty": "medium",
        "tags": ["纵深防御", "核安全", "运行管理"],
    },
    {
        "content": "主蒸汽管道破裂（MSLB）时，反应堆保护系统（RPS）如何动作？",
        "difficulty": "hard",
        "tags": ["主蒸汽管道破裂", "RPS", "保护动作"],
    },
    {
        "content": "请简述应急行动水平（EAL）分级，以及运行人员在各级别的职责。",
        "difficulty": "medium",
        "tags": ["应急响应", "EAL", "应急职责"],
    },
]


async def main():
    async with AsyncSessionLocal() as session:
        async with session.begin():
            for q in QUESTIONS:
                await session.execute(
                    text("""
                        INSERT INTO interview_questions
                            (content, difficulty, tags, exam_scope, tenant_id, is_active)
                        VALUES
                            (:content, :difficulty, :tags, :exam_scope, 'tenant_default', TRUE)
                    """),
                    {
                        "content":         q["content"],
                        "difficulty":      q["difficulty"],
                        "tags":            json.dumps(q["tags"], ensure_ascii=False),
                        "exam_scope": EXAM_SCOPE,
                    },
                )

    # 验证写入
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            text("SELECT id, difficulty, LEFT(content, 30) AS preview FROM interview_questions WHERE exam_scope = :pos ORDER BY created_at"),
            {"pos": EXAM_SCOPE},
        )
        rows = result.mappings().all()

    print(f"\n插入成功，共 {len(rows)} 条题目：")
    for i, r in enumerate(rows, 1):
        print(f"  {i:2d}. [{r['difficulty']:6s}] {r['preview']}...")


asyncio.run(main())
