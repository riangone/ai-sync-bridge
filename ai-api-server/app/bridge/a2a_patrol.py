"""
A2A 能動巡回と HITL 承認ドラフト (PatrolEngine)。

  1. 異常検知 : 読み取り専用の定型クエリを実行し、件数しきい値で業務異常(延滞売掛・在庫不足等)を判定
  2. 連邦照会 : 任意で許可済み A2A Peer (CRM / Logistics) に裏取りを問い合わせる
  3. HITL     : 人の承認待ちドラフト (PatrolDraft) を作る。旧システムへ直接は書かない
  4. 監査     : 実行・ドラフト生成・承認/却下をすべて改ざん検知付き AuditLog に残す

永続化と多重起動:
  - ドラフトは Bridge の SQLite(a2a_patrol_drafts)が正。再起動で消えず、ワーカー間で食い違わない。
  - 承認/却下は `UPDATE ... WHERE status='pending'` の1文で行い、二重承認を DB で防ぐ。
  - 同じ (query_id, args, 提案) の未決ドラフトがあれば新しく作らず件数・証跡だけ更新する
    (定期巡回が同じ異常で承認キューを埋め尽くさないため)。
  - 定期巡回(profile の patrol.schedules)は DB 上のリース(a2a_patrol_leases)を取れた
    1プロセスだけが実行する。uvicorn --workers N でも二重実行しない。

profile 例:
  patrol:
    max_drafts: 200
    schedules:
      - id: overdue_ar_daily
        query_id: overdue_ar
        args: {days: 30}
        interval_sec: 3600
        threshold_rows: 1
        peer: crm                       # 任意
        peer_question: 延滞顧客の直近の商談状況は?
        proposed_action: create_followup
        proposed_params: {priority: high}
        run_as: {user_id: "system:patrol", tenant: acme, roles: [bridge_admin]}
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from app.bridge.acl import ADMIN_ROLE, Principal
from app.bridge.store import BridgeStore

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS a2a_patrol_drafts (
    id TEXT PRIMARY KEY, status TEXT NOT NULL, fingerprint TEXT NOT NULL,
    created_at REAL NOT NULL, body TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_patrol_drafts_status ON a2a_patrol_drafts(status, created_at);
CREATE INDEX IF NOT EXISTS idx_patrol_drafts_fp ON a2a_patrol_drafts(fingerprint, status);
CREATE TABLE IF NOT EXISTS a2a_patrol_leases (
    schedule_id TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL,
    last_run_at REAL NOT NULL DEFAULT 0
);
"""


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
    schedule_id: str | None = None
    last_seen_at: float | None = None
    occurrences: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PatrolDraft":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


@dataclass(frozen=True)
class PatrolSchedule:
    id: str
    query_id: str
    interval_sec: float
    args: dict[str, Any] = field(default_factory=dict)
    threshold_rows: int = 1
    peer: str | None = None
    peer_question: str | None = None
    proposed_action: str | None = None
    proposed_params: dict[str, Any] = field(default_factory=dict)
    run_as: Principal = Principal("system:patrol", roles=(ADMIN_ROLE,))

    @classmethod
    def from_cfg(cls, c: dict[str, Any]) -> "PatrolSchedule":
        if not c.get("id") or not c.get("query_id"):
            raise ValueError("patrol.schedules[] には id と query_id が必要です")
        interval = float(c.get("interval_sec") or 0)
        if interval < 60:
            raise ValueError(f"patrol.schedules[{c['id']}].interval_sec は 60 以上にしてください")
        ra = c.get("run_as") or {}
        run_as = Principal(
            user_id=str(ra.get("user_id") or "system:patrol"),
            tenant=ra.get("tenant"),
            roles=tuple(ra.get("roles") or (ADMIN_ROLE,)),
            depts=tuple(ra.get("depts") or ()),
        )
        return cls(
            id=str(c["id"]), query_id=str(c["query_id"]), interval_sec=interval,
            args=dict(c.get("args") or {}), threshold_rows=max(1, int(c.get("threshold_rows", 1))),
            peer=c.get("peer"), peer_question=c.get("peer_question"),
            proposed_action=c.get("proposed_action"), proposed_params=dict(c.get("proposed_params") or {}),
            run_as=run_as,
        )


def _fingerprint(query_id: str, args: dict, peer: str | None, action: str | None, params: dict) -> str:
    raw = json.dumps([query_id, args, peer, action, params], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class PatrolEngine:
    def __init__(self, store: BridgeStore | None = None, cfg: dict | None = None) -> None:
        cfg = cfg or {}
        self.store = store or BridgeStore(":memory:")
        self._max_drafts = int(cfg.get("max_drafts", 200))
        self.schedules = [PatrolSchedule.from_cfg(c) for c in cfg.get("schedules") or []]
        ids = [s.id for s in self.schedules]
        if len(ids) != len(set(ids)):
            raise ValueError("patrol.schedules[].id が重複しています")
        self._owner = f"{os.getpid()}-{secrets.token_hex(4)}"
        with self.store.lock:
            self.store.conn.executescript(_SCHEMA)

    # ---------------- drafts ----------------
    def _save(self, d: PatrolDraft, fingerprint: str) -> None:
        with self.store.lock:
            self.store.conn.execute(
                "INSERT OR REPLACE INTO a2a_patrol_drafts (id,status,fingerprint,created_at,body,updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (d.draft_id, d.status, fingerprint, d.created_at,
                 json.dumps(d.to_dict(), ensure_ascii=False, default=str), time.time()),
            )

    def _prune(self) -> None:
        """決着済みのドラフトから古い順に捨てる。未決(pending)は人が見るまで消さない。"""
        with self.store.lock:
            self.store.conn.execute(
                "DELETE FROM a2a_patrol_drafts WHERE status != 'pending' AND id NOT IN "
                "(SELECT id FROM a2a_patrol_drafts ORDER BY created_at DESC LIMIT ?)",
                (self._max_drafts,),
            )

    def list_drafts(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        sql, args = "SELECT body FROM a2a_patrol_drafts", []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        with self.store.lock:
            rows = self.store.conn.execute(sql, args).fetchall()
        return [json.loads(r["body"]) for r in rows]

    def get_draft(self, draft_id: str) -> PatrolDraft | None:
        with self.store.lock:
            row = self.store.conn.execute("SELECT body FROM a2a_patrol_drafts WHERE id=?", (draft_id,)).fetchone()
        return PatrolDraft.from_dict(json.loads(row["body"])) if row else None

    def _pending_by_fingerprint(self, fp: str) -> PatrolDraft | None:
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT body FROM a2a_patrol_drafts WHERE fingerprint=? AND status='pending' "
                "ORDER BY created_at DESC LIMIT 1", (fp,)).fetchone()
        return PatrolDraft.from_dict(json.loads(row["body"])) if row else None

    async def run_patrol(
        self,
        bridge,
        principal: Principal,
        *,
        query_id: str,
        args: dict[str, Any] | None = None,
        threshold_rows: int = 1,
        peer: str | None = None,
        peer_question: str | None = None,
        proposed_action: str | None = None,
        proposed_params: dict[str, Any] | None = None,
        schedule_id: str | None = None,
    ) -> dict[str, Any]:
        args = dict(args or {})
        proposed_params = dict(proposed_params or {})
        res = await bridge.run_query(principal, query_id, args)
        rows = list(res.get("rows") or [])
        count = int(res.get("count", len(rows)))
        triggered = count >= threshold_rows

        bridge.audit.append(
            "a2a.patrol.run",
            principal.user_id,
            detail={"query_id": query_id, "count": count, "threshold_rows": threshold_rows,
                    "triggered": triggered, "schedule_id": schedule_id},
        )
        if not triggered:
            return {"triggered": False, "count": count, "draft": None}

        fp = _fingerprint(query_id, args, peer, proposed_action, proposed_params)
        now = round(time.time(), 3)
        existing = self._pending_by_fingerprint(fp)
        if existing is not None:
            # 同じ異常が続いている: 新しいドラフトは作らず、最新の件数と証跡に差し替える
            existing.anomaly_count = count
            existing.evidence = rows[:10]
            existing.last_seen_at = now
            existing.occurrences += 1
            existing.summary = _summary(query_id, count, threshold_rows)
            self._save(existing, fp)
            bridge.audit.append("a2a.patrol.draft.refresh", principal.user_id, ref=existing.draft_id,
                                detail={"query_id": query_id, "anomaly_count": count,
                                        "occurrences": existing.occurrences})
            return {"triggered": True, "count": count, "draft": existing.to_dict(), "deduplicated": True}

        peer_ctx: dict[str, Any] | None = None
        if peer and peer_question and getattr(bridge.a2a, "enabled", False):
            try:
                peer_ctx = await bridge.a2a.ask_peer(principal, peer, peer_question)
            except Exception as e:  # noqa: BLE001
                peer_ctx = {"error": str(e)}

        draft = PatrolDraft(
            draft_id=f"patrol_{secrets.token_hex(6)}",
            created_at=now,
            created_by=principal.user_id,
            query_id=query_id,
            anomaly_count=count,
            summary=_summary(query_id, count, threshold_rows),
            evidence=rows[:10],
            peer_context=peer_ctx,
            proposed_peer=peer,
            proposed_action=proposed_action,
            proposed_params=proposed_params,
            schedule_id=schedule_id,
            last_seen_at=now,
        )
        self._save(draft, fp)
        self._prune()
        bridge.audit.append(
            "a2a.patrol.draft",
            principal.user_id,
            ref=draft.draft_id,
            detail={"query_id": query_id, "anomaly_count": count, "proposed_peer": peer,
                    "proposed_action": proposed_action, "schedule_id": schedule_id},
        )
        return {"triggered": True, "count": count, "draft": draft.to_dict(), "deduplicated": False}

    def decide_draft(self, bridge, principal: Principal, draft_id: str, decision: str,
                     note: str = "") -> PatrolDraft | None:
        status = "approved" if decision == "approve" else "rejected"
        with self.store.lock:
            row = self.store.conn.execute(
                "SELECT body FROM a2a_patrol_drafts WHERE id=? AND status='pending'", (draft_id,)).fetchone()
            if row is None:
                return None
            draft = PatrolDraft.from_dict(json.loads(row["body"]))
            draft.status = status
            draft.decided_by = principal.user_id
            draft.decided_at = round(time.time(), 3)
            draft.decision_note = note[:300]
            # 条件付き UPDATE: 別ワーカーが先に決着させていれば 0 行 → None
            cur = self.store.conn.execute(
                "UPDATE a2a_patrol_drafts SET status=?, body=?, updated_at=? WHERE id=? AND status='pending'",
                (status, json.dumps(draft.to_dict(), ensure_ascii=False, default=str), time.time(), draft_id),
            )
            if cur.rowcount != 1:
                return None
        bridge.audit.append("a2a.patrol.decision", principal.user_id, ref=draft_id,
                            detail={"decision": status, "note": draft.decision_note})
        return draft

    # ---------------- scheduler ----------------
    def _acquire(self, sched: PatrolSchedule, now: float) -> bool:
        """期限が来た巡回のリースを取る。取れたプロセスだけが今回の実行権を持つ。"""
        lease_until = now + max(60.0, sched.interval_sec / 2)
        with self.store.lock:
            self.store.conn.execute(
                "INSERT OR IGNORE INTO a2a_patrol_leases (schedule_id, owner, expires_at, last_run_at) "
                "VALUES (?, '', 0, 0)", (sched.id,))
            cur = self.store.conn.execute(
                "UPDATE a2a_patrol_leases SET owner=?, expires_at=?, last_run_at=? "
                "WHERE schedule_id=? AND expires_at <= ? AND last_run_at + ? <= ?",
                (self._owner, lease_until, now, sched.id, now, sched.interval_sec, now),
            )
            return cur.rowcount == 1

    def _release(self, sched: PatrolSchedule) -> None:
        with self.store.lock:
            self.store.conn.execute(
                "UPDATE a2a_patrol_leases SET expires_at=0 WHERE schedule_id=? AND owner=?",
                (sched.id, self._owner))

    async def tick(self, bridge, now: float | None = None) -> list[dict[str, Any]]:
        """期限の来た定期巡回を実行する(テストから直接呼べるよう run_forever と分けている)。"""
        now = time.time() if now is None else now
        results = []
        for sched in self.schedules:
            if not self._acquire(sched, now):
                continue
            try:
                r = await self.run_patrol(
                    bridge, sched.run_as, query_id=sched.query_id, args=sched.args,
                    threshold_rows=sched.threshold_rows, peer=sched.peer, peer_question=sched.peer_question,
                    proposed_action=sched.proposed_action, proposed_params=sched.proposed_params,
                    schedule_id=sched.id,
                )
                results.append({"schedule_id": sched.id, **r})
            except Exception as e:  # noqa: BLE001 — 1件の失敗で他の巡回を止めない
                log.warning("patrol %s failed: %s", sched.id, e)
                bridge.audit.append("a2a.patrol.error", sched.run_as.user_id, ref=sched.id,
                                    detail={"query_id": sched.query_id, "error": str(e)[:300]})
                results.append({"schedule_id": sched.id, "error": str(e)})
            finally:
                self._release(sched)
        return results

    async def run_forever(self, bridge, poll_sec: float = 30.0) -> None:
        if not self.schedules:
            return
        poll = min(poll_sec, min(s.interval_sec for s in self.schedules))
        while True:
            await self.tick(bridge)
            await asyncio.sleep(poll)

    def schedule_status(self) -> list[dict[str, Any]]:
        with self.store.lock:
            rows = {r["schedule_id"]: r["last_run_at"] for r in self.store.conn.execute(
                "SELECT schedule_id, last_run_at FROM a2a_patrol_leases").fetchall()}
        return [{"id": s.id, "query_id": s.query_id, "interval_sec": s.interval_sec,
                 "run_as": s.run_as.user_id, "last_run_at": rows.get(s.id) or None,
                 "next_run_at": (rows.get(s.id) or 0) + s.interval_sec if rows.get(s.id) else None}
                for s in self.schedules]


def _summary(query_id: str, count: int, threshold: int) -> str:
    return f"定型クエリ '{query_id}' で {count} 件の異常候補を検知しました (閾値: {threshold})。"
