# scripts/manual_tests/itv_07_08_resp_project_closing.py
# 07-08 实测：generate_response_node 在 PROJECT 和 CLOSING 阶段的回应生成。
# 演示：① PROJECT 新项目第1问（注入运行报告项目，带过渡语）
#       ② PROJECT 追问（基于运行人员回答深挖混合检索细节）
#       ③ CLOSING 反问邀请  ④ CLOSING 回应运行人员提问
# 需 DeepSeek API。运行：python scripts/manual_tests/itv_07_08_resp_project_closing.py

import asyncio

from itv_fixtures import ( section,
    make_state_project_new, make_state_project_followup,
    make_state_abnormal_handling_opening, make_state_abnormal_handling_respond,
)

from backend.agents.interview.nodes import generate_response_node


async def run(title: str, state: dict):
    print(f"\n[{title}]")
    updates = await generate_response_node(state)
    reply = updates["messages"][0].content
    print("考官输出：")
    print("  " + reply.replace("\n", "\n  "))
    if "events_asked" in updates:
        print(f"\n  （已深挖项目: {updates['events_asked']}）")


async def main():
    section("① PROJECT 新项目第1问（注入运行报告「RAG 问答系统」+ 过渡语）")
    await run("new_project", make_state_project_new())

    section("② PROJECT 追问（基于运行人员对项目背景的回答继续深挖）")
    await run("followup_with_feedback", make_state_project_followup())

    section("③ CLOSING 反问邀请")
    await run("abnormal_handling opening", make_state_abnormal_handling_opening())

    section("④ CLOSING 回应运行人员提问")
    await run("abnormal_handling respond", make_state_abnormal_handling_respond())

    section("✅ 07-08 PROJECT & CLOSING 回应生成完成")


if __name__ == "__main__":
    asyncio.run(main())
