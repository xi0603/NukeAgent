# backend/agents/critic/graph.py
# 质疑评审 Agent 的 LangGraph 状态图：prepare_evidence → challenge → decide。

from langgraph.graph import StateGraph, START, END

from backend.agents.critic.state import CriticState
from backend.agents.critic.nodes import (
    prepare_evidence_node,
    challenge_node,
    decide_node,
)
from backend.core.observability import instrument_node


def build_critic_graph():
    """构建并编译质疑评审 Agent 图（一次性任务，无需 checkpointer / interrupt）。

    人在环不在图内：图中只负责产出确定性的 pass / reject 判定，
    reject 后的暂停、人工处理与恢复由质量闸门服务（backend/core/quality_gate.py）负责。
    """
    builder = StateGraph(CriticState)

    builder.add_node("prepare_evidence", instrument_node("critic", "prepare_evidence")(prepare_evidence_node))
    builder.add_node("challenge",        instrument_node("critic", "challenge")(challenge_node))
    builder.add_node("decide",           instrument_node("critic", "decide")(decide_node))

    builder.add_edge(START, "prepare_evidence")
    builder.add_edge("prepare_evidence", "challenge")
    builder.add_edge("challenge", "decide")
    builder.add_edge("decide", END)

    return builder.compile()


if __name__ == "__main__":
    g = build_critic_graph()
    nodes = [n for n in g.get_graph().nodes if n not in ("__start__", "__end__")]
    print("质疑评审图编译成功:", g is not None, "| 节点:", nodes)