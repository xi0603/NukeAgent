"""MCP 鉴权 / 重试白名单 / 持久化 job 队列 单元测试。

- MCP 鉴权：纯标准库，必跑
- 重试策略 / job_queue：依赖 pydantic-settings/sqlalchemy（见 requirements-ci.txt），缺依赖自动跳过
"""
import asyncio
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

from backend.mcp.auth import MCPAuthMiddleware  # noqa: E402

RES_DEPS_ERROR = None
try:
    from backend.core import retry as retry_mod
    from backend.core import job_queue
except Exception as exc:
    RES_DEPS_ERROR = exc
    HAS_RES_DEPS = False
else:
    HAS_RES_DEPS = True


class TestMCPAuthMiddleware(unittest.TestCase):
    @staticmethod
    def _run(token_expected, headers):
        called = {"n": 0}
        sent = []

        async def inner(scope, receive, send):
            called["n"] += 1

        async def send(msg):
            sent.append(msg)

        mw = MCPAuthMiddleware(inner, lambda: token_expected)
        asyncio.run(mw({"type": "http", "headers": headers}, None, send))
        return called["n"], sent

    def test_open_when_token_not_configured(self):
        n, _ = self._run("", [])
        self.assertEqual(n, 1)

    def test_rejects_missing_or_wrong_token(self):
        n, sent = self._run("s3cret", [])
        self.assertEqual(n, 0)
        self.assertEqual(sent[0]["status"], 401)
        n, _ = self._run("s3cret", [(b"x-mcp-token", b"wrong")])
        self.assertEqual(n, 0)

    def test_accepts_header_or_bearer(self):
        n, _ = self._run("s3cret", [(b"x-mcp-token", b"s3cret")])
        self.assertEqual(n, 1)
        n, _ = self._run("s3cret", [(b"authorization", b"Bearer s3cret")])
        self.assertEqual(n, 1)


@unittest.skipUnless(HAS_RES_DEPS, f"resilience deps not installed: {RES_DEPS_ERROR}")
class TestRetryPolicy(unittest.TestCase):
    def test_unknown_exception_is_not_retried(self):
        calls = {"n": 0}

        @retry_mod.with_retry(agent_type="qa")
        async def buggy():
            calls["n"] += 1
            raise ValueError("program bug")

        with self.assertRaises(ValueError):
            asyncio.run(buggy())
        self.assertEqual(calls["n"], 1)

    def test_retryable_exhausted_returns_agent_fallback(self):
        old = list(retry_mod.RETRY_DELAYS)
        retry_mod.RETRY_DELAYS[:] = [0.0, 0.0]
        try:
            calls = {"n": 0}

            @retry_mod.with_retry(agent_type="qa")
            async def always_down():
                calls["n"] += 1
                raise retry_mod.LLMAPIError("down")

            result = asyncio.run(always_down())
            self.assertEqual(calls["n"], 3)
            self.assertTrue(result["fallback_used"])
            self.assertIn("知识库", result["content"])
        finally:
            retry_mod.RETRY_DELAYS[:] = old

    def test_fallback_message_by_agent(self):
        self.assertIn("运行报告", retry_mod.fallback_message("opreport"))
        self.assertIn("服务暂时不可用", retry_mod.fallback_message("unknown"))

    def test_openai_exceptions_are_classified_retryable(self):
        FakeTimeout = type("APITimeoutError", (Exception,), {"__module__": "openai"})
        FakeRate = type("RateLimitError", (Exception,), {"__module__": "openai"})
        FakeConn = type("APIConnectionError", (Exception,), {"__module__": "openai"})
        self.assertTrue(retry_mod.is_retryable_error(FakeTimeout("timeout")))
        self.assertTrue(retry_mod.is_retryable_error(FakeRate("429")))
        self.assertTrue(retry_mod.is_retryable_error(FakeConn("conn")))
        self.assertFalse(retry_mod.is_retryable_error(ValueError("program bug")))
        self.assertFalse(retry_mod.is_retryable_error(KeyError("missing")))

    def test_retry_triggers_on_openai_timeout(self):
        old = list(retry_mod.RETRY_DELAYS)
        retry_mod.RETRY_DELAYS[:] = [0.0, 0.0]
        FakeTimeout = type("APITimeoutError", (Exception,), {"__module__": "openai"})
        calls = {"n": 0}

        @retry_mod.with_retry(agent_type="qa")
        async def flaky_openai():
            calls["n"] += 1
            if calls["n"] < 3:
                raise FakeTimeout("upstream timeout")
            return "ok"

        try:
            self.assertEqual(asyncio.run(flaky_openai()), "ok")
            self.assertEqual(calls["n"], 3)
        finally:
            retry_mod.RETRY_DELAYS[:] = old

    def test_before_retry_hook_called_and_retry_succeeds(self):
        old = list(retry_mod.RETRY_DELAYS)
        retry_mod.RETRY_DELAYS[:] = [0.0, 0.0]
        calls = {"n": 0}
        hooks = {"n": 0}

        def hook():
            hooks["n"] += 1

        @retry_mod.with_retry(agent_type="qa", before_retry=hook)
        async def flaky():
            calls["n"] += 1
            if calls["n"] < 2:
                raise retry_mod.LLMAPIError("transient")
            return "ok"

        try:
            self.assertEqual(asyncio.run(flaky()), "ok")
            self.assertEqual(calls["n"], 2)
            self.assertEqual(hooks["n"], 1)
        finally:
            retry_mod.RETRY_DELAYS[:] = old


@unittest.skipUnless(HAS_RES_DEPS, f"resilience deps not installed: {RES_DEPS_ERROR}")
class TestJobQueueLogic(unittest.TestCase):
    def test_decode_payload(self):
        self.assertEqual(job_queue._decode_payload({"a": 1}), {"a": 1})
        self.assertEqual(job_queue._decode_payload('{"a": 1}'), {"a": 1})
        self.assertEqual(job_queue._decode_payload("not json"), {})
        self.assertEqual(job_queue._decode_payload(None), {})

    def test_inline_job_runs_handler(self):
        seen = {}

        async def handler(payload, meta):
            seen["payload"] = payload
            seen["meta"] = meta

        job_queue.register_job_handler("test.kind", handler)

        async def main():
            job_queue._run_inline_job("test.kind", {"x": 1}, "tenant_x", "op_1")
            await asyncio.sleep(0.05)

        asyncio.run(main())
        self.assertEqual(seen["payload"], {"x": 1})
        self.assertEqual(seen["meta"]["tenant_id"], "tenant_x")
        self.assertEqual(seen["meta"]["operator_id"], "op_1")


if __name__ == "__main__":
    unittest.main()
