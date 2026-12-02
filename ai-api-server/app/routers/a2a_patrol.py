"""
/api/a2a/patrol — A2A 主动巡检与 HITL 审批草稿 API (bridge_admin 专用)。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.bridge.acl import Principal
from app.bridge.query_catalog import QueryError
from app.bridge.runtime import BridgeRuntime
from app.deps import get_bridge
from app.routers.bridge import admin_dep

router = APIRouter(prefix="/api/a2a/patrol", tags=["a2a-patrol"])


class PatrolRunRequest(BaseModel):
    query_id: str = Field(min_length=1, max_length=100)
    args: dict[str, Any] = Field(default_factory=dict)
    threshold_rows: int = Field(default=1, ge=1, le=1000)
    peer: str | None = Field(default=None, max_length=100)
    peer_question: str | None = Field(default=None, max_length=1000)
    proposed_action: str | None = Field(default=None, max_length=100)
    proposed_params: dict[str, Any] = Field(default_factory=dict)


class PatrolDecisionRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    note: str = Field(default="", max_length=300)


@router.post("/run")
async def run_patrol(
    body: PatrolRunRequest,
    p: Principal = Depends(admin_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    try:
        return await bridge.patrol.run_patrol(
            bridge,
            p,
            query_id=body.query_id,
            args=body.args,
            threshold_rows=body.threshold_rows,
            peer=body.peer,
            peer_question=body.peer_question,
            proposed_action=body.proposed_action,
            proposed_params=body.proposed_params,
        )
    except QueryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.get("/drafts")
def list_drafts(
    status: str | None = Query(default=None, pattern="^(pending|approved|rejected)$"),
    _: Principal = Depends(admin_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    return {"drafts": bridge.patrol.list_drafts(status=status)}


@router.get("/schedules")
def list_schedules(
    _: Principal = Depends(admin_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    return {"schedules": bridge.patrol.schedule_status()}


@router.post("/drafts/{draft_id}/decision")
def decide_draft(
    draft_id: str,
    body: PatrolDecisionRequest,
    p: Principal = Depends(admin_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    draft = bridge.patrol.decide_draft(bridge, p, draft_id, body.decision, body.note)
    if draft is None:
        raise HTTPException(status_code=404, detail="pending patrol draft not found")
    return {"draft": draft.to_dict()}
