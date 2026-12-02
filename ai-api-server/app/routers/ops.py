"""
GET /metrics — Prometheus text exposition(observability.py / bridge.maintenance)。

公開経路(Caddy 経由)からは見せない: 通すのは
  - サーバー自身からの直接アクセス(同居の Prometheus / node_exporter textfile 等)
  - X-AISB-Admin-Key(AISB_API_ADMIN_KEY)付き
  - Authorization: Bearer <AISB_METRICS_TOKEN>(別ホストの Prometheus 向け。未設定なら無効)
"""
from __future__ import annotations

import hmac
import re
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from app.bridge.runtime import BridgeRuntime
from app.deps import get_bridge
from app.observability import REGISTRY, Gauge
from app.operator_auth import require_operator

router = APIRouter(tags=["ops"])
_STARTED = time.time()


def metrics_access(request: Request) -> None:
    token = os.environ.get("AISB_METRICS_TOKEN", "")
    auth = request.headers.get("authorization", "")
    if token and auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip().encode(), token.encode()):
        return
    try:
        require_operator(request)
    except HTTPException:
        raise HTTPException(status_code=403, detail="forbidden") from None


def _bridge_gauges(bridge: BridgeRuntime) -> None:
    """bridge の状態をスクレイプ時に読むゲージ(初回だけ登録)。"""
    if REGISTRY.get("aisb_backup_enabled") is not None:
        return
    help_ = {
        "aisb_backup_enabled": "1 if scheduled SQLite backup is configured",
        "aisb_backup_last_success_timestamp_seconds": "Unix time of the last verified backup",
        "aisb_backup_last_size_bytes": "Compressed size of the last backup",
        "aisb_backup_last_duration_seconds": "Duration of the last backup including restore verification",
        "aisb_backup_failures_total": "Failed backup attempts (all workers)",
        "aisb_audit_records": "Highest audit sequence number",
        "aisb_audit_chain_ok": "1 if the last audit hash-chain verification passed",
        "aisb_audit_chain_verified_seq": "Audit sequence verified by the last check",
        "aisb_audit_chain_last_verify_timestamp_seconds": "Unix time of the last audit chain verification",
        "aisb_audit_chain_last_full_verify_timestamp_seconds": "Unix time of the last full audit chain verification",
        "aisb_audit_verify_failures_total": "Audit chain verifications that found a break (all workers)",
    }
    cache: dict = {"at": 0.0, "rows": {}}

    def rows(name):
        def collect():
            if time.time() - cache["at"] > 1.0:  # 1 回のスクレイプで DB を1度だけ読む
                cache["rows"], cache["at"] = get_bridge().ops.metric_rows(), time.time()
            return cache["rows"].get(name, [])
        return collect

    for name, h in help_.items():
        REGISTRY.register(Gauge(name, h, collect=rows(name)))

    def drafts():
        b = get_bridge()
        with b.store.lock:
            got = dict(b.store.conn.execute(
                "SELECT status, COUNT(*) FROM a2a_patrol_drafts GROUP BY status").fetchall())
        return [((st,), got.get(st, 0)) for st in sorted({"pending", "approved", "rejected", *got})]

    qcache: dict = {"at": 0.0, "rows": {}}

    def quota(name):
        def collect():
            if time.time() - qcache["at"] > 1.0:
                qcache["rows"], qcache["at"] = get_bridge().limits.metric_rows(), time.time()
            return qcache["rows"].get(name, [])
        return collect

    for name, h in {
        "aisb_quota_used_today": "Billable /mcp and /a2a calls consumed today by subject (all workers)",
        "aisb_quota_limit_per_day": "Configured daily quota by subject",
        "aisb_quota_rejected_today": "Calls rejected today because the daily quota was exhausted",
    }.items():
        REGISTRY.register(Gauge(name, h, ("surface", "kind", "subject"), collect=quota(name)))

    REGISTRY.register(Gauge("aisb_patrol_drafts", "Patrol drafts by status", ("status",), collect=drafts))
    REGISTRY.register(Gauge("aisb_process_start_time_seconds", "Process start time",
                            collect=lambda: [((), _STARTED)]))


@router.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
def metrics(_: None = Depends(metrics_access), bridge: BridgeRuntime = Depends(get_bridge)):
    _bridge_gauges(bridge)
    return PlainTextResponse(REGISTRY.render(), media_type="text/plain; version=0.0.4; charset=utf-8")


@router.get("/api/ops/limits")
def limits_usage(request: Request, day: str | None = None, bridge: BridgeRuntime = Depends(get_bridge)):
    """当日(day=YYYY-MM-DD で過去日)のテナント・Peer 別の使用量と上限。運用キー必須。"""
    require_operator(request)
    if day is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(status_code=422, detail="day must be YYYY-MM-DD")
    lim = bridge.limits
    return {
        "enabled": lim.enabled,
        "day": day or lim.day(),
        "day_tz": lim.tz_name,
        "defaults": {f"{s}.{k}": vars(v) for (s, k), v in lim.defaults.items()},
        "overrides": {f"{s}.{k}.{n}": vars(v) for (s, k, n), v in lim.overrides.items()},
        "usage": lim.usage(day),
    }
