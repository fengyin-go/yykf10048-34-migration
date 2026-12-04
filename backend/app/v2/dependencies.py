"""v2 服务依赖：进程级单例，允许测试替换为指向临时库的实例。"""
from __future__ import annotations

from app.v2.service import LeaseV2Service
from app.v2.store import V2Store

_service: LeaseV2Service | None = None


def get_lease_v2_service() -> LeaseV2Service:
    global _service
    if _service is None:
        _service = LeaseV2Service(V2Store())
    return _service


def set_lease_v2_service(service: LeaseV2Service | None) -> None:
    """测试夹具用：注入临时库实例，或恢复默认单例。"""
    global _service
    _service = service
