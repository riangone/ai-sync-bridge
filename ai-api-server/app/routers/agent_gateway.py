"""
/api/agent-gateway/v1 — 外部の Agent 実装が使う「Agent ゲートウェイ」(鑑権・脱敏・限流・審批・監査)。

  GET  /api/agent-gateway/v1/health    公開。有効かどうかと版
  POST /api/agent-gateway/v1/inspect   [テナントキー] 1 通を判定して {decision, text, findings, approval_required, audit}
  GET  /api/agent-gateway/v1/audit     [テナントキー] 自テナントの判定記録(ref で絞り込み)+ チェーン検証結果

テナントキー: 環境変数 AISB_AGENT_GATEWAY_KEYS="tenant:key,..."(ops/secrets/a2a.env から読み込む)。
キーが 1 つも無ければ 503(無効)。詳細は app/bridge/agent_gateway.py。
"""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.bridge.agent_gateway import VERSION, Gateway, GatewayAuthError, audit_detail
from app.bridge.quota import Subject
from app.bridge.runtime import BridgeRuntime
from app.deps import get_bridge

router = APIRouter(prefix="/api/agent-gateway/v1", tags=["agent-gateway"])
AUDIT_KIND = "agent_gw.inspect"


@lru_cache(maxsize=1)
def get_gateway() -> Gateway:
    return Gateway.from_env()


class InspectIn(BaseModel):
    direction: Literal["in", "out"]
    peer: str = Field(min_length=1, max_length=200)
    peer_trust: Literal["trusted", "new", "external", "unsigned"] = "trusted"
    op: str = Field(default="", max_length=24)
    text: str = Field(default="", max_length=2000)
    amount: int | None = Field(default=None, ge=0, le=100_000_000)
    secret_values: list[int] = Field(default_factory=list, max_length=50)
    secret_terms: list[str] = Field(default_factory=list, max_length=50)
    allow_values: list[int] = Field(default_factory=list, max_length=20)
    ref: str = Field(default="", max_length=80, pattern=r"^[A-Za-z0-9_.:\-]*$")


def _err(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


def _tenant(request: Request, gw: Gateway) -> str | JSONResponse:
    if not gw.keys:
        return _err(503, "disabled", "agent gateway is not configured")
    try:
        return gw.tenant_for(request.headers.get("authorization", ""))
    except GatewayAuthError:
        return _err(401, "unauthorized", "valid tenant key required")


@router.get("/health")
def health(gw: Gateway = Depends(get_gateway)):
    return {"ok": True, "enabled": bool(gw.keys), "version": VERSION}


@router.post("/inspect")
def inspect(inp: InspectIn, request: Request, gw: Gateway = Depends(get_gateway),
            bridge: BridgeRuntime = Depends(get_bridge)):
    tenant = _tenant(request, gw)
    if isinstance(tenant, JSONResponse):
        return tenant
    req = inp.model_dump()
    lim = bridge.limits.check("a2a", [Subject("tenant", f"gw:{tenant}"), Subject("peer", f"gw:{tenant}:{inp.peer}")],
                              calls=1, billable=1)
    if not lim.allowed:
        receipt = bridge.audit.append_receipt(AUDIT_KIND, f"gw:{tenant}", ref=inp.ref or None, detail={
            "tenant": tenant, "direction": inp.direction, "peer": inp.peer, "decision": "rate_limited",
            "limit": lim.as_error_data()})
        return JSONResponse({"decision": "rate_limited", "text": "", "findings": [], "approval_required": False,
                             "reason": lim.message, "audit": receipt, "gateway": VERSION},
                            status_code=429, headers=lim.headers())
    res = gw.inspect(tenant, req)
    receipt = bridge.audit.append_receipt(AUDIT_KIND, f"gw:{tenant}", ref=inp.ref or None,
                                          detail=audit_detail(tenant, req, res))
    return {**res, "audit": receipt, "gateway": VERSION}


@router.get("/audit")
def audit(request: Request, ref: str = Query(default="", max_length=80, pattern=r"^[A-Za-z0-9_.:\-]*$"),
          limit: int = Query(default=100, ge=1, le=500), gw: Gateway = Depends(get_gateway),
          bridge: BridgeRuntime = Depends(get_bridge)):
    tenant = _tenant(request, gw)
    if isinstance(tenant, JSONResponse):
        return tenant
    rows = bridge.audit.by_ref(ref, limit=limit) if ref else bridge.audit.query(kind=AUDIT_KIND, limit=limit)
    mine = [{"seq": r["seq"], "ts": r["ts"], "ref": r["ref"], "hash": r["hash"], "prev_hash": r["prev_hash"],
             "detail": r["detail"]}
            for r in rows if r["kind"] == AUDIT_KIND and r["actor"] == f"gw:{tenant}"]
    chain = bridge.audit.verify()
    return {"tenant": tenant, "entries": mine, "chain": {"ok": bool(chain.get("ok")), "checked": chain.get("checked")}}
