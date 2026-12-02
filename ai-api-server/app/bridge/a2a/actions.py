"""A2AAdapter の書き込み提案(HITL): 受信側の承認待ちアクションと実行・取り消し、送信側の提案、プレイブック。

A2AAdapter(app/bridge/a2a/__init__.py)が多重継承で束ねる。メソッド本体は旧 a2a.py から無変更で移した。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
import uuid
from typing import Any

import httpx

from app.bridge import a2a_protocol as proto
from app.bridge.a2a_actions import ActionError, ActionRequest
from app.bridge.acl import Principal

from app.bridge.a2a.models import A2ATask, PeerConfig, _agent_message, _extract_text, log


class ActionsMixin:

    # ---------------- 書き込み提案(受信側) ----------------
    async def _handle_action(self, task: A2ATask, principal: Principal, peer: PeerConfig | None, path: list[str],
                             part: dict[str, Any], metadata: dict[str, Any], trace_id: str, reply) -> dict[str, Any]:
        action_id = str(part.get("action"))[:64]
        if len(path) > 1:
            reason = "governed actions are not accepted over relay"
        elif peer is not None and action_id not in peer.allowed_actions:
            reason = f"action {action_id} is not allowed for peer {peer.name}"
        elif peer is None and not principal.is_admin:
            reason = "governed actions require a registered peer or an operator"
        else:
            reason = ""
        if reason:
            self._audit_reject(principal, peer, reason, path, trace_id=trace_id)
            self._reject_task(task, reason, path)
            return reply()
        try:
            spec, params = self.actions.validate(action_id, part.get("params"))
            preview = self.actions.writers[spec.id].preview(params, spec.fixed)
        except ActionError as e:
            self._audit_reject(principal, peer, f"action_invalid:{e.reason}", path, trace_id=trace_id)
            self._reject_task(task, f"invalid action request: {e.reason}", path)
            return reply()
        req = ActionRequest(
            id=f"act_{uuid.uuid4().hex[:12]}", task_id=task.id, action=spec.id, action_name=spec.name,
            peer=peer.name if peer else None, path=path, params=params,
            on_behalf_of=str(metadata.get("on_behalf_of") or "")[:64] or None, trace_id=trace_id,
            preview=preview,
        )
        self.action_requests[req.id] = req
        receipt = self.runtime.audit.append_receipt(
            "a2a.action.proposed", principal.user_id, ref=trace_id,
            detail={"action_id": req.id, "action": spec.id, "task_id": task.id, "peer": req.peer,
                    "trace_id": trace_id, "params_sha256": hashlib.sha256(
                        json.dumps(params, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
                    "on_behalf_of": req.on_behalf_of},
        )
        task.metadata = {"agent": self.agent_name, "agent_id": self.agent_id, "path": path, "trace_id": trace_id,
                         "action": req.public(),
                         "audit_receipt": {"agent": self.agent_id, "seq": receipt["seq"], "hash": receipt["hash"]}}
        if spec.approval_required:
            task.state = "auth-required"
            task.message = _agent_message(
                f"「{spec.name}」は {self.agent_name} 側の担当者の承認が必要です。承認されると実行し、結果を通知します。", task)
            task.updated_at = time.time()
            return reply()
        await self._execute_action(req, task, actor=f"auto:{self.agent_id}")
        return reply()

    async def _execute_action(self, req: ActionRequest, task: A2ATask, *, actor: str) -> None:
        spec = self.actions.specs[req.action]
        writer = self.actions.writers[spec.id]
        try:
            rid, before, after = await asyncio.to_thread(writer.execute, req.params, spec.fixed)
        except Exception as exc:
            req.status, req.error = "failed", (exc.reason if isinstance(exc, ActionError) else type(exc).__name__)
            self.action_requests.save(req.id, req)
            task.state = "failed"
            task.message = _agent_message(f"「{spec.name}」の実行に失敗しました: {req.error}", task)
            task.updated_at = time.time()
            self.runtime.audit.append("a2a.action.failed", actor, ref=req.trace_id,
                                      detail={"action_id": req.id, "error": req.error, "trace_id": req.trace_id})
            return
        req.status, req.target_id, req.before, req.after = "executed", rid, before, after
        req.decided_by = req.decided_by or actor
        req.decided_at = req.decided_at or time.time()
        req.undo_until = time.time() + spec.undo_window_sec
        self.action_requests.save(req.id, req)
        rec = self.runtime.audit.append_receipt(
            "a2a.action.executed", actor, ref=req.trace_id,
            detail={"action_id": req.id, "action": req.action, "target_id": rid, "trace_id": req.trace_id,
                    "peer": req.peer,
                    "after_sha256": hashlib.sha256(json.dumps(after, ensure_ascii=False, sort_keys=True).encode()).hexdigest()},
        )
        task.state = "completed"
        task.message = _agent_message(f"「{spec.name}」を実行しました(対象: {rid}、承認: {req.decided_by})。", task)
        task.artifacts = [{"artifactId": uuid.uuid4().hex, "name": "action_result",
                           "parts": [{"text": _extract_text(task.message)},
                                     {"data": {"action_id": req.id, "action": req.action, "target_id": rid,
                                               "status": "executed", "undo_until": proto.iso_ts(req.undo_until)}}]}]
        task.history.append(task.message)
        task.metadata = {**task.metadata, "action": req.public(),
                         "execution_receipt": {"agent": self.agent_id, "seq": rec["seq"], "hash": rec["hash"]}}
        task.updated_at = time.time()
        # 旧システムに書いた内容を検索インデックスへ反映する(失敗しても実行結果は変えない)
        src = next(iter(self.runtime.sources), None)
        if src:
            asyncio.ensure_future(self._resync(src))

    async def _resync(self, source: str) -> None:
        try:
            await self.runtime.sync(actor=f"a2a:{self.agent_id}", source=source)
        except Exception as exc:  # pragma: no cover - 同期の失敗は運用ログだけ
            log.warning("post-action sync failed: %s", exc)

    def list_actions(self, status: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        items = self.action_requests.values(limit=limit)
        if status:
            items = [a for a in items if a.status == status]
        return [a.public() for a in items]

    async def decide_action(self, action_id: str, decision: str, approver: Principal) -> dict[str, Any]:
        """受信側の担当者が承認/却下する。提案元の利用者本人や、承認ロールのない人は承認できない。"""
        req = self.action_requests.get(action_id)
        if req is None:
            raise KeyError(action_id)
        if req.status != "pending":
            raise ValueError(f"action already {req.status}")
        spec = self.actions.specs[req.action]
        if spec.approver_roles and not set(spec.approver_roles) & set(approver.roles):
            raise PermissionError(f"approver needs one of roles {list(spec.approver_roles)}")
        if req.on_behalf_of and req.on_behalf_of == approver.user_id:
            raise PermissionError("requester cannot approve their own request")
        task = self._tasks.get(req.task_id)
        if task is None:
            raise KeyError(req.task_id)
        req.decided_by, req.decided_at = approver.user_id, time.time()
        if decision == "approve":
            self.runtime.audit.append("a2a.action.approved", approver.user_id, ref=req.trace_id,
                                      detail={"action_id": req.id, "trace_id": req.trace_id, "peer": req.peer})
            await self._execute_action(req, task, actor=approver.user_id)
        else:
            req.status = "rejected"
            self.action_requests.save(req.id, req)
            self.runtime.audit.append("a2a.action.rejected", approver.user_id, ref=req.trace_id,
                                      detail={"action_id": req.id, "trace_id": req.trace_id})
            task.state = "rejected"
            task.message = _agent_message(f"「{spec.name}」は担当者({approver.user_id})により却下されました。", task)
            task.metadata = {**task.metadata, "action": req.public(), "rejection_reason": "rejected by approver"}
            task.updated_at = time.time()
        self._store_task(task)
        self._emit(task, "final")
        pushed = await self._push(task)
        return {"action": req.public(), "task_state": task.state, "pushed": pushed}

    async def undo_action(self, action_id: str, actor: Principal) -> dict[str, Any]:
        req = self.action_requests.get(action_id)
        if req is None:
            raise KeyError(action_id)
        if req.status != "executed" or not req.undo_until or req.undo_until < time.time():
            raise ValueError("undo is not available for this action")
        spec = self.actions.specs[req.action]
        if spec.approver_roles and not set(spec.approver_roles) & set(actor.roles):
            raise PermissionError(f"undo needs one of roles {list(spec.approver_roles)}")
        await asyncio.to_thread(self.actions.writers[spec.id].undo, req.target_id or "", req.before, req.after or {})
        req.status, req.undone_by = "undone", actor.user_id
        self.action_requests.save(req.id, req)
        self.runtime.audit.append("a2a.action.undone", actor.user_id, ref=req.trace_id,
                                  detail={"action_id": req.id, "target_id": req.target_id, "trace_id": req.trace_id})
        task = self._tasks.get(req.task_id)
        pushed = False
        if task is not None:
            task.metadata = {**task.metadata, "action": req.public(), "undone": True}
            task.message = _agent_message(f"「{spec.name}」は {actor.user_id} により取り消されました(元の状態に戻しました)。", task)
            task.updated_at = time.time()
            self._store_task(task)
            pushed = await self._push(task)
        src = next(iter(self.runtime.sources), None)
        if src:
            asyncio.ensure_future(self._resync(src))
        return {"action": req.public(), "pushed": pushed}

    # ---------------- 書き込み提案(送信側) ----------------
    async def propose_action(
        self, peer_name: str, action: str, params: dict[str, Any], *, principal: Principal,
        summary: str, trace_id: str | None = None, overlay: dict[str, dict[str, Any]] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """相手 Agent に書き込みを提案する。相手が承認待ち(AUTH_REQUIRED)で止めたら、結果は Push で届く。"""
        peer = self._peer(peer_name)
        trace_id = trace_id or proto.new_trace_id()
        status, roles = self._effective(peer, overlay)
        rec_id = f"out_{uuid.uuid4().hex[:12]}"
        rec: dict[str, Any] = {"id": rec_id, "peer": peer_name, "action": {"action": action, "params": params},
                               "summary": summary[:300], "trace_id": trace_id, "requested_by": principal.user_id,
                               "created_at": time.time(), "history": []}
        if status != "active" or (roles and not roles & set(principal.roles)):
            rec.update(state="blocked" if status == "blocked" else "forbidden", task_id=None,
                       message="この相手への書き込み提案は方針で止められています")
            self.db.put("a2a_outbound", rec_id, rec, peer=peer_name, task_id="")
            return rec
        push_token = secrets.token_urlsafe(24)
        rec["push_token"] = push_token
        t0 = time.monotonic()
        try:
            rpc = await self.delegate_to_peer(
                peer_name, summary, session_id=rec_id, client=client, trace_id=trace_id,
                metadata={"on_behalf_of": principal.user_id, "a2a_chain": []},
                data_part={"action": action, "params": params},
                push={"url": f"{self.public_url}/a2a/push", "token": push_token, "id": rec_id},
            )
        except Exception as exc:
            log.warning("A2A action proposal to %s failed: %s", peer_name, exc)
            rec.update(state="unreachable", task_id=None, message=type(exc).__name__)
            self.db.put("a2a_outbound", rec_id, rec, peer=peer_name, task_id="")
            return rec
        rec["latency_ms"] = int((time.monotonic() - t0) * 1000)
        if "error" in rpc:
            rec.update(state="refused", task_id=None, message=str((rpc["error"] or {}).get("message"))[:300])
        else:
            task = proto.unwrap_send_result(rpc.get("result"))
            st = task.get("status") or {}
            meta = task.get("metadata") or {}
            rec.update(task_id=task.get("id"), state=proto.state_from_wire(st.get("state")),
                       message=_extract_text(proto.parse_message(st.get("message")))[:500],
                       action=meta.get("action") or rec["action"], peer_receipt=meta.get("audit_receipt"),
                       rejection_reason=meta.get("rejection_reason"))
        rec["history"].append({"ts": time.time(), "state": rec["state"], "via": "response"})
        self.db.put("a2a_outbound", rec_id, rec, peer=peer_name, task_id=rec.get("task_id") or "")
        self.runtime.audit.append("a2a.action.sent", principal.user_id, ref=trace_id,
                                  detail={"outbound_id": rec_id, "peer": peer_name, "action": action,
                                          "state": rec["state"], "trace_id": trace_id,
                                          "peer_receipt": rec.get("peer_receipt")})
        return rec

    def list_outbound(self, limit: int = 20, trace_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.db.select("a2a_outbound", limit=limit * 3 if trace_id else limit)
        if trace_id:
            rows = [r for r in rows if r.get("trace_id") == trace_id][:limit]
        return [{k: v for k, v in r.items() if k != "push_token"} for r in rows]

    # ---------------- Playbook: 複数 Agent を順に動かす(照会 → 書き込み提案) ----------------
    def _lookup_local(self, entity: str, pk: str, field_name: str) -> str:
        for d in self.runtime.store.all_docs():
            if d.entity == entity and d.pk == pk:
                m = re.search(rf"{re.escape(field_name)}:(\S+)", d.body)
                return m.group(1) if m else ""
        return ""

    async def run_playbook(self, playbook_id: str, inputs: dict[str, Any], *, principal: Principal,
                           overlay: dict[str, dict[str, Any]] | None = None, on_event=None,
                           trace_id: str | None = None) -> dict[str, Any]:
        pb = self.playbooks.get(playbook_id)
        if pb is None:
            raise KeyError(playbook_id)
        emit = on_event or (lambda _e: None)
        trace_id = trace_id or proto.new_trace_id()
        vars_: dict[str, str] = {}
        for name, spec in (pb.get("inputs") or {}).items():
            v = str(inputs.get(name) or (spec or {}).get("default") or "")
            if (spec or {}).get("pattern") and not re.fullmatch(spec["pattern"], v):
                raise ValueError(f"invalid input: {name}")
            vars_[name] = v
        for name, spec in (pb.get("derive") or {}).items():
            m = re.search(spec.get("regex", ""), vars_.get(spec.get("from", ""), ""))
            vars_[name] = m.group(1) if m else ""

        def fmt(t: Any) -> Any:
            if isinstance(t, dict):
                return {k: fmt(v) for k, v in t.items()}
            if not isinstance(t, str):
                return t
            return re.sub(r"\{([a-z_.]+)\}", lambda m: vars_.get(m.group(1), ""), t)

        for name, spec in (pb.get("lookups") or {}).items():
            vars_[name] = self._lookup_local(spec["entity"], fmt(spec["pk"]), spec["field"])
        emit({"type": "start", "trace_id": trace_id, "agent": self.agent_id, "playbook": playbook_id,
              "vars": {k: v for k, v in vars_.items()}})
        self.runtime.audit.append("a2a.playbook.started", principal.user_id, ref=trace_id,
                                  detail={"trace_id": trace_id, "playbook": playbook_id})
        steps_out = []
        for step in pb.get("steps") or []:
            sid = str(step.get("id"))
            if "ask" in step:
                a = step["ask"]
                emit({"type": "step", "step": sid, "kind": "ask", "peer": a["peer"], "state": "working"})
                r = await self._delegate_safe(a["peer"], fmt(a["question"]), principal=principal,
                                              session_id=f"pb-{trace_id}", trace_id=trace_id, overlay=overlay,
                                              metadata={"on_behalf_of": principal.user_id, "a2a_chain": []})
                ans = re.sub(r"\s+", " ", r.get("answer") or "").strip()
                vars_[f"steps.{sid}.answer"] = ans[:380]
                out = {"step": sid, "kind": "ask", "peer": a["peer"], "state": r.get("status"),
                       "answer": ans[:1200], "latency_ms": r.get("latency_ms"), "error": r.get("error"),
                       "audit_receipt": (r.get("metadata") or {}).get("audit_receipt")}
            else:
                a = step["action"]
                emit({"type": "step", "step": sid, "kind": "action", "peer": a["peer"], "action": a["action"],
                      "state": "working"})
                rec = await self.propose_action(a["peer"], a["action"], fmt(a.get("params") or {}),
                                                principal=principal, summary=fmt(a.get("summary") or a["action"]),
                                                trace_id=trace_id, overlay=overlay)
                out = {"step": sid, "kind": "action", "peer": a["peer"], "action": a["action"],
                       "state": rec.get("state"), "outbound_id": rec["id"], "task_id": rec.get("task_id"),
                       "message": rec.get("message"), "detail": rec.get("action"),
                       "rejection_reason": rec.get("rejection_reason"), "latency_ms": rec.get("latency_ms")}
            steps_out.append(out)
            emit({"type": "step", **out})
        emit({"type": "done", "trace_id": trace_id})
        return {"playbook": playbook_id, "name": pb.get("name"), "trace_id": trace_id, "vars": vars_,
                "steps": steps_out}
