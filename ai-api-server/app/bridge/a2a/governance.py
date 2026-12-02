"""A2AAdapter の連携統制: Peer 状態の永続化・招待・方針変更・トークン発行・デモ用の可視化と指標。

A2AAdapter(app/bridge/a2a/__init__.py)が多重継承で束ねる。メソッド本体は旧 a2a.py から無変更で移した。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

import httpx

from app.bridge import a2a_protocol as proto
from app.bridge import a2a_policy as policy_mod
from app.bridge.acl import Principal
from app.services.rate_limit import SlidingWindowLimiter

from app.bridge.a2a.models import A2AGateError, IncomingInvitation, MAX_INCOMING_INVITATIONS, PeerConfig, _new_invite_code, hmac_eq, log


class GovernanceMixin:

    # ---------------- 永続化の補助 ----------------
    @staticmethod
    def _policy_of(p: PeerConfig) -> dict[str, Any]:
        return {"status": p.status, "allowed_roles": sorted(p.allowed_roles), "relay_to": list(p.relay_to),
                "relay_roles": list(p.relay_roles), "allowed_actions": list(p.allowed_actions),
                "rate_per_min": p.rate_per_min}

    def _apply_policy(self, p: PeerConfig, pol: dict[str, Any]) -> None:
        kw: dict[str, Any] = {}
        if "allowed_roles" in pol:
            kw["allowed_roles"] = frozenset(pol["allowed_roles"])
        for k in ("relay_to", "relay_roles", "allowed_actions"):
            if k in pol:
                kw[k] = tuple(pol[k])
        if "rate_per_min" in pol:
            kw["rate_per_min"] = int(pol["rate_per_min"])
            if kw["rate_per_min"] != p.rate_per_min and hasattr(self, "_inbound_limiters"):
                self._inbound_limiters[p.name] = SlidingWindowLimiter(kw["rate_per_min"], 60)
        p.set_quiet(**kw)

    def _live_overrides(self, name: str) -> dict[str, Any]:
        return dict((self._peer_rows.get(name) or {}).get("policy") or {})

    def _load_peer_state(self) -> None:
        """DB の Peer 状態(他プロセス・再起動前の変更を含む)を設定値の上に重ねる。"""
        self._peer_rows = self.db.load_peer_states()
        for name, p in self.peers.items():
            row = self._peer_rows.get(name)
            pol = {**self._yaml_policy[name], **((row or {}).get("policy") or {})}
            self._apply_policy(p, pol)
            if row:
                p.set_quiet(status=row["status"], invite_code=row["invite_code"])

    def _save_peer(self, p: PeerConfig) -> None:
        self.db.save_peer_state(p.name, p.status, p.invite_code, self._live_overrides(p.name))
        self._peer_rows.setdefault(p.name, {}).update(
            {"status": p.status, "invite_code": p.invite_code, "policy": self._live_overrides(p.name)})

    def refresh_peers(self) -> None:
        self._load_peer_state()

    def initial_status(self, name: str) -> str:
        return str(self._live_overrides(name).get("status") or self._yaml_policy[name]["status"])

    # ---------------- 受信の入口(相手の特定・遮断・回数) ----------------
    @staticmethod
    def _guess_id(name: str) -> str:
        low = name.lower()
        for k in ("crm", "erp", "logistics"):
            if k in low:
                return k
        return (low.split() or ["agent"])[0]

    # ---------------- Governance & Real Mutual Invitation ----------------
    def _touch_governance(self) -> None:
        self._gov_changed_at = time.time()

    def maybe_expire_governance(self) -> bool:
        """公開デモで変更されたガバナンス状態が TTL を過ぎていれば初期状態へ戻す。"""
        if self._gov_changed_at is None or self.governance_ttl_sec <= 0:
            return False
        if time.time() - self._gov_changed_at < self.governance_ttl_sec:
            return False
        self.reset_governance_demo(reason="ttl")
        return True

    def governance_expires_in(self) -> int | None:
        if self._gov_changed_at is None or self.governance_ttl_sec <= 0:
            return None
        return max(0, int(self.governance_ttl_sec - (time.time() - self._gov_changed_at)))

    @staticmethod
    def _mask(code: str) -> str:
        return f"{code[:7]}…" if code else ""

    def peer_summary(self, principal: Principal | None = None) -> list[dict[str, Any]]:
        return [
            {
                "name": p.name,
                "description": p.description,
                "status": self._demo_peer_status.get(p.name, p.status),
                "allowed_roles": sorted(p.allowed_roles),
                "allowed": (principal is None or p.allows(principal))
                and self._demo_peer_status.get(p.name, p.status) == "active",
                "role_allowed": principal is None or p.allows(principal),
                "auth_configured": bool(p.api_key),
                "inbound_bound": bool(p.inbound_user_id),
                "relay_to": list(p.relay_to),
                "accepts_relay": bool(p.relay_roles),
                "auth": p.auth,
                "allowed_actions": list(p.allowed_actions),
                # 招待コードは推測不能な値だが、公開画面には先頭だけ出す(承認は相手の認証に紐づくため単独では使えない)
                "invite_code": self._mask(p.invite_code),
            }
            for p in self.peers.values()
        ]

    def list_incoming_invitations(self) -> list[dict[str, Any]]:
        invs = sorted(self.incoming_invitations.values(), key=lambda x: x.created_at, reverse=True)
        return [inv.to_dict() for inv in invs]

    def set_discoverable(self, discoverable: bool) -> None:
        # 互換名を維持しつつ、公開デモ用状態だけを変更する。
        self.demo_discoverable = discoverable
        self._touch_governance()
        self.runtime.audit.append(
            "a2a.governance.demo_publish_changed", "demo-governance", detail={"discoverable": discoverable},
        )

    def set_peer_status(self, peer_name: str, status: str) -> PeerConfig:
        if status not in ("active", "invited", "rejected", "blocked"):
            raise ValueError(f"Unsupported peer status: {status}")
        peer = self._peer(peer_name)
        self._demo_peer_status[peer_name] = status
        if status == "invited":
            peer.invite_code = peer.invite_code or _new_invite_code()
        elif status == "active":
            peer.invite_code = ""
        elif status == "blocked":
            peer.invite_code = ""
        self._touch_governance()
        self.runtime.audit.append(
            "a2a.governance.status_changed",
            "demo-governance",
            detail={"peer": peer_name, "status": status, "scope": "demo"},
        )
        return peer

    async def send_peer_invitation(
        self,
        peer_name: str,
        note: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Send a real authenticated A2A invitation to a configured peer system."""
        peer = self._peer(peer_name)
        if peer.status == "blocked":
            raise ValueError("blocked peer must be unblocked before inviting")
        code = _new_invite_code()
        prev_status, prev_code = peer.status, peer.invite_code
        peer.status = "invited"
        peer.invite_code = code
        self._touch_governance()

        # 差出人は相手側の設定(inbound_user_id)とキーで決まる。ここで送る名前は表示用
        payload = {
            "invite_code": code,
            "from_agent": self.agent_name,
            "note": note or f"{self.agent_name} からの A2A 連携招待リクエスト",
        }
        delivered = False
        remote_status = 0
        try:
            resp = await self._post(peer, "/a2a/invitations", payload, client=client)
            remote_status = resp.status_code
            delivered = resp.status_code == 200
        except Exception as exc:
            log.warning("A2A invitation send to %s failed: %s", peer_name, exc)
        if not delivered:
            # 届かなかった招待で既存の連携を落とさない(相手は何も受け取っていない)
            peer.status, peer.invite_code = prev_status, prev_code
        else:
            self._demo_peer_status[peer_name] = "invited"

        self.runtime.audit.append(
            "a2a.governance.invitation_sent",
            "demo-governance",
            detail={"peer": peer_name, "invite_code": code, "delivered": delivered, "remote_status": remote_status},
        )
        return {
            "peer": peer.name,
            "status": peer.status,
            "invite_code": self._mask(code),
            "delivered": delivered,
            "remote_status": remote_status,
        }

    def receive_invitation(
        self,
        peer: PeerConfig,
        *,
        invite_code: str,
        from_agent: str = "",
        note: str = "",
    ) -> IncomingInvitation:
        """認証済み Peer からの招待を受ける。差出人(from_peer_name)はキーから決めた peer.name。"""
        existing = self.incoming_invitations.get(invite_code)
        if existing is not None and (existing.from_peer_name != peer.name or existing.status != "pending"):
            # 別の Peer の招待や処理済みの記録を、同じコードで上書きさせない
            self.runtime.audit.append("a2a.task.rejected", peer.inbound_user_id or peer.name,
                                      detail={"peer": peer.name, "reason": "invite_code_conflict", "path": []})
            raise A2AGateError(409, "invite_code already in use")
        # 同じ相手からの未処理の招待は最新の1件だけ残す(コードの使い回し・溜め込みを防ぐ)
        for code, inv in list(self.incoming_invitations.items()):
            if inv.from_peer_name == peer.name and inv.status == "pending":
                self.incoming_invitations.pop(code, None)
        while len(self.incoming_invitations) >= MAX_INCOMING_INVITATIONS:
            oldest = min(self.incoming_invitations.values(), key=lambda x: x.created_at)
            self.incoming_invitations.pop(oldest.invite_code, None)
        inv = IncomingInvitation(
            invite_code=invite_code,
            from_agent=(from_agent or peer.name)[:120],
            from_peer_name=peer.name,
            status="pending",
            note=note[:300],
        )
        self.incoming_invitations[invite_code] = inv
        self._touch_governance()
        self.runtime.audit.append(
            "a2a.governance.invitation_received",
            peer.name,
            detail={"invite_code": invite_code, "from_agent": inv.from_agent},
        )
        return inv

    async def respond_to_invitation(
        self,
        invite_code: str,
        decision: str,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Approve or reject an incoming invitation and notify the sender agent over HTTP."""
        if decision not in ("approve", "reject"):
            raise ValueError(f"Unsupported decision: {decision}")
        inv = self.incoming_invitations.get(invite_code)
        if not inv:
            raise KeyError(f"Unknown invitation: {invite_code}")
        if inv.status not in ("pending", "approved_pending_callback", "rejected_pending_callback"):
            raise ValueError(f"invitation already {inv.status}")
        if inv.status.endswith("_pending_callback"):
            decision = "approve" if inv.status.startswith("approved") else "reject"
        peer = self.peers.get(inv.from_peer_name)
        callback_delivered = False
        callback_status = 0
        if peer is not None:
            # 相手側の ACK を受け取るまで自分側の状態は変更しない。
            decision_status = "approved" if decision == "approve" else "rejected"
            payload = {"decision": decision_status, "from_agent": self.agent_name}
            try:
                resp = await self._post(peer, f"/a2a/invitations/{invite_code}/decision", payload, client=client)
                callback_status = resp.status_code
                callback_delivered = resp.status_code == 200
            except Exception as exc:
                log.warning("A2A invitation decision callback to %s failed: %s", peer.name, exc)

        # 対向がこちらの返答を確認するまでは local Peer を active/rejected にしない。
        # 配送失敗時は pending のまま再試行でき、両側の状態が勝手に分岐しない。
        if callback_delivered:
            inv.status = "approved" if decision == "approve" else "rejected"
            self.incoming_invitations.save(invite_code, inv)
            if peer is not None and peer.status != "blocked":
                peer.status = "active" if decision == "approve" else "rejected"
                self._demo_peer_status[peer.name] = peer.status
                if decision == "approve":
                    peer.invite_code = ""
        else:
            inv.status = f"{decision_status}_pending_callback"
            self.incoming_invitations.save(invite_code, inv)
        self._touch_governance()

        self.runtime.audit.append(
            "a2a.governance.invitation_responded",
            "demo-governance",
            detail={
                "invite_code": invite_code,
                "decision": "approved" if decision == "approve" else "rejected",
                "local_status": inv.status,
                "from_peer": inv.from_peer_name,
                "callback_delivered": callback_delivered,
            },
        )
        return {
            "invitation": inv.to_dict(),
            "callback_delivered": callback_delivered,
            "callback_status": callback_status,
            "pending_confirmation": not callback_delivered,
        }

    async def retry_invitation_decision(
        self, invite_code: str, client: httpx.AsyncClient | None = None
    ) -> dict[str, Any]:
        """Retry callback delivery for an invitation waiting for the sender ACK."""
        inv = self.incoming_invitations.get(invite_code)
        if inv is None or not inv.status.endswith("_pending_callback"):
            raise KeyError(f"No invitation callback pending: {invite_code}")
        decision = "approve" if inv.status.startswith("approved") else "reject"
        return await self.respond_to_invitation(invite_code, decision, client=client)

    def receive_invitation_decision(
        self,
        peer: PeerConfig,
        *,
        invite_code: str,
        decision: str,
        from_agent: str = "",
    ) -> PeerConfig | None:
        """自分が送った招待への回答。招待を送った相手(認証済み)からの、そのコードの回答だけを受ける。"""
        # 招待の受信側で承認して返す場合、送信側の逆方向 Peer は active のままのことがある。
        # 認証済み Peer と、送信側が実際に発行した未使用コードだけで照合する。
        matched = peer if (peer.invite_code and hmac_eq(peer.invite_code, invite_code)) else None
        if matched is not None:
            matched.status = "active" if decision == "approved" else "rejected"
            self._demo_peer_status[matched.name] = matched.status
            if matched.status == "active":
                matched.invite_code = ""
            self._touch_governance()
        self.runtime.audit.append(
            "a2a.governance.invitation_decision_received",
            peer.name,
            detail={
                "invite_code": invite_code,
                "decision": decision,
                "matched_peer": matched.name if matched else None,
                "from_agent": from_agent[:120],
            },
        )
        return matched

    def reset_governance_demo(self, reason: str = "manual") -> None:
        self.demo_discoverable = self._initial_discoverable
        self.incoming_invitations.clear()
        self._demo_peer_status = {name: "active" for name in self._initial_peer_names}
        self._demo_policy = {}
        # 公開デモの招待で変わった実際の連携状態も、設定(承認済みの方針を含む)の値へ戻す
        for name, p in self.peers.items():
            init = self.initial_status(name)
            if p.status != init or p.invite_code:
                p.set_quiet(status=init, invite_code="")
                self._save_peer(p)
        self._gov_changed_at = None
        self.runtime.audit.append("a2a.governance.reset", "demo-governance", detail={"reason": reason})

    def topology(self) -> dict[str, Any]:
        """自分から見た信頼関係(直接の Peer と中継ルール)。相手の Peer 一覧は相手しか知らない。"""
        edges = []
        for p in self.peers.values():
            status = self._demo_peer_status.get(p.name, p.status)
            edges.append({"from": self.agent_id, "to": p.name, "kind": "delegate", "status": status,
                          "allowed_roles": sorted(p.allowed_roles)})
            for t in p.relay_to:
                edges.append({"from": p.name, "to": t, "via": self.agent_id, "kind": "relay",
                          "status": "active" if (status == "active" and self.peers.get(t)
                                                     and self._demo_peer_status.get(t, self.peers[t].status) == "active") else "inactive"})
        return {
            "self": {"id": self.agent_id, "name": self.agent_name, "max_hops": self.max_hops},
            "peers": [{"id": p.name, "status": self._demo_peer_status.get(p.name, p.status), "description": p.description,
                       "accepts_relay": bool(p.relay_roles), "relay_roles": list(p.relay_roles)}
                      for p in self.peers.values()],
            "edges": edges,
        }

    def inbound_log(self, limit: int = 20) -> list[dict[str, Any]]:
        """受信した A2A 依頼の記録(質問本文は持たない)。経路と縮退の有無を見せるためのもの。"""
        out = []
        for e in self.runtime.audit.query(kind="a2a.task.*", limit=limit * 3):
            if e["kind"] not in ("a2a.task.received", "a2a.task.rejected"):
                continue
            d = e.get("detail") or {}
            out.append({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(e["ts"])),
                "kind": "received" if e["kind"] == "a2a.task.received" else "rejected",
                "peer": d.get("peer"),
                "path": d.get("path") or [],
                "attenuated": bool(d.get("attenuated")),
                "effective_roles": (d.get("principal") or {}).get("roles") if d.get("attenuated") else None,
                "reason": d.get("reason"),
                "audit_seq": e.get("seq"),
            })
            if len(out) >= limit:
                break
        return out

    async def acl_probe(self, peer_name: str, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
        """設定済みの「機密を狙う質問」を自分の Peer キーで相手に投げ、漏洩がないかを判定する。"""
        peer = self._peer(peer_name)
        probe = peer.acl_probe or {}
        question = str(probe.get("question") or "")
        if not question:
            raise KeyError(f"no acl_probe configured for {peer_name}")
        r = await self._delegate_safe(peer_name, question, session_id=f"probe-{uuid.uuid4().hex}",
                                      metadata={"a2a_chain": []}, client=client)
        answer = r.get("answer") or ""
        marker = str(probe.get("secret_marker") or "")
        meta = r.get("metadata") or {}
        return {
            "peer": peer_name,
            "question": question,
            "secret_entity": probe.get("secret_entity"),
            "state": r.get("status"),
            "answer": answer,
            "acl_filtered": meta.get("acl_filtered"),
            "audit_id": meta.get("audit_id"),
            "cited_entities": r.get("cited_entities") or [],
            "leaked": bool(marker and marker in answer)
            or bool(probe.get("secret_entity") and probe.get("secret_entity") in (r.get("cited_entities") or [])),
            "error": r.get("error") if r.get("status") not in ("completed", "input-required") else None,
        }

    async def verify_peer_auth(
        self,
        peer_name: str,
        mode: str = "valid",
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """相手の /a2a に実際に認証をかけてみる(LLM は呼ばない)。

        valid    : client_credentials で短命トークンを取得 → そのトークンで GetTask
        static   : 長期の固定キーを /a2a に直接載せる(相手が固定キーを廃止していれば 401)
        invalid  : でたらめなキー / anonymous: 認証ヘッダなし
        """
        peer = self._peer(peer_name)
        rpc_body = {
            "jsonrpc": "2.0",
            "id": f"auth-probe-{uuid.uuid4().hex[:6]}",
            "method": "GetTask",
            "params": {"id": "auth-probe-nonexistent"},
        }
        headers = {"Content-Type": "application/json", proto.VERSION_HEADER: proto.SPEC_VERSION}
        steps: list[dict[str, Any]] = []
        if mode == "valid":
            self.token_client.invalidate(peer.name)
            t0 = time.monotonic()
            try:
                auth = await self._auth_headers(peer, client)
                headers.update(auth)
                tok = auth.get("Authorization", "")[7:]
                claims = {}
                if tok.count(".") == 2:
                    import base64 as _b64
                    seg = tok.split(".")[1]
                    claims = json.loads(_b64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
                steps.append({"step": "POST /a2a/oauth/token (client_credentials)",
                              "http_status": 200, "latency_ms": int((time.monotonic() - t0) * 1000),
                              "token_claims": {k: claims.get(k) for k in ("iss", "aud", "sub", "scope", "exp")}
                              if claims else None,
                              "note": "長期の秘密はトークン発行にだけ使い、/a2a には 5 分の JWT だけを載せる"
                              if claims else "相手がトークン発行に未対応のため固定キーで接続"})
                header_sent = "Authorization: Bearer <短命 JWT (マスク済)>" if claims else \
                    "Authorization: Bearer <固定キー (マスク済)>"
            except httpx.HTTPStatusError as e:
                steps.append({"step": "POST /a2a/oauth/token", "http_status": e.response.status_code})
                return {"peer": peer.name, "mode": mode, "http_status": e.response.status_code,
                        "authenticated": False, "header_sent": "(トークン取得に失敗)", "steps": steps,
                        "response_excerpt": {}, "summary": f"トークン発行が HTTP {e.response.status_code} で拒否されました"}
        elif mode == "static":
            if peer.api_key:
                headers["Authorization"] = f"Bearer {peer.api_key}"
            header_sent = "Authorization: Bearer <長期の固定キー (マスク済)>"
        elif mode == "invalid":
            headers["Authorization"] = "Bearer invalid-demo-key-0000"
            header_sent = "Authorization: Bearer invalid-demo-key-0000"
        else:
            header_sent = "(認証ヘッダなし / 匿名)"

        resp = await self._post(peer, proto.RPC_PATH, rpc_body, headers=headers, client=client)

        try:
            body = resp.json()
        except Exception:
            body = {"raw": resp.text[:200]}
        steps.append({"step": "POST /a2a (GetTask)", "http_status": resp.status_code})

        authenticated = resp.status_code == 200
        detail = body.get("detail", "") if isinstance(body, dict) else ""
        if authenticated:
            summary = "HTTP 200: 認証成功（短命トークンが検証され、最小権限の Agent 主体として JSON-RPC 層へ到達）"
        elif resp.status_code == 401 and mode == "static":
            summary = f"HTTP 401: 固定キーの直接利用は拒否（{detail}）— 相手は OAuth2 の短命トークンだけを受け付ける"
        elif resp.status_code == 401:
            summary = f"HTTP 401: 認証拒否（{detail or 'API key required'} — 匿名・不正キーは即座に遮断）"
        elif resp.status_code == 403:
            summary = f"HTTP 403: 認証は通ったが相手側の方針で拒否（{detail or 'forbidden'} — 相手がこちらを遮断/未承認）"
        else:
            summary = f"HTTP {resp.status_code}: {body}"

        return {
            "peer": peer.name,
            "mode": mode,
            "http_status": resp.status_code,
            "authenticated": authenticated,
            "header_sent": header_sent,
            "response_excerpt": body,
            "steps": steps,
            "summary": summary,
        }

    # ---------------- 認証: トークン発行と検証 ----------------
    def issue_token(self, client_id: str, client_secret: str) -> dict[str, Any]:
        """OAuth2 client_credentials。登録済み Peer の有効なキーにだけ、この Agent 宛ての短命トークンを出す。"""
        principal = self.runtime.resolver.check_key(client_secret) if client_secret else None
        peer = self.peer_for_principal(principal) if principal else None
        if principal is None or peer is None or (client_id and client_id != principal.user_id):
            self.runtime.audit.append("a2a.auth.token_denied", client_id[:64] or "unknown",
                                      detail={"reason": "invalid_client"})
            raise A2AGateError(401, "invalid_client")
        self.refresh_peers()
        if peer.status == "blocked":
            self._audit_reject(principal, peer, "blocked")
            raise A2AGateError(403, "peer is blocked by local governance policy")
        tok = self.tokens.issue(principal.user_id, peer=peer.name)
        claims = tok.pop("_claims")
        self.runtime.audit.append("a2a.auth.token_issued", principal.user_id,
                                  detail={"peer": peer.name, "jti": claims["jti"], "kid": self.tokens.signing_kid,
                                          "exp": claims["exp"]})
        return tok

    def principal_from_token(self, token: str) -> Principal:
        from app.bridge.a2a_auth import TokenError
        try:
            claims = self.tokens.verify(token)
        except TokenError as e:
            raise A2AGateError(401, str(e)) from None
        principal = self.runtime.resolver.principal_for_user(str(claims.get("sub") or ""))
        peer = self.peer_for_principal(principal) if principal else None
        # キーを失効させれば(=auth.api_keys から外す/期限切れ)発行済みトークンも次の検証で使えなくなる
        if principal is None or peer is None or peer.name != claims.get("peer"):
            raise A2AGateError(401, "token subject is no longer a valid peer")
        return principal

    # ---------------- ガバナンス: 方針の変更申請と承認(四つの目) ----------------
    def demo_overlay(self) -> dict[str, dict[str, Any]]:
        self.maybe_expire_governance()
        return {n: {"status": self._demo_peer_status.get(n, "active"),
                    **{k: v for k, v in (self._demo_policy.get(n) or {}).items() if k != "status"}}
                for n in self.peers}

    def effective_policy(self, scope: str = "live") -> dict[str, dict[str, Any]]:
        self.refresh_peers()
        live = {n: self._policy_of(p) for n, p in self.peers.items()}
        if scope != "demo":
            return live
        return {n: {**pol, **(self._demo_policy.get(n) or {}), "status": self._demo_peer_status.get(n, "active")}
                for n, pol in live.items()}

    def propose_policy_change(self, scope: str, peer: str, field_name: str, value: Any, reason: str,
                              actor: str) -> policy_mod.PolicyChange:
        if peer not in self.peers:
            raise policy_mod.PolicyError(f"unknown peer: {peer}", 404)
        new = policy_mod.normalize(field_name, value, known_peers=set(self.peers),
                                   known_actions=set(self.actions.specs))
        old = self.effective_policy(scope)[peer].get(field_name)
        if old == new:
            raise policy_mod.PolicyError("no change")
        pending = [c for c in self.policy_changes.values("scope=? AND status=?", (scope, "proposed"))
                   if c.peer == peer and c.field == field_name]
        if pending:
            raise policy_mod.PolicyError("a pending change for this field already exists", 409)
        ch = policy_mod.new_change(scope, peer, field_name, old, new, reason, actor)
        self.policy_changes[ch.id] = ch
        self.policy_changes.prune(200)
        self.runtime.audit.append("a2a.policy.proposed", actor, detail={**ch.to_dict()})
        if scope == "demo":
            self._touch_governance()
        return ch

    def decide_policy_change(self, change_id: str, decision: str, actor: str) -> policy_mod.PolicyChange:
        ch = self.policy_changes.get(change_id)
        if ch is None:
            raise policy_mod.PolicyError("unknown change", 404)
        if ch.status != "proposed":
            raise policy_mod.PolicyError(f"change already {ch.status}", 409)
        if actor == ch.proposed_by:
            # 四つの目の原則: 申請者本人は承認も却下もできない
            raise policy_mod.PolicyError("proposer cannot decide their own change (four-eyes principle)", 403)
        ch.decided_by, ch.decided_at = actor[:64], time.time()
        if decision != "approve":
            ch.status = "rejected"
        elif self.effective_policy(ch.scope)[ch.peer].get(ch.field) != ch.old:
            ch.status = "conflict"  # 申請後に同じ項目が変わった。古い前提で上書きしない
        else:
            ch.status = "applied"
            if ch.scope == "demo":
                if ch.field == "status":
                    self._demo_peer_status[ch.peer] = ch.new
                else:
                    self._demo_policy.setdefault(ch.peer, {})[ch.field] = ch.new
                self._touch_governance()
            else:
                row = self._peer_rows.setdefault(ch.peer, {"status": self.peers[ch.peer].status,
                                                           "invite_code": "", "policy": {}})
                row.setdefault("policy", {})[ch.field] = ch.new
                p = self.peers[ch.peer]
                self._apply_policy(p, {ch.field: ch.new})
                if ch.field == "status":
                    p.set_quiet(status=ch.new)
                self._save_peer(p)
        self.policy_changes.save(ch.id, ch)
        self.runtime.audit.append(f"a2a.policy.{ch.status}", actor, detail={**ch.to_dict()})
        return ch

    def list_policy_changes(self, scope: str, limit: int = 30) -> list[dict[str, Any]]:
        return [c.to_dict() for c in self.policy_changes.values("scope=?", (scope,), limit=limit)]

    def policy_yaml(self, scope: str = "live") -> str:
        lines = ["a2a:", f"  id: {self.agent_id}", "  peers:"]
        for n, pol in self.effective_policy(scope).items():
            lines.append(f"    - name: {n}")
            for k in ("status", "allowed_roles", "relay_to", "relay_roles", "allowed_actions", "rate_per_min"):
                v = pol.get(k)
                if isinstance(v, list):
                    if not v:
                        continue
                    v = "[" + ", ".join(v) + "]"
                lines.append(f"      {k}: {v}")
        return "\n".join(lines)

    # ---------------- 可観測性: 監査ログからの集計 ----------------
    def metrics(self, window_sec: int = 86400) -> dict[str, Any]:
        since = time.time() - window_sec
        rows = [r for r in self.runtime.audit.query(kind="a2a.*", limit=1000) if r["ts"] >= since]
        count: dict[str, int] = {}
        reasons: dict[str, int] = {}
        per_peer: dict[str, dict[str, Any]] = {}
        latencies: list[int] = []
        traces: set[str] = set()
        for r in rows:
            k = r["kind"]
            count[k] = count.get(k, 0) + 1
            d = r.get("detail") or {}
            if d.get("trace_id"):
                traces.add(d["trace_id"])
            if k == "a2a.task.rejected":
                reason = str(d.get("reason") or "unknown").split(":")[0]
                reason = re.sub(r"\s*\(.*\)$", "", reason)
                reasons[reason] = reasons.get(reason, 0) + 1
            if k == "a2a.delegated":
                for peer, st in (d.get("peer_statuses") or {}).items():
                    pp = per_peer.setdefault(peer, {"calls": 0, "statuses": {}, "latency": []})
                    pp["calls"] += 1
                    pp["statuses"][st] = pp["statuses"].get(st, 0) + 1
                    ms = (d.get("peer_latency_ms") or {}).get(peer)
                    if isinstance(ms, int):
                        pp["latency"].append(ms)
                        latencies.append(ms)

        def pct(xs: list[int], q: float) -> int | None:
            if not xs:
                return None
            xs = sorted(xs)
            return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]

        peers_out = {n: {"calls": v["calls"], "statuses": v["statuses"], "p50_ms": pct(v["latency"], .5),
                         "p95_ms": pct(v["latency"], .95)} for n, v in per_peer.items()}
        return {
            "agent_id": self.agent_id, "window_sec": window_sec, "traces": len(traces),
            "inbound": {"received": count.get("a2a.task.received", 0), "completed": count.get("a2a.task.completed", 0),
                        "rejected": count.get("a2a.task.rejected", 0), "failed": count.get("a2a.task.failed", 0),
                        "rejected_by_reason": reasons},
            "outbound": {"federated": count.get("a2a.delegated", 0), "p50_ms": pct(latencies, .5),
                         "p95_ms": pct(latencies, .95), "peers": peers_out},
            "actions": {k.split(".")[-1]: count.get(k, 0) for k in
                        ("a2a.action.proposed", "a2a.action.approved", "a2a.action.rejected",
                         "a2a.action.executed", "a2a.action.undone", "a2a.action.sent")},
            "pending_approvals": sum(1 for a in self.action_requests.values(limit=200) if a.status == "pending"),
            "auth": {"tokens_issued": count.get("a2a.auth.token_issued", 0),
                     "tokens_denied": count.get("a2a.auth.token_denied", 0),
                     "signing_kid": self.tokens.signing_kid, "token_ttl_sec": self.tokens.ttl,
                     "static_keys_accepted": self.tokens.accept_static_keys},
            "push": {"sent": count.get("a2a.push.sent", 0), "received": count.get("a2a.push.received", 0)},
            "policy": {"proposed": count.get("a2a.policy.proposed", 0), "applied": count.get("a2a.policy.applied", 0)},
            "audit_chain": self.runtime.audit.verify(),
        }
