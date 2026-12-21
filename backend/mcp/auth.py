# backend/mcp/auth.py
# MCP 子应用鉴权中间件：
#   /mcp/kb 与 /mcp/web-search 是内部工具端点，不能裸奔（否则可跨租户读知识库、白嫖搜索 key）。
#   配置 MCP_API_TOKEN 后，调用方必须带 X-MCP-Token: <token>（或 Authorization: Bearer <token>）。
#   未配置 token（本地开发）时放行，并在应用启动日志里告警。
#
# 自测：python backend/mcp/auth.py

from __future__ import annotations

import json
import secrets
from typing import Callable, Optional


class MCPAuthMiddleware:
    """纯 ASGI 中间件：不依赖 FastAPI/Starlette，可直接包在 streamable_http_app 外层。"""

    def __init__(self, app, token_getter: Callable[[], str]):
        self.app = app
        self._token_getter = token_getter

    @staticmethod
    def _extract_token(headers: list) -> str:
        h = {k.lower(): v for k, v in (headers or [])}
        token = (h.get(b"x-mcp-token") or b"").decode("latin-1").strip()
        if token:
            return token
        auth = (h.get(b"authorization") or b"").decode("latin-1").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        expected = (self._token_getter() or "").strip()
        if expected:
            supplied = self._extract_token(scope.get("headers") or [])
            if not supplied or not secrets.compare_digest(supplied, expected):
                body = json.dumps(
                    {"error": {"code": -32001, "message": "unauthorized: invalid or missing MCP token"}}
                ).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                return

        await self.app(scope, receive, send)


def wrap_mcp_app(app, token_getter: Callable[[], str]):
    """给 MCP ASGI 子应用套上鉴权中间件。"""
    return MCPAuthMiddleware(app, token_getter)


if __name__ == "__main__":
    import asyncio

    calls = []

    async def dummy_app(scope, receive, send):
        calls.append(scope.get("type"))

    async def run_case(token_expected: str, headers: list):
        called = {"n": 0}

        async def _app(scope, receive, send):
            called["n"] += 1

        async def _send(msg):
            calls.append(msg["type"])

        mw = MCPAuthMiddleware(_app, lambda: token_expected)
        scope = {"type": "http", "headers": headers}
        await mw(scope, None, _send)
        return called["n"]

    # 未配置 token → 放行
    assert asyncio.run(run_case("", [])) == 1
    # 配置了 token：无头拒绝、错 token 拒绝、正确 token 放行
    assert asyncio.run(run_case("s3cret", [])) == 0
    assert asyncio.run(run_case("s3cret", [(b"x-mcp-token", b"wrong")])) == 0
    assert asyncio.run(run_case("s3cret", [(b"x-mcp-token", b"s3cret")])) == 1
    assert asyncio.run(run_case("s3cret", [(b"authorization", b"Bearer s3cret")])) == 1
    print("mcp auth self-test passed ✅")
