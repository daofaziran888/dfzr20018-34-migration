"""业务路由汇总。

迁移过渡路由包含 /api/migration/** 与 /api/warehouse 下的迁移专用路径，
必须排在通用资源路由之前注册，避免 /api/{module}/{entry_id} 动态路由抢先匹配。
"""
from app.routers import migration, resource

ROUTERS = [migration, resource]
