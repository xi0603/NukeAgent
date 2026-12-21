"""可观测性核心单元测试（stdlib unittest，可离线跑）"""
import asyncio
import sys
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core.observability import (  # noqa: E402
    AGENT_REQUESTS_TOTAL,
    CONCURRENCY_ACTIVE,
    Tracer,
    get_trace_id,
    get_tracer,
    instrument_node,
    render_prometheus,
    run_in_thread,
    trace_span,
)


class TestTrace(unittest.TestCase):
    def setUp(self):
        get_tracer().clear()

    def test_nested_spans_have_parent_links(self):
        with trace_span("root", k="v") as root:
            with trace_span("child-1"):
                pass
            with trace_span("child-2"):
                pass

        trace = get_tracer().get_trace(root.trace_id)
        self.assertIsNotNone(trace)
        self.assertEqual(trace["status"], "ok")
        self.assertEqual(len(trace["spans"]), 3)
        root_span = trace["spans"][0]
        self.assertEqual(root_span["name"], "root")
        self.assertIsNone(root_span["parent_span_id"])
        self.assertEqual(root_span["attributes"], {"k": "v"})
        for child in trace["spans"][1:]:
            self.assertEqual(child["parent_span_id"], root.span_id)

    def test_exception_marks_span_error(self):
        with self.assertRaises(ValueError):
            with trace_span("will-fail") as span:
                raise ValueError("boom")
        trace = get_tracer().get_trace(span.trace_id)
        self.assertEqual(trace["status"], "error")
        self.assertEqual(trace["spans"][0]["status"], "error")
        self.assertIn("ValueError", trace["spans"][0]["error"])

    def test_list_traces_returns_summaries(self):
        with trace_span("t1"):
            pass
        summaries = get_tracer().list_traces(limit=5)
        self.assertTrue(len(summaries) >= 1)
        self.assertIn("trace_id", summaries[0])
        self.assertNotIn("spans", summaries[0])

    def test_tracer_max_traces_eviction(self):
        tracer = Tracer(max_traces=2)
        tracer.new_trace("a")
        tracer.new_trace("b")
        tracer.new_trace("c")
        self.assertIsNone(tracer.get_trace("a"))
        self.assertIsNotNone(tracer.get_trace("c"))


class TestInstrumentNode(unittest.IsolatedAsyncioTestCase):
    async def test_ok_node(self):
        @instrument_node("unit_test_agent", "ok_node")
        async def ok_node(state):
            return {"out": state["in"] + 1}

        result = await ok_node({"in": 1})
        self.assertEqual(result, {"out": 2})
        text = render_prometheus()
        self.assertIn('nuke_agent_node_duration_seconds_count{agent="unit_test_agent",node="ok_node"}', text)

    async def test_failing_node_counts_error(self):
        @instrument_node("unit_test_agent", "fail_node")
        async def fail_node(state):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            await fail_node({})
        text = render_prometheus()
        self.assertIn('nuke_agent_node_errors_total{agent="unit_test_agent",node="fail_node"} 1', text)

    async def test_run_in_thread_propagates_contextvars(self):
        """run_in_thread 必须把 trace_id 带进线程（修复 retrieval span 脱链）。"""
        async def main():
            with trace_span("outer-span") as outer:
                def work():
                    tid = get_trace_id()
                    with trace_span("inner-span") as inner:
                        return tid, inner.trace_id, inner.parent_span_id
                tid, inner_tid, inner_parent = await run_in_thread(work)
                return outer, tid, inner_tid, inner_parent

        outer, tid, inner_tid, inner_parent = await main()
        self.assertEqual(tid, outer.trace_id)
        self.assertEqual(inner_tid, outer.trace_id)
        self.assertEqual(inner_parent, outer.span_id)


class TestMetrics(unittest.TestCase):
    def test_prometheus_text_format(self):
        AGENT_REQUESTS_TOTAL.inc({"agent": "qa", "status": "success"})
        CONCURRENCY_ACTIVE.set({"level": "agent", "name": "qa"}, 2.0)
        text = render_prometheus()
        self.assertIn("nuke_agent_requests_total", text)
        self.assertIn('agent="qa"', text)
        self.assertIn("# TYPE nuke_agent_request_duration_seconds histogram", text)
        self.assertIn("nuke_concurrency_active", text)


if __name__ == "__main__":
    unittest.main()
