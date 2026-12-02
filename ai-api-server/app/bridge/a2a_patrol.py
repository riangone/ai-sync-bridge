"""
A2A 主动巡检与 HITL 审批草稿引擎 (PatrolEngine)。

将 AI-Sync Bridge 从“被动问答”升级为“主动业务协作”：
  1. 异常检测: 执行只读 Query Catalog 查询（或检索），按阈值规则识别业务异常（如逾期账款、低库存、交期延误）。
  2. 联邦研判: 可选向已授权的 A2A Peer (CRM / Logistics) 发起跨系统研判查询，汇总证据。
  3. HITL 草稿: 生成待人类审批的操作草稿 (PatrolDraft)，绝不绕过人工审批直接写入旧系统。
  4. 全链路审计: 巡检执行、草稿生成、人工批准/驳回均写入防篡改 AuditLog。
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from app.bridge.acl import Principal
from app.bridge.runtime import BridgeRuntime


@dataclass
class PatrolDraft:
    draft_id: str
    created_at: float
    created_by: str
    query_id: str
    anomaly_count: int
    summary: str
    evidence: list[dict[str, Any]] = field(default_factory=list)
    peer_context: dict[str, Any] | None = None
    proposed_peer: str | None = None
    proposed_action: str | None = None
    proposed_params: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"  # pending | approved | rejected
    decided_by: str | None = None
    decided_at: float | None = None
    decision_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PatrolEngine:
    def __init__(self, max_drafts: int = 200) -> None:
        self._lock = threading.RLock()
        self._drafts: dict[str, PatrolDraft] = {}
        self._max_drafts = max_drafts

    def list_drafts(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._drafts.values())
        if status:
            items = [d for d in items if d.status == status]
        items.sort(key=lambda d: d.created_at, reverse=True)
        return [d.to_dict() for d in items]

    def get_draft(self, draft_id: str) -> PatrolDraft | None:
        with self._lock:
            return self._drafts.get(draft_id)

    async def run_patrol(
        self,
        bridge: BridgeRuntime,
        principal: Principal,
        *,
        query_id: str,
        args: dict[str, Any] | None = None,
        threshold_rows: int = 1,
        peer: str | None = None,
        peer_question: str | None = None,
        proposed_action: str | None = None,
        proposed_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        res = await bridge.run_query(principal, query_id, args or {})
        rows = list(res.get("rows") or [])
        count = int(res.get("count", len(rows)))

        bridge.audit.append(
            "a2a.patrol.run",
            principal.user_id,
            detail={
                "query_id": query_id,
                "count": count,
                "threshold_rows": threshold_rows,
                "triggered": count >= threshold_rows,
            },
        )

        if count < threshold_rows:
            return {"triggered": False, "count": count, "draft": None}

        peer_ctx: dict[str, Any] | None = None
        if peer and peer_question and bridge.a2a.enabled:
            try:
                peer_ctx = await bridge.a2a.ask_peer(principal, peer, peer_question)
            except Exception as e:  # noqa: BLE001
                peer_ctx = {"error": str(e)}

        draft_id = f"patrol_{secrets.token_hex(6)}"
        summary = f"定型クエリ '{query_id}' で {count} 件の異常候補を検知しました (閾値: {threshold_rows})。"
        draft = PatrolDraft(
            draft_id=draft_id,
            created_at=round(time.time(), 3),
            created_by=principal.user_id,
            query_id=query_id,
            anomaly_count=count,
            summary=summary,
            evidence=rows[:10],
            peer_context=peer_ctx,
            proposed_peer=peer,
            proposed_action=proposed_action,
            proposed_params=dict(proposed_params or {}),
        )
        with self._lock:
            self._drafts[draft_id] = draft
            if len(self._drafts) > self._max_drafts:
                oldest = sorted(self._drafts.values(), key=lambda d: d.created_at)[0]
                self._drafts.pop(oldest.draft_id, None)

        bridge.audit.append(
            "a2a.patrol.draft",
            principal.user_id,
            ref=draft_id,
            detail={
                "query_id": query_id,
                "anomaly_count": count,
                "proposed_peer": peer,
                "proposed_action": proposed_action,
            },
        )
        return {"triggered": True, "count": count, "draft": draft.to_dict()}

    def decide_draft(
        self,
        bridge: BridgeRuntime,
        principal: Principal,
        draft_id: str,
        decision: str,
        note: str = "",
    ) -> PatrolDraft | None:
        with self._lock:
            draft = self._drafts.get(draft_id)
            if draft is None or draft.status != "pending":
                return None
            draft.status = "approved" if decision == "approve" else "rejected"
            draft.decided_by = principal.user_id
            draft.decided_at = round(time.time(), 3)
            draft.decision_note = note[:300]

        bridge.audit.append(
            "a2a.patrol.decision",
            principal.user_id,
            ref=draft_id,
            detail={"decision": draft.status, "note": draft.decision_note},
        )
        return draft


_ENGINE = PatrolEngine()


def get_patrol_engine() -> PatrolEngine:
    return _ENGINE
