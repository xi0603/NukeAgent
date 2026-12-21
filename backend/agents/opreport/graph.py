# backend/agents/opreport/graph.py

from langgraph.graph import StateGraph, START, END

from backend.agents.opreport.state import OpReportState
from backend.agents.opreport.nodes import (          # 导入 8 个节点函数
    upload_to_minio_node,
    download_pdf_node,
    extract_text_node,
    extract_structured_node,
    run_six_dimensions_node,
    diagnose_issues_node,
    generate_summary_node,
    save_results_node,
)
from backend.core.observability import instrument_node   # 可观测：节点级 span + 耗时指标


def build_opreport_graph():
    """构建并编译运行报告审查 Agent 的状态图。
    特点：无分支、无 interrupt、无 checkpointer（一次性任务），六维度并行是性能关键路径。"""
    builder = StateGraph(OpReportState)              # 用 OpReportState 作为图的状态类型

    # ① 注册 8 个节点（节点名 → 节点函数）
    builder.add_node("upload_to_minio",    instrument_node("opreport", "upload_to_minio")(upload_to_minio_node))
    builder.add_node("download_pdf",       instrument_node("opreport", "download_pdf")(download_pdf_node))
    builder.add_node("extract_text",       instrument_node("opreport", "extract_text")(extract_text_node))
    builder.add_node("extract_structured", instrument_node("opreport", "extract_structured")(extract_structured_node))
    builder.add_node("run_six_dimensions", instrument_node("opreport", "run_six_dimensions")(run_six_dimensions_node))
    builder.add_node("diagnose_issues",    instrument_node("opreport", "diagnose_issues")(diagnose_issues_node))
    builder.add_node("generate_summary",   instrument_node("opreport", "generate_summary")(generate_summary_node))
    builder.add_node("save_results",       instrument_node("opreport", "save_results")(save_results_node))

    # ② 顺次连边：START → … → END（一条直线，无分支）
    builder.add_edge(START,                 "upload_to_minio")
    builder.add_edge("upload_to_minio",     "download_pdf")
    builder.add_edge("download_pdf",        "extract_text")
    builder.add_edge("extract_text",        "extract_structured")
    builder.add_edge("extract_structured",  "run_six_dimensions")
    builder.add_edge("run_six_dimensions",  "diagnose_issues")
    builder.add_edge("diagnose_issues",     "generate_summary")
    builder.add_edge("generate_summary",    "save_results")
    builder.add_edge("save_results",        END)

    # ③ 编译。不传 checkpointer：一次性任务，不需要断点恢复
    return builder.compile()
if __name__ == '__main__':
    g = build_opreport_graph()
    nodes = [n for n in g.get_graph().nodes if n not in ("__start__", "__end__")]
    print("图编译成功:", g is not None)
    print("节点数:", len(nodes))
    print("节点:", nodes)
