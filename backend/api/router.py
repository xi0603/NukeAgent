# backend/api/router.py
# API 路由总入口

from fastapi import APIRouter
from backend.api.v1 import (
    auth, qa, safety_exam, opreport, quality_audit, unified_chat, observability,
)  # 子模块

api_router = APIRouter()                              # 总路由

# 把每个子 router 带前缀 + 标签聚合进来
api_router.include_router(auth.router,          prefix="/auth",      tags=["认证"])
api_router.include_router(unified_chat.router,  prefix="/chat",      tags=["AI助手"])   # 统一入口
api_router.include_router(qa.router,            prefix="/qa",        tags=["规程问答"])  # 第 5 章
api_router.include_router(safety_exam.router,          prefix="/safety-exam",      tags=["安全生产月考核"])  # 第 6 章
api_router.include_router(opreport.router,        prefix="/opreport",    tags=["运行报告审查"])  # 第 4 章
api_router.include_router(quality_audit.router, prefix="/audits", tags=["质疑评审与人工复核"])  # 质量闸门
api_router.include_router(observability.router, prefix="/observability", tags=["可观测性"])  # trace / 指标查询