# backend/agents/summary/graph.py
# 结果汇总 Agent 的 LangGraph 状态图：collect → summarize → finalize。

from langgraph.graph import StateGraph, START, END

from backend.agents.summary.state import SummaryState
from backend.agents.summary.nodes import collect_node, summarize_node, finalize_node
from backend.core.observability import instrument_node


def build_summary_graph():
    """构建并编译结果汇总 Agent 图（一次性任务，无 checkpointer / interrupt）。"""
    builder = StateGraph(SummaryState)

    builder.add_node("collect",   instrument_node("summary", "collect")(collect_node))
    builder.add_node("summarize", instrument_node("summary", "summarize")(summarize_node))
    builder.add_node("finalize",  instrument_node("summary", "finalize")(finalize_node))

    builder.add_edge(START, "collect")
    builder.add_edge("collect", "summarize")
    builder.add_edge("summarize", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile()


if __name__ == "__main__":
    g = build_summary_graph()
    nodes = [n for n in g.get_graph().nodes if n not in ("__start__", "__end__")]
    print("结果汇总图编译成功:", g is not None, "| 节点:", nodes)