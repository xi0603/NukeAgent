# backend/core/paths.py
# 路径解析工具：配置里的相对路径统一相对「项目根目录」（backend 的上一级）解析，
# 而不是相对当前工作目录或 backend/ 目录——避免 Docker 里挂载 /app/models 却去找 /app/backend/models。

from __future__ import annotations

import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def resolve_project_path(path: str) -> str:
    """相对路径 → 项目根下的绝对路径；绝对路径原样返回。"""
    if not path:
        return path
    if os.path.isabs(path):
        return path
    return os.path.normpath(os.path.join(PROJECT_ROOT, path))
