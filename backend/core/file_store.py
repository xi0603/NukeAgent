# backend/core/file_store.py
# 上传文件本地落盘（可配置目录，默认项目根 ./uploads；容器部署挂共享卷 /app/uploads）
#
# 目的：不再把 /tmp 路径塞进共享 DB 任务队列的 payload（多实例/容器重启后 worker 找不到文件）。
# 任务 payload 只存业务 ID（submission_id / review_id），worker 用确定性路径自行拼出文件位置。

from __future__ import annotations

import os

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def upload_root() -> str:
    raw = "./uploads"
    try:
        from backend.config import get_settings
        raw = getattr(get_settings(), "upload_dir", "./uploads") or "./uploads"
    except Exception:
        raw = os.environ.get("UPLOAD_DIR", "./uploads")
    if os.path.isabs(raw):
        return raw
    return os.path.normpath(os.path.join(_PROJECT_ROOT, raw))


def _target_path(kind: str, resource_id: str, ext: str) -> str:
    directory = os.path.join(upload_root(), kind)
    os.makedirs(directory, exist_ok=True, mode=0o700)
    return os.path.join(directory, f"{resource_id}{ext}")


def save_upload(kind: str, resource_id: str, data: bytes, ext: str) -> str:
    """原子写入上传文件（0600 权限），返回绝对路径。"""
    path = _target_path(kind, resource_id, ext)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return path


def path_for(kind: str, resource_id: str, ext: str) -> str:
    """按业务 ID 推导上传文件路径（不依赖 DB payload 中的路径）。"""
    return _target_path(kind, resource_id, ext)


def delete_upload(kind: str, resource_id: str, ext: str) -> None:
    path = _target_path(kind, resource_id, ext)
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
