# scripts/manual_tests/orch_08_pipeline_job.py
# 第8章 真实端到端测试：真实 PDF → 运行报告审查 → 质疑评审 → 结果汇总（质量闸门全链路）
#
# 依赖：DeepSeek API / PostgreSQL:5433
# 运行：python scripts/manual_tests/orch_08_pipeline_job.py

import asyncio
import sys
import uuid

sys.path.insert(0, ".")

from backend.core.logger import configure_logging
from backend.core.orchestrator import AgentType, AgentRequest, get_orchestrator

configure_logging()

PDF_PATH = "samples/运行报告模版.pdf"   # 按本机实际样例路径修改
TENANT_ID = "tenant_default"


async def main():
    orch = get_orchestrator()
    operator_id = str(uuid.uuid4())
    session_id = f"quality-gate-{uuid.uuid4().hex[:8]}"

    request = AgentRequest(
        operator_id=operator_id,
        tenant_id=TENANT_ID,
        session_id=session_id,
        agent_type=AgentType.OPREPORT,
        user_message="请审查运行报告并完成质疑评审与结果汇总",
        context={"pipeline_key": "opreport_quality_gate", "pdf_local_path": PDF_PATH},
        pipeline_mode=True,
    )
    resp = await orch.handle(request)
    print("pipeline success:", resp.success)
    print("content:", resp.content[:500])
    print("structured keys:", list((resp.structured or {}).keys()))
    steps = (resp.structured or {}).get("steps", [])
    for st in steps:
        print(" - step:", st.get("agent_type"), "| success:", st.get("success"),
              "| verdict:", (st.get("structured_output") or {}).get("verdict"))


if __name__ == "__main__":
    asyncio.run(main())
