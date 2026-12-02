"""A2AAdapter の受信側: Agent Card・受信統制・JSON-RPC(送信/取得/取消/一覧/ストリーミング)・プッシュ通知。

A2AAdapter(app/bridge/a2a/__init__.py)が多重継承で束ねる。メソッド本体は旧 a2a.py から無変更で移した。
"""
from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from typing import Any


from app.bridge import a2a_protocol as proto
from app.bridge.a2a_actions import find_action_part
from app.bridge.acl import Principal

from app.bridge.a2a.models import A2AGateError, A2ATask, AGENT_VERSION, PeerConfig, _ID_RE, _agent_message, _extract_text, _relay_summary, hmac_eq, log


class InboundMixin:

    # ---------------- Agent Card ----------------
    def agent_card(self, base_url: str | None = None) -> dict[str, Any]:
        url = (base_url or self.public_url).rstrip("/")
        skills = list(self.custom_skills)
        if not skills:
            for src_name, src in self.runtime.sources.items():
                for spec in src.entities:
                    skills.append({
                        "id": f"query_{spec.name.lower()}",
                        "name": f"Query {spec.name}",
                        "description": f"Permission-bounded search & grounded Q&A over {spec.name} ({spec.label or src_name}).",
                        "tags": [src_name, spec.name.lower()],
                    })
        ext = []
        if self.actions.specs:
            ext.append({
                "uri": proto.ACTION_EXT_URI,
                "description": "Governed write actions: send a data part {action, params}. Actions are "
                               "allow-listed per peer, paused in TASK_STATE_AUTH_REQUIRED until a human on "
                               "this side approves, and can be undone within a window.",
                "required": False,
                "params": {"actions": [a.id for a in self.actions.specs.values()]},
            })
            for a in self.actions.specs.values():
                skills.append({"id": f"action_{a.id}", "name": a.name, "description": a.description,
                               "tags": ["governed-action", "human-approval" if a.approval_required else "auto"]})
        return proto.build_agent_card(
            name=self.agent_name,
            description=self.agent_description,
            base_url=url,
            provider_org=self.provider_org,
            provider_url=self.public_url,
            skills=skills,
            agent_version=AGENT_VERSION,
            accept_static_keys=self.tokens.accept_static_keys,
            extensions=ext,
        )

    def peer_for_principal(self, principal: Principal) -> PeerConfig | None:
        """認証済み主体が、登録済み Peer のどれのキーか(自分の設定だけで決める)。"""
        for p in self.peers.values():
            if p.inbound_user_id and p.inbound_user_id == principal.user_id:
                return p
        return None

    def check_inbound(self, principal: Principal, *, purpose: str = "task") -> PeerConfig | None:
        """Peer キーで来た依頼を通すか判定する。Peer 以外の主体(運用キー等)は None で素通し。

        purpose=task: 連携中(active)の Peer だけ。purpose=handshake: 招待・承認のやり取りなので
        未承認(invited/rejected)でも通すが、遮断(blocked)は通さない。
        """
        # 公開デモのページが開かれていなくても、期限切れの遮断・招待状態をここで戻す
        self.maybe_expire_governance()
        self.refresh_peers()  # 他プロセス・再起動前の状態変更を反映する
        peer = self.peer_for_principal(principal)
        if peer is None:
            if purpose == "handshake":
                raise A2AGateError(403, "only registered peer agents can exchange invitations")
            return None
        if peer.status == "blocked":
            self._audit_reject(principal, peer, "blocked")
            raise A2AGateError(403, "peer is blocked by local governance policy")
        if purpose == "task" and peer.status != "active":
            self._audit_reject(principal, peer, f"not_active:{peer.status}")
            raise A2AGateError(403, f"peer is {peer.status} (not active)")
        limiter = self._inbound_limiters.get(peer.name)
        if limiter is not None and not limiter.allow(peer.name):
            self._audit_reject(principal, peer, "rate_limited")
            raise A2AGateError(429, "peer rate limit exceeded")
        return peer

    def _audit_reject(self, principal: Principal, peer: PeerConfig | None, reason: str, path: list[str] | None = None,
                      *, trace_id: str | None = None) -> None:
        self.runtime.audit.append(
            "a2a.task.rejected",
            principal.user_id,
            ref=trace_id,
            detail={"peer": peer.name if peer else None, "reason": reason, "path": path or [],
                    **({"trace_id": trace_id} if trace_id else {})},
        )

    def _resolve_path(
        self, principal: Principal, peer: PeerConfig | None, metadata: dict[str, Any]
    ) -> tuple[list[str], Principal, str | None]:
        """経路を確定し、適用する主体(中継なら縮退)を返す。拒否理由があれば3番目に入れる。"""
        if peer is None:
            return [], principal, None
        claimed = metadata.get("a2a_chain") or []
        if not isinstance(claimed, list):
            return [], principal, "invalid a2a_chain"
        upstream = [str(x) for x in claimed[:8]]
        if any(not _ID_RE.match(x) for x in upstream):
            return [], principal, "invalid a2a_chain"
        # 直前の Agent は本文ではなく認証済みのキーから決める
        path = upstream + [peer.name]
        if self.agent_id in path or len(set(path)) != len(path):
            return path, principal, "delegation loop detected"
        if len(path) > self.max_hops:
            return path, principal, f"max hops exceeded ({len(path)} > {self.max_hops})"
        if len(path) > 1:
            if not peer.relay_roles:
                return path, principal, f"relayed requests via {peer.name} are not accepted"
            attenuated = Principal(
                user_id=principal.user_id, tenant=principal.tenant, roles=tuple(peer.relay_roles), depts=()
            )
            return path, attenuated, None
        return path, principal, None

    # ---------------- JSON-RPC 2.0 Dispatcher ----------------
    async def handle_rpc(
        self, principal: Principal, payload: dict[str, Any], peer: PeerConfig | None = None,
        version: str = proto.SPEC_VERSION, *, trace_id: str | None = None,
    ) -> dict[str, Any]:
        """version は A2A-Version ヘッダから決めた版(router で交渉済み)。メソッド名・応答形はその版に従う。"""
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return proto.rpc_err(None, proto.ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request", version)
        req_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return proto.rpc_err(req_id, proto.ERR_INVALID_PARAMS, "params must be an object", version)

        op = proto.METHODS.get(version, {}).get(str(method))
        if op is None:
            hint = next((v for v, table in proto.METHODS.items() if method in table), None)
            msg = f"Unknown method: {method}"
            if hint:
                msg += f" (defined in A2A {hint}; send header {proto.VERSION_HEADER}: {hint})"
            return proto.rpc_err(req_id, proto.ERR_METHOD_NOT_FOUND, msg, version)
        if op == proto.OP_SEND:
            return await self._handle_send(req_id, principal, params, peer, version, trace_id=trace_id)
        if op == proto.OP_GET:
            return self._handle_get(req_id, principal, params, version)
        if op == proto.OP_CANCEL:
            return self._handle_cancel(req_id, principal, params, version)
        if op == proto.OP_LIST:
            return self._handle_list(req_id, principal, params, version)
        if op == proto.OP_PUSH:
            return self._push_op(req_id, principal, peer, str(method), params, version)
        if op == proto.OP_EXT_CARD:
            return proto.rpc_err(req_id, proto.ERR_EXTENDED_CARD_NOT_CONFIGURED,
                                 "Extended agent card is not configured", version)
        return proto.rpc_err(req_id, proto.ERR_UNSUPPORTED_OPERATION,
                             "Streaming methods must be called with Accept: text/event-stream", version)

    def is_stream_method(self, payload: Any, version: str) -> bool:
        if not isinstance(payload, dict):
            return False
        return proto.METHODS.get(version, {}).get(str(payload.get("method"))) == proto.OP_STREAM

    async def stream_rpc(self, principal: Principal, payload: dict[str, Any], peer: PeerConfig | None,
                         version: str, *, trace_id: str | None = None):
        """SendStreamingMessage / SubscribeToTask(0.3: message/stream / tasks/resubscribe)。
        JSON-RPC 応答を1件ずつ yield する(router が SSE の data: 行にする)。"""
        req_id = payload.get("id")
        params = payload.get("params") or {}
        method = str(payload.get("method"))
        if not isinstance(params, dict):
            yield proto.rpc_err(req_id, proto.ERR_INVALID_PARAMS, "params must be an object", version)
            return
        q: asyncio.Queue
        runner: asyncio.Task | None = None
        if method in ("SubscribeToTask", "tasks/resubscribe"):
            task = self._owned_task(principal, params.get("id"))
            if task is None:
                yield proto.rpc_err(req_id, proto.ERR_TASK_NOT_FOUND, f"Task not found: {params.get('id')}", version)
                return
            yield proto.rpc_ok(req_id, proto.task_event(task.to_wire(version), version))
            if task.state in proto.TERMINAL_STATES:
                return
            q = self.subscribe(task.id)
        else:
            q = asyncio.Queue()

            async def _run() -> dict[str, Any]:
                try:
                    return await self._handle_send(req_id, principal, params, peer, version,
                                                   trace_id=trace_id, events=q)
                finally:
                    q.put_nowait(("__done__", None, None, None))
            # 接続が切れても処理は最後まで続ける(結果は GetTask / Push で取れる)
            runner = asyncio.ensure_future(_run())
        while True:
            try:
                kind, task, meta, art = await asyncio.wait_for(q.get(), timeout=120)
            except asyncio.TimeoutError:
                return  # 動きがなければ切る(購読側は SubscribeToTask で再接続できる)
            if kind == "__done__":
                res = runner.result() if runner is not None else {}
                if "error" in res:
                    yield res
                return
            if kind == "task":
                yield proto.rpc_ok(req_id, proto.task_event(task.to_wire(version, 0), version))
            elif kind == "artifact" and art is not None:
                yield proto.rpc_ok(req_id, proto.artifact_event(task, art, version))
            elif kind == "final":
                yield proto.rpc_ok(req_id, proto.status_event(task, version, final=True, metadata=task.metadata))
                return
            else:
                yield proto.rpc_ok(req_id, proto.status_event(task, version, metadata=meta))

    def _owned_task(self, principal: Principal, task_id: Any) -> A2ATask | None:
        """他主体のタスクは「存在しない」と同じ扱いにする(ID の存在を漏らさない)。"""
        task = self._tasks.get(str(task_id or ""))
        if task is None:
            return None
        if task.owner_user_id != principal.user_id and not principal.is_admin:
            return None
        return task

    @staticmethod
    def _history_length(params: dict[str, Any]) -> int | None:
        v = params.get("historyLength")
        if v is None:
            v = (params.get("configuration") or {}).get("historyLength") if isinstance(params.get("configuration"), dict) else None
        try:
            return None if v is None else max(0, int(v))
        except (TypeError, ValueError):
            return None

    def _reject_task(self, task: A2ATask, reason: str, path: list[str]) -> None:
        """方針による拒否は TASK_STATE_REJECTED の Task で返す(仕様の「Agent が実行を断った」状態)。"""
        task.state = "rejected"
        task.message = _agent_message(reason, task)
        task.metadata = {"agent": self.agent_name, "agent_id": self.agent_id, "path": path,
                         "rejection_reason": reason}
        task.updated_at = time.time()

    async def _handle_send(
        self, req_id: Any, principal: Principal, params: dict[str, Any], peer: PeerConfig | None,
        version: str, *, trace_id: str | None = None, events: "asyncio.Queue | None" = None,
    ) -> dict[str, Any]:
        message = proto.parse_message(params.get("message"))
        if message is None:
            return proto.rpc_err(req_id, proto.ERR_INVALID_PARAMS, "params.message is required", version)
        cfg = params.get("configuration") if isinstance(params.get("configuration"), dict) else {}
        accepted = cfg.get("acceptedOutputModes")
        if isinstance(accepted, list) and accepted and not ({"text/plain", "application/json", "*/*"} & set(map(str, accepted))):
            return proto.rpc_err(req_id, proto.ERR_CONTENT_TYPE_NOT_SUPPORTED,
                                 "acceptedOutputModes must include text/plain or application/json", version)
        text = _extract_text(message)[:2000]
        metadata = {**(message.get("metadata") or {}), **dict(params.get("metadata") or {})}
        entities = metadata.get("entities")
        top_k = metadata.get("top_k")
        history_length = self._history_length(params)
        trace_id = trace_id or proto.new_trace_id()

        # 既存タスクの続き(input-required への追加入力)か、新規か
        if message.get("taskId"):
            task = self._owned_task(principal, message["taskId"])
            if task is None:
                return proto.rpc_err(req_id, proto.ERR_TASK_NOT_FOUND, f"Task not found: {message['taskId']}",
                                     version, {"taskId": message["taskId"]})
            if task.state in proto.TERMINAL_STATES:
                return proto.rpc_err(req_id, proto.ERR_UNSUPPORTED_OPERATION,
                                     f"Task {task.id} is in terminal state {task.state}", version)
        else:
            context_id = str(message.get("contextId") or uuid.uuid4().hex)[:100]
            task = A2ATask(id=uuid.uuid4().hex, context_id=context_id, owner_user_id=principal.user_id)
        if events is not None:
            self._subscribers.setdefault(task.id, []).append(events)
        task_id = task.id
        session_id = f"a2a:{task.context_id}"
        message["contextId"], message["taskId"] = task.context_id, task.id
        task.history.append(message)
        self._store_task(task)
        self._emit(task, "task")

        push_cfg = proto.push_config_from_params(params)
        if push_cfg and peer is not None:
            self._save_push_config(task.id, peer, push_cfg)

        def _reply() -> dict[str, Any]:
            self._store_task(task)
            self._emit(task, "final" if task.state in proto.TERMINAL_STATES or task.state in
                       ("input-required", "auth-required") else "status")
            return proto.rpc_ok(req_id, proto.send_result(task.to_wire(version, history_length), version))

        path, effective, reason = self._resolve_path(principal, peer, metadata)
        if reason:
            self._audit_reject(principal, peer, reason, path, trace_id=trace_id)
            self._reject_task(task, reason, path)
            return _reply()
        attenuated = effective is not principal

        # 書き込み提案(data part に action)は照会と別の経路: 許可・入力検査・人の承認
        action_part = find_action_part(message)
        if action_part is not None:
            return await self._handle_action(task, principal, peer, path, action_part, metadata, trace_id, _reply)

        if not text:
            task.state = "input-required"
            task.message = _agent_message("Please provide a non-empty text query in message.parts.", task)
            task.updated_at = time.time()
            return _reply()

        task.state = "working"
        task.updated_at = time.time()
        self._store_task(task)
        self._emit(task, "status")
        receipt = self.runtime.audit.append_receipt(
            "a2a.task.received",
            principal.user_id,
            ref=trace_id,
            detail={
                "task_id": task_id,
                "context_id": task.context_id,
                "trace_id": trace_id,
                "protocol_version": version,
                "query_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "principal": effective.to_json(),
                "peer": peer.name if peer else None,
                "path": path,
                "attenuated": attenuated,
                # 呼び出し元 Agent が申告した利用者。追跡用の情報で、権限判定には使わない
                "on_behalf_of": str(metadata.get("on_behalf_of") or "")[:64] or None,
            },
        )

        # この Peer から受けた依頼を、許可された先へさらに中継する(経路長が上限に収まる範囲だけ)
        relay_targets: list[str] = []
        if peer is not None and len(path) + 1 <= self.max_hops:
            relay_targets = [
                t for t in peer.relay_to
                if t in self.peers and t not in path and t != self.agent_id
            ]

        async def _relay(name: str) -> dict[str, Any]:
            self._emit(task, "status", {"progress": {"hop": name, "kind": "relay", "state": "working",
                                                     "path": path + [self.agent_id, name]}})
            r = await self._delegate_safe(
                name, text, session_id=task.context_id,
                metadata={"a2a_chain": path, "on_behalf_of": metadata.get("on_behalf_of")},
                kind="relay", trace_id=trace_id,
            )
            meta = r.get("metadata") or {}
            self._emit(task, "status", {"progress": {
                "hop": name, "kind": "relay", "state": r.get("status"), "path": path + [self.agent_id, name],
                "latency_ms": r.get("latency_ms"), "attenuated": bool(meta.get("attenuated")),
                "effective_roles": meta.get("effective_roles"), "acl_filtered": meta.get("acl_filtered"),
                "audit_receipt": meta.get("audit_receipt")}})
            return r

        try:
            local_coro = self._local_answer(effective, text, session_id=session_id, top_k=top_k, entities=entities)
            local_res, *relayed = await asyncio.gather(local_coro, *[_relay(t) for t in relay_targets])

            if self.runtime.answerer.enabled:
                res = local_res
                answer_text = res.get("answer") or ""
                citations = res.get("citations") or []
                acl_filtered = res.get("acl_filtered", 0)
                audit_id = res.get("audit_id") or res.get("retrieval_audit_id")
                if res.get("unanswered") and metadata.get("require_grounding"):
                    task.state = "input-required"
                    task.message = _agent_message(
                        answer_text or "No authorized records matched. Please provide an order ID or customer code.",
                        task,
                    )
                else:
                    task.state = "completed"
                    task.message = _agent_message(answer_text, task)
                artifact_data = {
                    "answer": answer_text,
                    "citations": citations,
                    "acl_filtered": acl_filtered,
                    "audit_id": audit_id,
                    "unanswered": bool(res.get("unanswered", False)),
                }
            else:
                res = local_res
                results = res.get("results") or []
                if not results:
                    summary = "No authorized records matched your query."
                    task.state = "input-required" if metadata.get("require_grounding") else "completed"
                else:
                    lines = [f"- [{r['entity']}/{r['pk']}] {r['title']}: {r['snippet']}" for r in results]
                    summary = "\n".join(lines)
                    task.state = "completed"
                task.message = _agent_message(summary, task)
                artifact_data = {
                    "results": results,
                    "acl_filtered": res.get("acl_filtered", 0),
                    "audit_id": res.get("audit_id"),
                }

            relayed_public = [_relay_summary(r) for r in relayed]
            artifact_data["relayed"] = relayed_public
            pii_policy = getattr(self.runtime, "pii", None)
            if pii_policy is not None and pii_policy.mask_a2a:
                # Peer(他社・他部門のエージェント)へ出る直前で不可逆マスク。置換表は保持しない
                masker = pii_policy.masker()
                artifact_data = masker.mask_obj(artifact_data)
                task.message = masker.mask_obj(task.message)
                artifact_data["pii_masked_count"] = masker.masked_count
            task.history.append(task.message)
            task.artifacts = [
                {
                    "artifactId": uuid.uuid4().hex,
                    "name": "bridge_response",
                    "parts": [
                        {"text": _extract_text(task.message)},
                        {"data": artifact_data},
                    ],
                }
            ]
            done = self.runtime.audit.append_receipt(
                "a2a.task.completed",
                principal.user_id,
                ref=trace_id,
                detail={
                    "task_id": task_id,
                    "trace_id": trace_id,
                    "peer": peer.name if peer else None,
                    "state": task.state,
                    "acl_filtered": artifact_data.get("acl_filtered", 0),
                    "audit_id": artifact_data.get("audit_id"),
                    "path": path,
                    "relayed": {r["peer"]: r["status"] for r in relayed_public},
                    # 中継先から受け取った受領証を自分のチェーンに書き留める(相互アンカー)
                    "peer_receipts": {r["peer"]: r.get("audit_receipt") for r in relayed_public if r.get("audit_receipt")},
                },
            )
            task.metadata = {
                "agent": self.agent_name,
                "agent_id": self.agent_id,
                "acl_filtered": artifact_data.get("acl_filtered", 0),
                "audit_id": artifact_data.get("audit_id"),
                "path": path,
                "attenuated": attenuated,
                "effective_roles": list(effective.roles) if attenuated else None,
                "relayed": relayed_public,
                "trace_id": trace_id,
                "audit_receipt": {"agent": self.agent_id, "seq": receipt["seq"], "hash": receipt["hash"],
                                  "completed_seq": done["seq"], "completed_hash": done["hash"]},
            }
            task.updated_at = time.time()
            self._emit(task, "artifact", art=task.artifacts[0])
            return _reply()
        except Exception as exc:
            task.state = "failed"
            task.message = _agent_message(f"Task execution failed: {type(exc).__name__}", task)
            task.updated_at = time.time()
            self.runtime.audit.append(
                "a2a.task.failed",
                principal.user_id,
                ref=trace_id,
                detail={"task_id": task_id, "error": type(exc).__name__, "trace_id": trace_id},
            )
            return _reply()

    # ---------------- 購読(SSE)と Push 通知 ----------------
    def _emit(self, task: A2ATask, kind: str, meta: dict[str, Any] | None = None,
              art: dict[str, Any] | None = None) -> None:
        for q in self._subscribers.get(task.id, []):
            q.put_nowait((kind, task, meta, art))
        if kind == "final":
            self._subscribers.pop(task.id, None)

    def subscribe(self, task_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(task_id, []).append(q)
        return q

    def _save_push_config(self, task_id: str, peer: PeerConfig, cfg: dict[str, Any]) -> None:
        # 通知先は相手の申告 URL ではなく、自分の設定にある相手の URL + /a2a/push に固定する(SSRF 対策)。
        # 申告 URL は記録だけ。token は相手が通知の真正性を確かめるための値
        self.db.put("a2a_push_configs", task_id, {"task_id": task_id, "peer": peer.name, "token": cfg.get("token", ""),
                                                  "declared_url": cfg.get("url", ""), "id": cfg.get("id") or "default"},
                    peer=peer.name)

    async def _push(self, task: A2ATask) -> bool:
        cfg = self.db.get("a2a_push_configs", task.id)
        if not cfg or cfg.get("peer") not in self.peers:
            return False
        peer = self.peers[cfg["peer"]]
        body = {"task": task.to_wire(proto.SPEC_VERSION, 0)}
        try:
            headers = await self._auth_headers(peer)
            headers["X-A2A-Notification-Token"] = str(cfg.get("token") or "")
            tid = (task.metadata or {}).get("trace_id")
            if tid:
                headers[proto.TRACEPARENT] = proto.make_traceparent(tid)
            resp = await self._post(peer, "/a2a/push", body, headers=headers)
            ok = resp.status_code == 200
        except Exception as exc:
            log.warning("A2A push to %s failed: %s", peer.name, exc)
            ok = False
        self.runtime.audit.append("a2a.push.sent", self.agent_id, ref=(task.metadata or {}).get("trace_id"),
                                  detail={"task_id": task.id, "peer": peer.name, "delivered": ok,
                                          "state": task.state})
        return ok

    def _push_op(self, req_id: Any, principal: Principal, peer: PeerConfig | None, method: str,
                 params: dict[str, Any], version: str) -> dict[str, Any]:
        """Create/Get/List/Delete TaskPushNotificationConfig(1.0)/ tasks/pushNotificationConfig/*(0.3)。"""
        task_id = str(params.get("taskId") or params.get("id") or params.get("task_id") or "")
        if not task_id and isinstance(params.get("parent"), str):
            task_id = params["parent"].split("/")[-1]
        task = self._owned_task(principal, task_id)
        if task is None:
            return proto.rpc_err(req_id, proto.ERR_TASK_NOT_FOUND, f"Task not found: {task_id}", version)
        m = method.lower()
        if "create" in m or m.endswith("/set"):
            if peer is None:
                return proto.rpc_err(req_id, proto.ERR_PUSH_NOT_SUPPORTED,
                                     "push notifications are delivered to registered peers only", version)
            raw = params.get("pushNotificationConfig") or params.get("config") or params
            cfg = proto.push_config_from_params({"configuration": {"pushNotificationConfig": raw}}) or {}
            self._save_push_config(task.id, peer, {**cfg, "url": cfg.get("url") or f"{peer.url}/a2a/push"})
        if "delete" in m:
            self.db.delete("a2a_push_configs", task.id)
            return proto.rpc_ok(req_id, {})
        cur = self.db.get("a2a_push_configs", task.id)
        if cur is None:
            return proto.rpc_ok(req_id, {"configs": []} if "list" in m else None)
        wire = {"taskId": task.id, "pushNotificationConfig": {"id": cur.get("id"), "url": cur.get("declared_url")}}
        return proto.rpc_ok(req_id, {"configs": [wire]} if "list" in m else wire)

    def receive_push(self, peer: PeerConfig, token: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """相手からの Push(自分が送った書き込み提案の結果)。送った相手・タスク・token が一致したものだけ受ける。"""
        kind, obj = proto.unwrap_stream_event(body)
        task_id = str(obj.get("id") if kind == "task" else obj.get("taskId") or "")
        rec = next((o for o in self.db.select("a2a_outbound", "peer=? AND task_id=?", (peer.name, task_id), limit=1)), None)
        if rec is None or not hmac_eq(str(rec.get("push_token") or ""), token or ""):
            self.runtime.audit.append("a2a.push.rejected", peer.name, detail={"peer": peer.name, "task_id": task_id})
            return None
        status = obj.get("status") or {}
        meta = obj.get("metadata") or {}
        rec["state"] = proto.state_from_wire(status.get("state"))
        rec["message"] = _extract_text(proto.parse_message(status.get("message")))[:500]
        rec["action"] = meta.get("action") or rec.get("action")
        if meta.get("execution_receipt"):
            rec["execution_receipt"] = meta["execution_receipt"]
        rec.setdefault("history", []).append({"ts": time.time(), "state": rec["state"], "via": "push"})
        rec["updated_at"] = time.time()
        self.db.put("a2a_outbound", rec["id"], rec, peer=peer.name, task_id=task_id)
        self.runtime.audit.append("a2a.push.received", peer.name, ref=rec.get("trace_id"),
                                  detail={"peer": peer.name, "task_id": task_id, "state": rec["state"],
                                          "trace_id": rec.get("trace_id"),
                                          "peer_receipt": rec.get("execution_receipt")})
        return rec

    async def _local_answer(self, principal: Principal, question: str, *, session_id: str,
                            top_k: int | None = None, entities: Any = None) -> dict[str, Any]:
        if self.runtime.answerer.enabled:
            return await self.runtime.ask(
                principal=principal, question=question, session_id=session_id, top_k=top_k, entities=entities,
            )
        return await self.runtime.search(principal=principal, query=question, top_k=top_k or 5, entities=entities)

    def _handle_get(self, req_id: Any, principal: Principal, params: dict[str, Any], version: str) -> dict[str, Any]:
        task = self._owned_task(principal, params.get("id"))
        if task is None:
            return proto.rpc_err(req_id, proto.ERR_TASK_NOT_FOUND, f"Task not found: {params.get('id')}", version)
        return proto.rpc_ok(req_id, task.to_wire(version, self._history_length(params)))

    def _handle_cancel(self, req_id: Any, principal: Principal, params: dict[str, Any], version: str) -> dict[str, Any]:
        task = self._owned_task(principal, params.get("id"))
        if task is None:
            return proto.rpc_err(req_id, proto.ERR_TASK_NOT_FOUND, f"Task not found: {params.get('id')}", version)
        if task.state in proto.TERMINAL_STATES:
            return proto.rpc_err(req_id, proto.ERR_TASK_NOT_CANCELABLE,
                                 f"Task {task.id} is already {task.state}", version)
        task.state = "canceled"
        task.message = _agent_message("Task canceled by caller.", task)
        task.updated_at = time.time()
        # 承認待ちの書き込み提案は取り下げる(承認画面から消える)
        for req in self.action_requests.values():
            if req.task_id == task.id and req.status == "pending":
                req.status = "canceled"
                self.action_requests.save(req.id, req)
                self.runtime.audit.append("a2a.action.canceled", principal.user_id, ref=req.trace_id,
                                          detail={"action_id": req.id, "trace_id": req.trace_id})
                task.metadata = {**task.metadata, "action": req.public()}
        self._store_task(task)
        self._emit(task, "final")
        return proto.rpc_ok(req_id, task.to_wire(version))

    def _handle_list(self, req_id: Any, principal: Principal, params: dict[str, Any], version: str) -> dict[str, Any]:
        """ListTasks(1.0): 呼び出し主体自身のタスクだけを新しい順に返す。"""
        mine = (self._tasks.values(limit=self._max_tasks) if principal.is_admin
                else self._tasks.values("owner=?", (principal.user_id,), limit=self._max_tasks))
        if params.get("contextId"):
            mine = [t for t in mine if t.context_id == str(params["contextId"])]
        if params.get("status"):
            want = proto.state_from_wire(params["status"])
            mine = [t for t in mine if t.state == want]
        mine.sort(key=lambda t: t.updated_at, reverse=True)
        try:
            size = min(100, max(1, int(params.get("pageSize") or 50)))
            offset = max(0, int(params.get("pageToken") or 0))
        except (TypeError, ValueError):
            return proto.rpc_err(req_id, proto.ERR_INVALID_PARAMS, "invalid pageSize/pageToken", version)
        page = mine[offset:offset + size]
        hl = self._history_length(params)
        return proto.rpc_ok(req_id, {
            "tasks": [t.to_wire(version, 0 if hl is None else hl) for t in page],
            "nextPageToken": str(offset + size) if offset + size < len(mine) else "",
            "pageSize": size,
            "totalSize": len(mine),
        })

    def _store_task(self, task: A2ATask) -> None:
        is_new = task.id not in self._tasks
        self._tasks[task.id] = task
        if is_new and len(self._tasks) > self._max_tasks:
            self._tasks.prune(self._max_tasks)
