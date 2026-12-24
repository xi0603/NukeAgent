# backend/agents/safety_exam/graph.py

from langgraph.graph import StateGraph, START, END

from backend.agents.safety_exam.state import SafetyExamState
from backend.agents.safety_exam.nodes import (
    parse_word_node,
    load_questions_meta_node,
    run_three_tracks_node,
    aggregate_results_node,
    analyze_weak_points_node,
    notify_examiner_node,
    examiner_review_node,
    apply_examiner_decision_node,
    publish_results_node,
)
from backend.core.memory import get_memory_saver
from backend.core.observability import instrument_node   # 可观测：节点级 span + 耗时指标


def build_safety_exam_graph():
    """
    构建并编译安全月考 Agent 的 LangGraph 状态图。

    执行链路（线性）：
        parse_word → load_questions_meta → run_three_tracks
        → aggregate_results → analyze_weak_points
        → notify_teacher → examiner_review [interrupt]
        → apply_examiner_decision → publish_results → END
    """
    builder = StateGraph(SafetyExamState)

    # ── 注册节点 ──────────────────────────────────────────────
    builder.add_node("parse_word",             instrument_node("safety_exam", "parse_word")(parse_word_node))
    builder.add_node("load_questions_meta",    instrument_node("safety_exam", "load_questions_meta")(load_questions_meta_node))
    builder.add_node("run_three_tracks",       instrument_node("safety_exam", "run_three_tracks")(run_three_tracks_node))
    builder.add_node("aggregate_results",      instrument_node("safety_exam", "aggregate_results")(aggregate_results_node))
    builder.add_node("analyze_weak_points",    instrument_node("safety_exam", "analyze_weak_points")(analyze_weak_points_node))
    builder.add_node("notify_teacher",         instrument_node("safety_exam", "notify_teacher")(notify_examiner_node))
    builder.add_node("examiner_review",         instrument_node("safety_exam", "examiner_review")(examiner_review_node))
    builder.add_node("apply_examiner_decision", instrument_node("safety_exam", "apply_examiner_decision")(apply_examiner_decision_node))
    builder.add_node("publish_results",        instrument_node("safety_exam", "publish_results")(publish_results_node))

    # ── 固定边（线性链）──────────────────────────────────────
    builder.add_edge(START,                    "parse_word")
    builder.add_edge("parse_word",             "load_questions_meta")
    builder.add_edge("load_questions_meta",    "run_three_tracks")
    builder.add_edge("run_three_tracks",       "aggregate_results")
    builder.add_edge("aggregate_results",      "analyze_weak_points")
    builder.add_edge("analyze_weak_points",    "notify_teacher")
    builder.add_edge("notify_teacher",         "examiner_review")
    builder.add_edge("examiner_review",         "apply_examiner_decision")
    builder.add_edge("apply_examiner_decision", "publish_results")
    builder.add_edge("publish_results",        END)

    # ── 编译，绑定 MemorySaver ────────────────────────────────
    checkpointer = get_memory_saver("safety_exam")
    return builder.compile(checkpointer=checkpointer)


_graph_instance = None


def get_safety_exam_graph():
    """进程级缓存的编译图（API 与质量闸门共用，确保命中同一份 Checkpointer 状态）。"""
    global _graph_instance
    if _graph_instance is None:
        _graph_instance = build_safety_exam_graph()
    return _graph_instance
