"""v7 质量/安全加固单测：groundedness 校验 · 路由策略 · Prompt 注册表 · Trace 加固 · 审计哈希链。

纯标准库部分必跑；依赖 pydantic-settings/langgraph 的用例自动 skip。
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("DB_USER", "ci")
os.environ.setdefault("DB_PASSWORD", "ci")
os.environ.setdefault("DEEPSEEK_API_KEY", "ci")
os.environ.setdefault("JWT_SECRET_KEY", "ci-test-secret")

from backend.core.groundedness import GroundednessResult, verify_groundedness  # noqa: E402
from backend.core.prompt_registry import (  # noqa: E402
    PromptSpec,
    get_prompt,
    register_prompt,
)
from backend.core.route_policy import (  # noqa: E402
    clamp_confidence,
    normalize_label,
    resolve_route_policy,
)


class TestGroundedness(unittest.TestCase):
    CHUNKS = [
        "技术规格书第3章规定：反应堆保护系统紧急停堆整定值为 15.5 MPa，"
        "达到整定值后自动触发紧急停堆。"
    ]
    SOURCES = ["技术规格书 > 第3章 > 3.2 反应堆保护系统"]

    def test_grounded_answer_passes(self):
        res = verify_groundedness(
            "根据技术规格书第3章，反应堆保护系统紧急停堆整定值为 15.5 MPa，达到整定值后自动触发紧急停堆。",
            self.CHUNKS, self.SOURCES,
            min_coverage=0.35, min_numeric_support=0.8,
        )
        self.assertTrue(res.grounded, res.to_dict())
        self.assertEqual(res.reason, "ok")
        self.assertTrue(res.cited_sources)
        self.assertEqual(res.unsupported_numbers, [])

    def test_hallucinated_number_is_rejected(self):
        res = verify_groundedness(
            "根据技术规格书第3章，反应堆保护系统紧急停堆整定值为 99.9 MPa。",
            self.CHUNKS, self.SOURCES,
            min_coverage=0.35, min_numeric_support=0.8,
        )
        self.assertFalse(res.grounded)
        self.assertIn("unsupported_numbers", res.reason)
        self.assertIn("99.9", res.unsupported_numbers)

    def test_unrelated_answer_low_coverage(self):
        res = verify_groundedness("今天天气不错，适合出去散步。", self.CHUNKS, self.SOURCES,
                                  min_coverage=0.35, min_numeric_support=0.8)
        self.assertFalse(res.grounded)
        self.assertIn("low_coverage", res.reason)

    def test_no_reference_cannot_be_grounded(self):
        res = verify_groundedness("任何回答", [], self.SOURCES)
        self.assertFalse(res.grounded)
        self.assertEqual(res.reason, "no_reference")

    def test_empty_answer_rejected(self):
        res = verify_groundedness("   ", self.CHUNKS, self.SOURCES)
        self.assertFalse(res.grounded)
        self.assertEqual(res.reason, "answer_too_short")

    def test_to_dict_shape(self):
        res = verify_groundedness("紧急停堆整定值为 15.5 MPa", self.CHUNKS, self.SOURCES,
                                  min_coverage=0.0, min_numeric_support=0.0)
        d = res.to_dict()
        for key in ("grounded", "score", "coverage", "numeric_support",
                    "cited_sources", "unsupported_numbers", "reason"):
            self.assertIn(key, d)
        self.assertIsInstance(res, GroundednessResult)


class TestRoutePolicy(unittest.TestCase):
    def test_normalize_label(self):
        self.assertEqual(normalize_label(" QA "), "qa")
        self.assertEqual(normalize_label("unknown"), "qa")
        self.assertEqual(normalize_label(None), "qa")
        self.assertEqual(normalize_label("OPREPORT"), "opreport")

    def test_clamp_confidence(self):
        self.assertEqual(clamp_confidence(1.7), 1.0)
        self.assertEqual(clamp_confidence(-0.2), 0.0)
        self.assertEqual(clamp_confidence("bad"), 0.0)
        self.assertEqual(clamp_confidence(float("nan")), 0.0)

    def test_low_confidence_goes_clarify(self):
        label, conf, reason = resolve_route_policy("opreport", 0.42, "用户提到报告", threshold=0.6)
        self.assertEqual(label, "clarify")
        self.assertAlmostEqual(conf, 0.42)
        self.assertIn("置信度不足", reason)

    def test_high_confidence_keeps_label(self):
        label, _, _ = resolve_route_policy("opreport", 0.9, "ok", threshold=0.6)
        self.assertEqual(label, "opreport")

    def test_explicit_clarify_kept(self):
        label, _, _ = resolve_route_policy("clarify", 0.1, "不明确", threshold=0.6)
        self.assertEqual(label, "clarify")


class TestPromptRegistry(unittest.TestCase):
    def test_register_get_snapshot(self):
        spec = register_prompt("unit.test.prompt", "1", "answer {q}")
        self.assertIsInstance(spec, PromptSpec)
        self.assertEqual(len(spec.fingerprint), 12)
        self.assertEqual(get_prompt("unit.test.prompt").version, "1")

    def test_same_version_changed_content_raises(self):
        register_prompt("unit.test.prompt.bump", "1", "v1 text")
        with self.assertRaises(ValueError):
            register_prompt("unit.test.prompt.bump", "1", "v1 text changed")
        spec2 = register_prompt("unit.test.prompt.bump", "2", "v2 text")
        self.assertEqual(spec2.version, "2")

    def test_builtin_prompts_registered(self):
        # qa.prompts 纯标准库，可直接导入并完成注册
        import backend.agents.qa.prompts  # noqa: F401
        spec = get_prompt("qa.rag_answer")
        self.assertEqual(spec.version, "1")
        self.assertEqual(len(spec.fingerprint), 12)
        self.assertEqual(get_prompt("qa.rag_repair").version, "1")


class TestTraceHardening(unittest.TestCase):
    def test_set_span_attribute_on_current_span(self):
        from backend.core.observability import set_span_attribute, trace_span, get_tracer

        with trace_span("outer") as outer:
            set_span_attribute("prompt.version", "1")
            with trace_span("inner") as inner:
                set_span_attribute("groundedness.grounded", True)
            trace_id = outer.trace_id

        trace = get_tracer().get_trace(trace_id)
        by_id = {s["span_id"]: s for s in trace["spans"]}
        self.assertEqual(by_id[outer.span_id]["attributes"].get("prompt.version"), "1")
        self.assertEqual(by_id[inner.span_id]["attributes"].get("groundedness.grounded"), True)

    def test_trace_attribute_not_overwritten(self):
        from backend.core.observability import (
            get_tracer, reset_trace_id, set_trace_attribute, set_trace_id, trace_span,
        )

        token = set_trace_id("audit-tenant-fixed")
        try:
            set_trace_attribute("tenant_id", "tenant_a")
            set_trace_attribute("tenant_id", "tenant_b")     # 不允许被后写者覆盖
            self.assertEqual(get_tracer().get_trace("audit-tenant-fixed")["attributes"]["tenant_id"], "tenant_a")
        finally:
            reset_trace_id(token)

    def test_resolve_trace_id_validates_header(self):
        try:
            from backend.core.middleware import resolve_trace_id
        except Exception as exc:  # 缺 pydantic-settings 等轻量依赖
            self.skipTest(f"middleware deps not installed: {exc}")
        self.assertEqual(resolve_trace_id("abc12345"), "abc12345")
        self.assertEqual(resolve_trace_id(" trace-ABC_123 "), "trace-ABC_123")
        for bad in ("short", "x" * 65, "bad id with space", "<script>", ""):
            got = resolve_trace_id(bad)
            self.assertNotEqual(got, bad)
            self.assertTrue(got.isalnum())


class TestAuditHashChain(unittest.TestCase):
    def test_hash_chain_deterministic_and_tamper_evident(self):
        try:
            from backend.core.audit import GENESIS_HASH, compute_entry_hash
        except Exception as exc:
            self.skipTest(f"audit deps not installed: {exc}")

        h0 = compute_entry_hash(GENESIS_HASH, tenant_id="t1", user_id="u1",
                                event="auth.login_ok", resource="alice",
                                detail={"role": "operator"})
        h1 = compute_entry_hash(h0, tenant_id="t1", user_id="u1",
                                event="opreport.upload", resource="r1",
                                detail={"size_bytes": 1024})
        self.assertEqual(len(h0), 64)
        self.assertEqual(h0, compute_entry_hash(GENESIS_HASH, tenant_id="t1", user_id="u1",
                                                event="auth.login_ok", resource="alice",
                                                detail={"role": "operator"}))
        tampered = compute_entry_hash(h0, tenant_id="t1", user_id="u1",
                                      event="opreport.upload", resource="r1",
                                      detail={"size_bytes": 1025})
        self.assertNotEqual(h1, tampered)


if __name__ == "__main__":
    unittest.main()
