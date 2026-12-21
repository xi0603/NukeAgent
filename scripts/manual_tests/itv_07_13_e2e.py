# scripts/manual_tests/itv_07_13_e2e.py
# 07-13 端到端：一份运行报告（李明）跑完整一场执照答辩——
#   登录 → 写入运行报告 → 建会话 → 多轮对话 → 自动结束 → 查看五维度报告。
# 用的是贯穿全章 07-02~07-12 的同一份 fixture，到这里终于串成完整流程。
#
# 前置条件：
#   1. PostgreSQL 已启动 + 已 seed（operator01 账号）
#   2. 后端已启动：uvicorn backend.main:app --reload --port 8000
#   3. .env.local 配好 DEEPSEEK_API_KEY
# 运行：python scripts/manual_tests/itv_07_13_e2e.py

import sys
import json
import time
import asyncio
import httpx

sys.path.insert(0, "scripts/manual_tests")
from itv_fixtures import load_env, seed_opreport, ANSWER_SCRIPT, TARGET_POSITION

load_env()

BASE_URL   = "http://localhost:8000/api/v1"
STUDENT_UN = "operator01"
STUDENT_PW = "Operator@123456"

# 运行人员回答序列：直接复用贯穿全章 07-02~07-12 的统一答题脚本（AI 大模型岗，李明）。
# 覆盖 WARMUP 自我介绍 → 4 道技术题（含一题"不知道"）→ 2 轮项目深挖 → 反问 → 结束答辩。
ANSWER_SEQUENCE = ANSWER_SCRIPT


def login(username: str, password: str) -> str:
    resp = httpx.post(
        f"{BASE_URL}/auth/login",
        json={"username": username, "password": password},
        trust_env=False,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def print_section(title: str):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print("="*60)


if __name__ == "__main__":
    # ── ① 运行人员登录 ─────────────────────────────────────────────
    print_section("① 运行人员登录")
    token = login(STUDENT_UN, STUDENT_PW)
    print(f"token 获取成功：{token[:20]}...")

    headers = {"Authorization": f"Bearer {token}"}

    # ── ②a 写入李明运行报告（供 PROJECT 阶段联动深挖）────────────────
    seeded = asyncio.run(seed_opreport())
    print(f"运行报告已写入，opreport_review_id: {seeded['opreport_review_id']}")

    # ── ②b 创建答辩会话（带 opreport_review_id 联动）──────────────
    print_section(f"② 创建答辩会话（目标岗位：{TARGET_POSITION}）")
    resp = httpx.post(
        f"{BASE_URL}/interview/sessions",
        headers=headers,
        json={"exam_scope": TARGET_POSITION,
              "opreport_review_id": seeded["opreport_review_id"]},
        timeout=30.0,
        trust_env=False,
    )
    resp.raise_for_status()
    session_data = resp.json()
    session_id   = session_data["session_id"]
    print(f"session_id: {session_id}")
    print(f"开场白：\n{session_data['message']}\n")

    # ── ③ 多轮对话 ─────────────────────────────────────────────
    print_section("③ 开始多轮对话")
    for i, answer in enumerate(ANSWER_SEQUENCE):
        print(f"\n--- 第{i+1}轮 ---")
        print(f"运行人员：{answer[:60]}...")

        resp = httpx.post(
            f"{BASE_URL}/interview/sessions/{session_id}/chat",
            headers=headers,
            json={"message": answer},
            timeout=30.0,
            trust_env=False,
        )
        resp.raise_for_status()
        result = resp.json()

        print(f"考官：{result['reply'][:80]}...")
        print(f"阶段：{result['current_stage']}  总轮数：{result['total_turns']}")

        if result["is_finished"]:
            print("\n答辩已结束！")
            summary = result.get("report_summary", {})
            print(f"综合评分：{summary.get('overall_score', 0)} / 100")
            print(f"优势：{summary.get('strengths', [])[:2]}")
            print(f"改进方向：{summary.get('improvements', [])[:2]}")
            break

        time.sleep(1)  # 避免过快请求

    # ── ④ 查看完整报告 ─────────────────────────────────────────
    print_section("④ 查看完整评估报告")
    resp = httpx.get(
        f"{BASE_URL}/interview/sessions/{session_id}/report",
        headers=headers,
        trust_env=False,
    )
    resp.raise_for_status()
    report = resp.json()

    print(f"综合评分：{report['overall_score']} / 100")
    print(f"维度数量：{len(report['dimensions'])}")
    for dim in report["dimensions"]:
        print(f"  - {dim['dimension']}：{dim['score']}分  {dim['comment'][:40]}")
    print(f"推荐复习：{report['recommended_topics']}")
    print(f"下一步建议：{report['next_step_advice']}")

    # ── ⑤ 查看历史答辩列表 ─────────────────────────────────────
    print_section("⑤ 查看历史答辩列表")
    resp = httpx.get(
        f"{BASE_URL}/interview/sessions",
        headers=headers,
        trust_env=False,
    )
    resp.raise_for_status()
    sessions_list = resp.json()
    print(f"历史答辩数量：{sessions_list['total']}")
    for s in sessions_list["items"][:3]:
        print(f"  - {s['session_id'][:8]}... [{s['exam_scope']}] "
              f"评分：{s['overall_score'] or '进行中'} 状态：{s['status']}")

    print("\n" + "="*60)
    print("  端到端测试全部通过 ✅")
    print("="*60)
