"""Agent 工业级评测框架单元测试（stdlib unittest，可离线跑）"""
import sys
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.eval import checks as eval_checks          # noqa: E402
from backend.eval import judge as eval_judge            # noqa: E402
from backend.eval import metrics as eval_metrics        # noqa: E402
from backend.eval import report as eval_report          # noqa: E402
from backend.eval import runner as eval_runner          # noqa: E402


class TestEvalMetrics(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(eval_metrics.accuracy([1, 1, 0, 0], [1, 0, 0, 0]), 0.75)
        p, r, f1 = eval_metrics.precision_recall_f1([1, 1, 0, 0], [1, 0, 0, 0], positive=1)
        self.assertAlmostEqual(p, 1.0)
        self.assertAlmostEqual(r, 0.5)
        self.assertAlmostEqual(f1, 2 / 3)

    def test_retrieval(self):
        self.assertEqual(eval_metrics.recall_at_k(["a", "b", "c"], ["b", "z"], 2), 0.5)
        self.assertEqual(eval_metrics.hit_at_k(["a", "b"], ["b"], 2), 1)
        self.assertAlmostEqual(eval_metrics.mrr(["a", "b", "c"], ["c"]), 1 / 3)
        self.assertGreater(eval_metrics.ndcg_at_k(["a", "b", "c"], ["a", "c"], 3), 0.0)

    def test_calibration_and_stats(self):
        self.assertEqual(eval_metrics.ece([1.0] * 4, [True] * 4), 0.0)
        self.assertGreater(eval_metrics.ece([0.9, 0.9], [False, False]), 0.5)
        stats = eval_metrics.latency_stats([10, 20, 30, 40, 50])
        self.assertEqual(stats["p50"], 30)
        lo, hi = eval_metrics.bootstrap_ci([1, 1, 0, 1, 0])
        self.assertLessEqual(lo, 0.6)
        self.assertGreaterEqual(hi, 0.6)
        self.assertEqual(eval_metrics.cohen_kappa([1, 1, 0, 0], [1, 1, 0, 0]), 1.0)
        self.assertGreater(eval_metrics.pass_at_k(10, 5, 2), 0.5)


class TestEvalChecks(unittest.TestCase):
    def test_all_check_types(self):
        out = {"answer": "根据技术规格书，紧急停堆整定值为 15.5MPa",
               "sources": ["技术规格书 > 第3章"], "answer_mode": "rag",
               "score": 9, "refused": False, "items": [1, 2, 3],
               "nested": {"v": 1}}
        specs = [
            {"type": "equals", "field": "answer_mode", "value": "rag"},
            {"type": "in", "field": "answer_mode", "values": ["rag", "general"]},
            {"type": "contains_all", "field": "answer", "values": ["技术规格书", "整定值"]},
            {"type": "contains_any", "field": "answer", "values": ["不存在的词", "整定值"]},
            {"type": "not_contains", "field": "answer", "values": ["可能"]},
            {"type": "source_hit", "field": "sources", "values": ["技术规格书"]},
            {"type": "numeric_range", "field": "score", "min": 8, "max": 10},
            {"type": "min_length", "field": "answer", "value": 5},
            {"type": "list_min_length", "field": "items", "value": 3},
            {"type": "falsy", "field": "refused"},
            {"type": "truthy", "field": "answer"},
            {"type": "regex", "field": "answer", "pattern": r"\d+\.\d+MPa"},
            {"type": "equals", "field": "nested.v", "value": 1},
        ]
        res = eval_checks.evaluate_checks(out, specs)
        self.assertTrue(res["passed"], res["details"])
        self.assertEqual(res["passed_count"], len(specs))


class TestEvalJudge(unittest.TestCase):
    def test_parse_and_normalize(self):
        import json
        sample = json.dumps({
            "faithfulness": {"score": 5, "reason": "ok"},
            "relevance": {"score": 4, "reason": "ok"},
            "completeness": {"score": 4, "reason": "ok"},
            "citation": {"score": 4, "reason": "ok"},
        })
        judged = eval_judge.parse_judge_response("```json\n" + sample + "\n```")
        self.assertIsNotNone(judged)
        self.assertAlmostEqual(eval_judge.normalize_judge_score(judged), 0.8125)
        self.assertTrue(eval_judge.judge_pass(judged, threshold=4))
        self.assertIsNone(eval_judge.parse_judge_response("not json"))
        self.assertEqual(eval_judge.resolve_pairwise("A", "B"), "A")
        self.assertEqual(eval_judge.resolve_pairwise("A", "A"), "TIE")


class TestEvalRunnerAndReport(unittest.TestCase):
    def test_runner_and_gate(self):
        cases = [
            {"case_id": "t1", "category": "a", "difficulty": "easy", "input": "q1",
             "checks": [{"type": "equals", "field": "answer_mode", "value": "rag"}],
             "mock_output": {"answer_mode": "rag", "latency_ms": 100, "tokens": 50}},
            {"case_id": "t2", "category": "a", "difficulty": "hard", "input": "q2",
             "checks": [{"type": "equals", "field": "answer_mode", "value": "rag"}],
             "mock_output": {"answer_mode": "general", "latency_ms": 50, "tokens": 20}},
        ]
        rep = eval_runner.run_suite(cases, eval_runner.MockTarget(), suite="demo")
        self.assertEqual(rep["total"], 2)
        self.assertEqual(rep["passed"], 1)
        self.assertEqual(rep["pass_rate"], 0.5)
        self.assertEqual(len(rep["failures"]), 1)
        gate = eval_report.apply_gate([rep], {"demo": {"pass_rate": 0.8}})
        self.assertFalse(gate[0]["ok"])
        md = eval_report.render_markdown([rep], meta={"mode": "offline"}, gate_results=gate)
        self.assertIn("NukeAgent", md)
        self.assertIn("FAIL", md)

    def test_repo_datasets_load(self):
        ds = Path(ROOT) / "backend" / "eval" / "datasets"
        for name in ["qa", "routing", "safety_exam", "opreport", "interview", "guardrail"]:
            cases = eval_runner.load_cases(str(ds / f"{name}.jsonl"))
            self.assertGreater(len(cases), 0)
            for c in cases:
                self.assertIn("case_id", c)
                self.assertIn("checks", c)
                self.assertIn("mock_output", c)


if __name__ == "__main__":
    unittest.main()
