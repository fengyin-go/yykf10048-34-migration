"""SQLite v2 路由：迁移、租约轮次、撤回/接管幂等与交接依据查询。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.v2.dependencies import get_lease_v2_service

router = APIRouter(prefix="/api/v2", tags=["SQLite v2 租约"])


class RevokePayload(BaseModel):
    request_id: str = Field(..., min_length=1)
    reason: str = "租约撤回"
    lease_round: int | None = None


class TakeoverPayload(BaseModel):
    request_id: str = Field(..., min_length=1)
    detail: str = "死信队列接管未完成事项"


class RenewPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


def _service():
    return get_lease_v2_service()


@router.get("/migration")
def migration_status() -> dict[str, Any]:
    return _service().migration_status()


@router.post("/migration")
def run_migration() -> dict[str, Any]:
    return _service().run_migration()


@router.post("/migration/reconcile")
def reconcile() -> dict[str, Any]:
    """切换交叠后对账：补迁旧进程迟到写入的旧记录。"""
    return _service().reconcile()


@router.get("/leases")
def list_leases(status: str | None = None) -> dict[str, Any]:
    items = _service().list_leases(status)
    return {"items": items, "total": len(items)}


@router.get("/leases/{lease_no}")
def get_lease(lease_no: str, lease_round: int | None = None) -> dict[str, Any]:
    lease = _service().get_lease(lease_no, lease_round)
    if lease is None:
        raise HTTPException(status_code=404, detail=f"租约 {lease_no} 不存在")
    return lease


@router.post("/leases/{lease_no}/revoke")
def revoke_lease(lease_no: str, payload: RevokePayload) -> dict[str, Any]:
    """撤回（幂等）：同 request_id 重放同一结果，绝不产生第二笔死信。"""
    return _service().revoke(lease_no, payload.request_id, reason=payload.reason)


@router.post("/leases/{lease_no}/rounds")
def renew_lease(lease_no: str, payload: RenewPayload) -> dict[str, Any]:
    return _service().renew(lease_no, payload.values)


@router.get("/deadletters")
def list_deadletters(status: str | None = None) -> dict[str, Any]:
    items = _service().list_deadletters(status)
    return {"items": items, "total": len(items)}


@router.get("/deadletters/{ref}")
def get_deadletter(ref: str) -> dict[str, Any]:
    """按原编号（或主键）查回死信，迁移前后一一对应。"""
    deadletter = _service().get_deadletter(ref)
    if deadletter is None:
        raise HTTPException(status_code=404, detail=f"死信 {ref} 不存在或已归档")
    return deadletter


@router.post("/deadletters/{ref}/takeover")
def take_over(ref: str, payload: TakeoverPayload) -> dict[str, Any]:
    """凭同一版 active 交接依据接管，结果回写租约处置清单。"""
    return _service().take_over(ref, payload.request_id, detail=payload.detail)


@router.get("/evidence/{lease_no}")
def get_evidence(lease_no: str, lease_round: int | None = None) -> dict[str, Any]:
    evidence = _service().evidence(lease_no, lease_round)
    if evidence is None:
        raise HTTPException(
            status_code=404,
            detail=f"租约 {lease_no} 没有 active 交接依据，无法确认接管",
        )
    return evidence


@router.get("/events")
def list_events(lease_no: str | None = None) -> dict[str, Any]:
    items = _service().events(lease_no)
    return {"items": items, "total": len(items)}


@router.get("/events/{request_id}")
def get_event(request_id: str) -> dict[str, Any]:
    event = _service().event(request_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"请求 {request_id} 未受理或不存在")
    return event


@router.get("/dispositions")
def list_dispositions() -> dict[str, Any]:
    items = _service().dispositions()
    return {"items": items, "total": len(items)}


@router.get("/dispositions/{lease_no}")
def get_disposition(lease_no: str, lease_round: int | None = None) -> dict[str, Any]:
    disposition = _service().disposition(lease_no, lease_round)
    if disposition is None:
        raise HTTPException(status_code=404, detail=f"租约 {lease_no} 暂无处置记录")
    return disposition
