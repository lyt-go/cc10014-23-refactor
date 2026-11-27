"""业务路由汇总：跨模块固定路径路由先注册，通用资源路由后注册。"""
from __future__ import annotations

from app.routers import cross_module, resource

# cross_module 含 /api/cross-module/... 固定路径，必须排在含
# /api/{module}/{entry_id} 动态路径的 resource 之前。
ROUTERS = [cross_module, resource]
