"""SQLite v2 领域服务：封装 V2Store，供路由与测试调用。"""
from __future__ import annotations

from typing import Any

from app.v2.store import V2Store


class LeaseV2Service:
    """租约轮次、撤回幂等、死信接管与交接依据的应用服务。"""

    def __init__(self, store: V2Store):
        self.store = store

    # 迁移
    def migration_status(self) -> dict[str, Any]:
        return self.store.migration_status()

    def run_migration(self) -> dict[str, Any]:
        return self.store.migrate_legacy()

    def reconcile(self) -> dict[str, Any]:
        return self.store.reconcile_legacy()

    # 租约
    def list_leases(self, status: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_leases(status)

    def get_lease(self, lease_no: str, lease_round: int | None = None
                  ) -> dict[str, Any] | None:
        return self.store.get_lease(lease_no, lease_round)

    def revoke(self, lease_no: str, request_id: str,
               reason: str = "租约撤回") -> dict[str, Any]:
        return self.store.revoke_lease(lease_no, request_id, reason=reason)

    def renew(self, lease_no: str, values: dict[str, Any]) -> dict[str, Any]:
        return self.store.renew_lease(
            lease_no,
            task_type=str(values.get("任务类型", "")),
            owner=str(values.get("负责人", "")),
            assigned_at=str(values.get("分配时间", "")),
            expires_at=str(values.get("过期时间", "")),
        )

    # 死信
    def list_deadletters(self, status: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_deadletters(status)

    def get_deadletter(self, identifier: str) -> dict[str, Any] | None:
        return self.store.get_deadletter(identifier)

    def take_over(self, deadletter_ref: str, request_id: str,
                  detail: str = "死信队列接管未完成事项") -> dict[str, Any]:
        return self.store.take_over_deadletter(
            deadletter_ref, request_id, detail=detail)

    # 交接依据 / 事件 / 处置清单
    def evidence(self, lease_no: str, lease_round: int | None = None
                 ) -> dict[str, Any] | None:
        return self.store.active_evidence(lease_no, lease_round)

    def events(self, lease_no: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_events(lease_no)

    def event(self, request_id: str) -> dict[str, Any] | None:
        return self.store.get_event(request_id)

    def dispositions(self) -> list[dict[str, Any]]:
        return self.store.list_dispositions()

    def disposition(self, lease_no: str, lease_round: int | None = None
                    ) -> dict[str, Any] | None:
        return self.store.get_disposition(lease_no, lease_round)
