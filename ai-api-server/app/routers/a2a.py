"""
A2A (Agent-to-Agent) Protocol Router.

  GET  /.well-known/agent-card.json   A2A 1.0 Agent Card discovery (public capability metadata)
  POST /a2a                           JSON-RPC 2.0 binding                                         [key]
                                      A2A-Version: 1.0 → SendMessage / GetTask / CancelTask / ListTasks
                                      ヘッダなし(=0.3) → message/send / tasks/get / tasks/cancel
  GET  /api/a2a/peers                 List configured peer agents                                  [key]
  POST /api/a2a/federated-ask         Local Bridge + parallel A2A peer delegation                  [key]
  GET  /api/a2a/demo/peers            公開デモ: 指定ペルソナが委譲できる Peer の一覧
  POST /api/a2a/demo/federated-ask    公開デモ: 指定ペルソナの権限でローカル回答 + Peer 委譲(+統合回答)
  GET  /api/a2a/demo/topology         公開デモ: 自分から見た信頼関係(直接 Peer と中継ルール)
  GET  /api/a2a/demo/inbound-log      公開デモ: 受信した A2A 依頼の経路・縮退の記録(本文なし)
  POST /api/a2a/demo/acl-probe        公開デモ: 設定済みの機密狙いの質問を Peer に投げ、漏洩がないか判定

受信の入口(/a2a, /a2a/invitations*)は、キーから引いた主体を自分の設定(peers[].inbound_user_id)で
Peer に対応づける。遮断・未承認の Peer は 403、Peer ごとの回数上限を超えたら 429。
公開デモのガバナンス操作は全訪問者で共有されるため、IP ごとに回数を絞り、TTL で初期状態へ戻す。

[key] の経路は匿名主体を拒否する。federated-ask は本 Agent の Peer 用キーで相手を呼ぶため、
匿名を通すと「キーなしの利用者が Agent の権限で相手システムを読む」昇格経路になる。
公開ページからは demo 経路だけを使い、ペルソナ・回数制限・応答の許可リストは
/api/bridge/demo と同じ DemoGateway の不変条件に従う(app/bridge/demo.py)。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.bridge import a2a_protocol as proto
from app.bridge import demo as demo_api
from app.bridge.a2a import A2AGateError
from app.bridge.a2a_auth import TOKEN_PATH, looks_like_jwt, parse_basic
from app.bridge.a2a_policy import PolicyError
from app.bridge.acl import ANONYMOUS, Principal, require_admin
from app.bridge.demo import DemoGateway, Persona, client_ip
from app.bridge.runtime import BridgeRuntime
from app.deps import get_bridge
from app.public_errors import AI_RATE_LIMITED, AI_UNAVAILABLE, log_upstream
from app.services.ai_client import AIProviderError, AIRateLimitError
from app.services.rate_limit import SlidingWindowLimiter

router = APIRouter(tags=["a2a"])

# 公開デモのガバナンス変更(遮断・招待など)の回数。読み取りは DemoGateway.read_limiter を使う
_gov_limiter = SlidingWindowLimiter(30, 600)


def _gate(bridge: BridgeRuntime, principal: Principal, purpose: str):
    try:
        return bridge.a2a.check_inbound(principal, purpose=purpose)
    except A2AGateError as e:
        raise HTTPException(status_code=e.status, detail=e.message) from None


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


def _principal_dep(request: Request, bridge: BridgeRuntime = Depends(get_bridge)) -> Principal:
    """A2A の入口の主体。Peer は OAuth2 の短命トークン(JWT)で来る。固定キーは
    a2a.auth.accept_static_keys が true のときだけ(移行期間用)。運用者キーは従来どおり。"""
    token = _bearer(request)
    if token and looks_like_jwt(token):
        try:
            return bridge.a2a.principal_from_token(token)
        except A2AGateError as e:
            raise HTTPException(status_code=e.status, detail=e.message,
                                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}) from None
    principal = bridge.resolver.resolve(request)
    if principal is ANONYMOUS:
        raise HTTPException(status_code=401, detail="API key required")
    if not bridge.a2a.tokens.accept_static_keys and bridge.a2a.peer_for_principal(principal) is not None:
        bridge.a2a.runtime.audit.append("a2a.auth.static_key_refused", principal.user_id, detail={})
        raise HTTPException(status_code=401,
                            detail=f"static peer keys are disabled; obtain a token at {TOKEN_PATH} (client_credentials)",
                            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
    return principal


def _trace_of(request: Request) -> str | None:
    tp = proto.parse_traceparent(request.headers.get(proto.TRACEPARENT))
    return tp[0] if tp else None


class FederatedAskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    peers: list[str] | None = None
    session_id: str = Field(default="federated", max_length=100)
    top_k: int | None = Field(default=None, ge=1, le=20)


@router.get(proto.WELL_KNOWN_PATH)
def agent_card(request: Request, bridge: BridgeRuntime = Depends(get_bridge)):
    if not bridge.a2a.enabled:
        raise HTTPException(status_code=404, detail="A2A adapter is disabled")
    if not bridge.a2a.discoverable:
        raise HTTPException(status_code=404, detail="Agent Card publication is currently disabled (non-discoverable)")
    base_url = str(request.base_url).rstrip("/")
    card = bridge.a2a.agent_card(base_url=base_url)
    body = json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # 仕様 8.6: Cache-Control と ETag(内容ハッシュ)。If-None-Match が一致すれば 304
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {"Cache-Control": "public, max-age=300", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


# 1日クォータの対象(既存システムに問い合わせが届く送信系)。取得・購読・取消は毎分レートだけ数える
_BILLABLE_METHODS = frozenset({"SendMessage", "SendStreamingMessage", "message/send", "message/stream"})


def _enforce_limits(bridge: BridgeRuntime, principal: Principal, peer, *, billable: int) -> None:
    """テナント単位 + Peer Agent 単位の呼び出し上限。超過は 429 + Retry-After。"""
    lim = bridge.limits
    d = lim.check("a2a", lim.subjects(principal.tenant, peer.name if peer else None), calls=1, billable=billable)
    if d.allowed:
        return
    if lim.should_audit_reject("a2a", d):
        bridge.audit.append("limit.rejected", principal.user_id,
                            detail={"protocol": "a2a", **d.as_error_data(), "peer": peer.name if peer else None})
    raise HTTPException(status_code=429, detail=d.message, headers=d.headers())


@router.post(proto.RPC_PATH)
async def a2a_rpc(
    payload: dict[str, Any],
    request: Request,
    principal: Principal = Depends(_principal_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    if not bridge.a2a.enabled:
        raise HTTPException(status_code=404, detail="A2A adapter is disabled")
    peer = _gate(bridge, principal, "task")
    method = payload.get("method") if isinstance(payload, dict) else None
    _enforce_limits(bridge, principal, peer, billable=int(method in _BILLABLE_METHODS))
    # 仕様 3.6: A2A-Version はヘッダ(またはクエリ)。空なら 0.3、未対応なら VersionNotSupportedError
    raw = request.headers.get(proto.VERSION_HEADER) or request.query_params.get(proto.VERSION_HEADER)
    version = proto.negotiate_version(raw)
    if version is None:
        req_id = payload.get("id") if isinstance(payload, dict) else None
        return proto.rpc_err(req_id, proto.ERR_VERSION_NOT_SUPPORTED,
                             f"A2A version {raw!r} is not supported (supported: {', '.join(proto.SUPPORTED_VERSIONS)})",
                             proto.SPEC_VERSION, {"supported": ",".join(proto.SUPPORTED_VERSIONS)})
    trace_id = _trace_of(request)
    if bridge.a2a.is_stream_method(payload, version):
        # SendStreamingMessage / SubscribeToTask: JSON-RPC 応答を SSE の data: 行で順に返す
        async def gen():
            async for msg in bridge.a2a.stream_rpc(principal, payload, peer, version, trace_id=trace_id):
                yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return await bridge.a2a.handle_rpc(principal, payload, peer, version, trace_id=trace_id)


_token_limiter = SlidingWindowLimiter(60, 60)


@router.post(TOKEN_PATH)
async def a2a_token(request: Request, bridge: BridgeRuntime = Depends(get_bridge)):
    """OAuth 2.0 client_credentials(RFC 6749 4.4)。client_secret_basic と client_secret_post の両方を受ける。"""
    if not bridge.a2a.enabled:
        raise HTTPException(status_code=404, detail="A2A adapter is disabled")
    if not _token_limiter.allow(client_ip(request)):
        return JSONResponse({"error": "slow_down"}, status_code=429)
    ctype = request.headers.get("content-type", "")
    form: dict[str, Any] = {}
    if "application/json" in ctype:
        try:
            form = dict(await request.json())
        except Exception:
            form = {}
    else:
        form = dict(await request.form())
    basic = parse_basic(request.headers.get("authorization") or "")
    client_id, secret = (basic if basic else (str(form.get("client_id") or ""), str(form.get("client_secret") or "")))
    if str(form.get("grant_type") or "") != "client_credentials":
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    if form.get("scope") and "a2a" not in str(form["scope"]).split():
        return JSONResponse({"error": "invalid_scope"}, status_code=400)
    try:
        tok = bridge.a2a.issue_token(client_id or str(form.get("client_id") or ""), secret)
    except A2AGateError as e:
        return JSONResponse({"error": "invalid_client" if e.status == 401 else "access_denied",
                             "error_description": e.message}, status_code=e.status,
                            headers={"WWW-Authenticate": "Basic"} if e.status == 401 else None)
    return JSONResponse(tok, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/a2a/push")
async def a2a_receive_push(
    payload: dict[str, Any],
    request: Request,
    principal: Principal = Depends(_principal_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    """相手 Agent からの Push 通知(こちらが送った書き込み提案の承認・実行・取り消しの結果)。"""
    peer = _gate(bridge, principal, "task")
    if peer is None:
        raise HTTPException(status_code=403, detail="push notifications are accepted from registered peers only")
    _enforce_limits(bridge, principal, peer, billable=0)
    rec = bridge.a2a.receive_push(peer, request.headers.get("x-a2a-notification-token") or "", payload)
    if rec is None:
        raise HTTPException(status_code=404, detail="no matching outbound task")
    return {"acknowledged": True}


@router.get("/a2a/audit/trace/{trace_id}")
async def a2a_trace(
    trace_id: str,
    principal: Principal = Depends(_principal_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    """相手 Agent 向け: この trace で相手が関わった自分の監査記録(本文なし)と、その先の受領証。"""
    peer = _gate(bridge, principal, "task")
    if peer is None or not proto._TP_RE.match(f"00-{trace_id}-{'1' * 16}-01"):
        raise HTTPException(status_code=404, detail="not found")
    return await bridge.a2a.collect_trace(trace_id, for_peer=peer.name, depth=bridge.a2a.max_hops - 1)


class InboundInvitationRequest(BaseModel):
    invite_code: str = Field(pattern=r"^inv_[A-Za-z0-9]{8,32}$")
    from_agent: str = Field(default="", max_length=120)  # 表示用。差出人はキーから決める
    note: str = Field(default="", max_length=300)


class InboundDecisionRequest(BaseModel):
    decision: str = Field(pattern="^(approved|rejected)$")
    from_agent: str = Field(default="", max_length=120)


@router.post("/a2a/invitations")
def a2a_receive_invitation(
    body: InboundInvitationRequest,
    principal: Principal = Depends(_principal_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    if not bridge.a2a.enabled:
        raise HTTPException(status_code=404, detail="A2A adapter is disabled")
    peer = _gate(bridge, principal, "handshake")
    try:
        inv = bridge.a2a.receive_invitation(
            peer,
            invite_code=body.invite_code,
            from_agent=body.from_agent,
            note=body.note,
        )
    except A2AGateError as e:
        raise HTTPException(status_code=e.status, detail=e.message) from None
    return {"received": True, "invitation": inv.to_dict()}


@router.post("/a2a/invitations/{invite_code}/decision")
def a2a_receive_invitation_decision(
    invite_code: str,
    body: InboundDecisionRequest,
    principal: Principal = Depends(_principal_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    if not bridge.a2a.enabled:
        raise HTTPException(status_code=404, detail="A2A adapter is disabled")
    peer = _gate(bridge, principal, "handshake")
    matched = bridge.a2a.receive_invitation_decision(
        peer,
        invite_code=invite_code,
        decision=body.decision,
        from_agent=body.from_agent,
    )
    if matched is None:
        # 自分がこの相手に送った有効な招待ではない(別の Peer 宛て・期限切れ・使用済み)
        raise HTTPException(status_code=404, detail="no pending invitation for this peer")
    return {
        "acknowledged": True,
        "matched_peer": matched.name if matched else None,
        "status": matched.status if matched else None,
    }


def _not_peer_dep(principal: Principal = Depends(_principal_dep),
                  bridge: BridgeRuntime = Depends(get_bridge)) -> Principal:
    """運用者・利用者のキーだけを通す。Peer のキーは /a2a 以外の A2A 経路を使えない
    (接続先一覧の覗き見と、federated-ask を使った借道を防ぐ)。"""
    if bridge.a2a.peer_for_principal(principal) is not None:
        raise HTTPException(status_code=403, detail="peer agent keys are limited to /a2a")
    return principal


@router.get("/api/a2a/peers")
def list_peers(
    _: Principal = Depends(_not_peer_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    return {
        "agent": bridge.a2a.agent_name,
        "peers": [
            {"name": p.name, "url": p.url, "description": p.description}
            for p in bridge.a2a.peers.values()
        ],
    }


@router.post("/api/a2a/federated-ask")
async def federated_ask(
    body: FederatedAskRequest,
    principal: Principal = Depends(_not_peer_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    if not bridge.a2a.enabled:
        raise HTTPException(status_code=404, detail="A2A adapter is disabled")
    return await bridge.a2a.federated_ask(
        principal,
        body.question,
        peers=body.peers,
        session_id=body.session_id,
        top_k=body.top_k,
    )


class DemoFederatedAskRequest(BaseModel):
    persona: str = Field(max_length=50)
    question: str = Field(min_length=1, max_length=500)
    synthesize: bool = False


def _demo_dep(bridge: BridgeRuntime = Depends(get_bridge)) -> DemoGateway:
    if bridge.demo is None or not bridge.a2a.enabled:
        raise HTTPException(status_code=404, detail="このデモでは利用できません")
    return bridge.demo


def _persona(demo: DemoGateway, persona_id: str) -> Persona:
    persona = demo.personas.get(persona_id)
    if persona is None:
        raise HTTPException(status_code=404, detail="unknown persona")
    return persona


def _public_local(res: dict) -> dict:
    return demo_api.public_answer(res) if "answer" in res else demo_api.public_search(res)


_RELAY_KEYS = ("peer", "status", "answer", "acl_filtered", "audit_id", "path", "attenuated",
               "effective_roles", "latency_ms", "error")
_TRACE_KEYS = ("step", "kind", "agent", "path", "status", "latency_ms", "acl_filtered", "audit_id",
               "attenuated", "effective_roles", "error", "audit_receipt")


def _public_peer(name: str, res: dict) -> dict:
    meta = res.get("metadata") or {}
    return {
        "peer": name,
        "status": res.get("status", "unknown"),
        "answer": res.get("answer") or "",
        "acl_filtered": meta.get("acl_filtered"),
        "audit_id": meta.get("audit_id"),
        "error": res.get("error") if res.get("status") not in ("completed", "input-required") else None,
        "latency_ms": res.get("latency_ms"),
        "relayed": [{k: r.get(k) for k in _RELAY_KEYS} for r in (meta.get("relayed") or [])],
    }


def _check_gov_limit(request: Request) -> None:
    if not _gov_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="操作回数の上限に達しました。しばらくしてからお試しください")


@router.get("/api/a2a/demo/peers")
def demo_list_peers(persona: str | None = None, bridge: BridgeRuntime = Depends(get_bridge)):
    if bridge.demo is None or not bridge.a2a.enabled:
        return {"enabled": False, "agent": "", "peers": []}
    principal = _persona(bridge.demo, persona).principal if persona else None
    bridge.a2a.maybe_expire_governance()
    return {
        "enabled": True,
        "agent_id": bridge.a2a.agent_id,
        "governance_expires_in": bridge.a2a.governance_expires_in(),
        "discoverable": bridge.a2a.demo_discoverable,
        "agent": bridge.a2a.agent_name,
        "peers": bridge.a2a.peer_summary(principal),
        "incoming_invitations": bridge.a2a.list_incoming_invitations(),
    }


class DemoPublishRequest(BaseModel):
    discoverable: bool


class DemoDiscoverRequest(BaseModel):
    target: str = Field(min_length=1, max_length=50)


class DemoPeerActionRequest(BaseModel):
    action: str = Field(pattern="^(invite|approve|reject|block|unblock)$")


class DemoVerifyAuthRequest(BaseModel):
    peer: str = Field(min_length=1, max_length=50)
    mode: str = Field(default="valid", pattern="^(valid|static|anonymous|invalid)$")


@router.get("/api/a2a/demo/governance")
def demo_governance_state(
    request: Request,
    persona: str | None = None,
    _: DemoGateway = Depends(_demo_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    principal = _persona(bridge.demo, persona).principal if (persona and bridge.demo) else None
    bridge.a2a.maybe_expire_governance()
    base_url = str(request.base_url).rstrip("/")
    card = bridge.a2a.agent_card(base_url=base_url)
    return {
        "agent": bridge.a2a.agent_name,
        "agent_id": bridge.a2a.agent_id,
        "max_hops": bridge.a2a.max_hops,
        "governance_ttl_sec": bridge.a2a.governance_ttl_sec,
        "governance_expires_in": bridge.a2a.governance_expires_in(),
        "description": bridge.a2a.agent_description,
        "discoverable": bridge.a2a.demo_discoverable,
        "well_known_path": proto.WELL_KNOWN_PATH,
        "agent_card": card,
        "yaml_snippet": (
            "a2a:\n"
            f"  enabled: true\n"
            f"  id: {bridge.a2a.agent_id}\n"
            f"  max_hops: {bridge.a2a.max_hops}\n"
            f"  discoverable: {'true' if bridge.a2a.discoverable else 'false'}\n"
            f"  name: \"{bridge.a2a.agent_name}\"\n"
            "  peers:\n"
            + "\n".join(
                f"    - name: {p.name}\n"
                f"      status: {bridge.a2a._demo_peer_status.get(p.name, p.status)} # demo state; live: {p.status}\n"
                f"      allowed_roles: [{', '.join(sorted(p.allowed_roles))}]\n"
                f"      inbound_user_id: {p.inbound_user_id or '(未設定)'}\n"
                + (f"      relay_to: [{', '.join(p.relay_to)}]\n" if p.relay_to else "")
                + (f"      relay_roles: [{', '.join(p.relay_roles)}]\n" if p.relay_roles else "")
                + f"      api_key: \"${{A2A_KEY_{p.name.upper()}}}\""
                for p in bridge.a2a.peers.values()
            )
        ),
        "peers": bridge.a2a.peer_summary(principal),
        "configured_peers": [
            {"name": p.name, "status": p.status, "invite_pending": bool(p.invite_code)}
            for p in bridge.a2a.peers.values()
        ],
        "incoming_invitations": bridge.a2a.list_incoming_invitations(),
    }


@router.post("/api/a2a/demo/publish")
def demo_toggle_publish(
    body: DemoPublishRequest,
    request: Request,
    _: DemoGateway = Depends(_demo_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    _check_gov_limit(request)
    bridge.a2a.set_discoverable(body.discoverable)
    return {
        "discoverable": bridge.a2a.demo_discoverable,
        "http_status_if_probed": 200 if bridge.a2a.demo_discoverable else 404,
        "message": (
            "公開ON: GET /.well-known/agent-card.json が AgentCard (HTTP 200) を返します"
            if bridge.a2a.demo_discoverable
            else "非公開OFF: GET /.well-known/agent-card.json は HTTP 404 を返し、外部からの自動発見を遮断します"
        ),
    }


@router.post("/api/a2a/demo/discover")
async def demo_discover(
    body: DemoDiscoverRequest,
    request: Request,
    _: DemoGateway = Depends(_demo_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    _check_gov_limit(request)  # 相手への外向き HTTP を伴うため回数を絞る
    target = body.target.strip().lower()
    if target == "self":
        if not bridge.a2a.demo_discoverable:
            return {
                "target": "self",
                "found": False,
                "http_status": 404,
                "message": "HTTP 404: 現在このAgentは非公開（discoverable=false）のため AgentCard を取得できません",
            }
        card = bridge.a2a.agent_card(base_url=str(request.base_url).rstrip("/"))
        return {
            "target": "self",
            "found": True,
            "http_status": 200,
            "card": card,
            "message": f"HTTP 200: 自Agent ({card['name']}) の AgentCard を公開エンドポイントから取得しました",
        }
    if target == "unknown-ext":
        return {
            "target": "unknown-ext",
            "found": False,
            "http_status": 403,
            "message": "ホワイトリスト外のため探索拒否: bridge.yaml に未登録の任意URLへの自動探索は SSRF・不正連携防止のため遮断されます",
        }
    peer = bridge.a2a.peers.get(target)
    if not peer:
        raise HTTPException(status_code=404, detail=f"unknown target: {target}")
    try:
        card = await bridge.a2a.discover_peer(target)
        return {
            "target": target,
            "found": True,
            "http_status": 200,
            "card": card,
            "message": f"HTTP 200: {card.get('name', target)} の /.well-known/agent-card.json からリアルタイムに能力(Skills)と認証方式を発見しました",
        }
    except Exception as exc:
        log_upstream("demo a2a discover failed", exc)
        return {
            "target": target,
            "found": False,
            "http_status": 502,
            "message": f"Peer ({target}) の AgentCard 取得に失敗しました: {type(exc).__name__}",
        }


class DemoInvitationRespondRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")


@router.post("/api/a2a/demo/peers/{peer_name}/action")
async def demo_peer_action(
    peer_name: str,
    body: DemoPeerActionRequest,
    request: Request,
    _: DemoGateway = Depends(_demo_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    _check_gov_limit(request)
    if body.action == "invite":
        try:
            res = await bridge.a2a.send_peer_invitation(peer_name)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown peer") from None
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        return {
            **res,
            "peers": bridge.a2a.peer_summary(),
            "incoming_invitations": bridge.a2a.list_incoming_invitations(),
        }
    action_to_status = {
        "approve": "active",
        "reject": "rejected",
        "block": "blocked",
        "unblock": "active",
    }
    try:
        peer = bridge.a2a.set_peer_status(peer_name, action_to_status[body.action])
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown peer: {peer_name}") from None
    return {
        "peer": peer.name,
        "status": peer.status,
        "invite_code": peer.invite_code,
        "peers": bridge.a2a.peer_summary(),
        "incoming_invitations": bridge.a2a.list_incoming_invitations(),
    }


@router.post("/api/a2a/demo/invitations/{invite_code}/respond")
async def demo_respond_invitation(
    invite_code: str,
    body: DemoInvitationRespondRequest,
    request: Request,
    _: DemoGateway = Depends(_demo_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    _check_gov_limit(request)
    try:
        inv = bridge.a2a.incoming_invitations.get(invite_code)
        if inv and inv.status.endswith("_pending_callback"):
            res = await bridge.a2a.retry_invitation_decision(invite_code)
        else:
            res = await bridge.a2a.respond_to_invitation(invite_code, body.decision)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown invitation") from None
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    return {
        **res,
        "peers": bridge.a2a.peer_summary(),
        "incoming_invitations": bridge.a2a.list_incoming_invitations(),
    }


@router.post("/api/a2a/demo/verify-auth")
async def demo_verify_auth(
    body: DemoVerifyAuthRequest,
    request: Request,
    _: DemoGateway = Depends(_demo_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    _check_gov_limit(request)
    try:
        return await bridge.a2a.verify_peer_auth(body.peer, mode=body.mode)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown peer: {body.peer}") from None
    except Exception as exc:
        log_upstream("demo a2a verify-auth failed", exc)
        raise HTTPException(status_code=502, detail="Peer への認証疎通テストに失敗しました") from None


@router.post("/api/a2a/demo/reset")
def demo_reset_governance(
    request: Request,
    _: DemoGateway = Depends(_demo_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    _check_gov_limit(request)
    bridge.a2a.reset_governance_demo()
    return {
        "discoverable": bridge.a2a.demo_discoverable,
        "peers": bridge.a2a.peer_summary(),
    }


def _ask_budget(demo: DemoGateway, bridge: BridgeRuntime, principal: Principal, synthesize: bool,
                request: Request) -> None:
    # LLM はローカル1回 + 実際に委譲する(連携中かつ委譲上限内の)Peer ごとに1回 + 統合1回。
    # 比較ボタンと同じ予算から消費する。中継先の消費は中継先の Peer 別上限で絞られる
    overlay = bridge.a2a.demo_overlay()
    calls = 1 + sum(1 for p in bridge.a2a.peers.values()
                    if bridge.a2a._effective(p, overlay)[0] == "active"
                    and (not bridge.a2a._effective(p, overlay)[1]
                         or bridge.a2a._effective(p, overlay)[1] & set(principal.roles)))
    calls += 1 if synthesize else 0
    ip = client_ip(request)
    if not all(demo.ask_limiter.allow(ip) for _ in range(calls)):
        raise HTTPException(status_code=429, detail="AI回答の利用回数の上限に達しました。しばらくしてからお試しください")


def _public_fed(res: dict, persona: Persona) -> dict:
    return {
        "agent": res["agent"],
        "trace_id": res.get("trace_id"),
        "persona": {"id": persona.id, "label": persona.label},
        "local": _public_local(res["local"]),
        "peers": [_public_peer(name, r) for name, r in res["peers"].items()],
        "trace": [{k: t.get(k) for k in _TRACE_KEYS} for t in res.get("trace") or []],
        "synthesis": ({"answer": res["synthesis"]["answer"], "latency_ms": res["synthesis"]["latency_ms"]}
                      if res.get("synthesis") else None),
    }


@router.post("/api/a2a/demo/federated-ask")
async def demo_federated_ask(body: DemoFederatedAskRequest, request: Request,
                             demo: DemoGateway = Depends(_demo_dep),
                             bridge: BridgeRuntime = Depends(get_bridge)):
    persona = _persona(demo, body.persona)
    principal = persona.principal
    _ask_budget(demo, bridge, principal, body.synthesize, request)
    # ペルソナは全訪問者で共有するため、推測できないセッションを毎回発行して終了後に破棄する
    session_id = f"demo-a2a-{uuid.uuid4().hex}"
    try:
        res = await bridge.a2a.federated_ask(principal, body.question, session_id=session_id,
                                             synthesize=body.synthesize, overlay=bridge.a2a.demo_overlay())
    except AIRateLimitError:
        raise HTTPException(status_code=429, detail=AI_RATE_LIMITED) from None
    except AIProviderError as e:
        log_upstream("demo a2a answer failed", e)
        raise HTTPException(status_code=502, detail=AI_UNAVAILABLE) from None
    finally:
        bridge.reset_conversation(principal, session_id)
    return _public_fed(res, persona)


def _sse(gen_events):
    async def gen():
        async for ev in gen_events:
            yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _pump(coro_factory):
    """on_event で届く途中経過と、最後の結果(または失敗)を順に流す。"""
    q: asyncio.Queue = asyncio.Queue()

    async def run():
        try:
            res = await coro_factory(lambda ev: q.put_nowait(ev))
            q.put_nowait({"type": "result", "result": res})
        except HTTPException as e:
            q.put_nowait({"type": "error", "status": e.status_code, "detail": e.detail})
        except AIRateLimitError:
            q.put_nowait({"type": "error", "status": 429, "detail": AI_RATE_LIMITED})
        except AIProviderError as e:
            log_upstream("demo a2a stream failed", e)
            q.put_nowait({"type": "error", "status": 502, "detail": AI_UNAVAILABLE})
        except Exception as e:  # pragma: no cover
            log_upstream("demo a2a stream failed", e)
            q.put_nowait({"type": "error", "status": 500, "detail": "処理に失敗しました"})
        finally:
            q.put_nowait(None)
    task = asyncio.ensure_future(run())
    while True:
        ev = await q.get()
        if ev is None:
            break
        yield ev
    await task


@router.post("/api/a2a/demo/federated-ask/stream")
async def demo_federated_ask_stream(body: DemoFederatedAskRequest, request: Request,
                                    demo: DemoGateway = Depends(_demo_dep),
                                    bridge: BridgeRuntime = Depends(get_bridge)):
    """連携デモのリアルタイム版: 各段(自分・委譲先・その先の中継)の開始と終了を SSE で逐次返す。"""
    persona = _persona(demo, body.persona)
    principal = persona.principal
    _ask_budget(demo, bridge, principal, body.synthesize, request)

    async def work(emit):
        session_id = f"demo-a2a-{uuid.uuid4().hex}"
        try:
            res = await bridge.a2a.federated_ask(principal, body.question, session_id=session_id,
                                                 synthesize=body.synthesize, overlay=bridge.a2a.demo_overlay(),
                                                 on_event=emit)
        finally:
            bridge.reset_conversation(principal, session_id)
        return _public_fed(res, persona)
    return _sse(_pump(work))


@router.get("/api/a2a/demo/topology")
def demo_topology(request: Request, demo: DemoGateway = Depends(_demo_dep),
                  bridge: BridgeRuntime = Depends(get_bridge)):
    if not demo.read_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="リクエストが多すぎます")
    bridge.a2a.maybe_expire_governance()
    return bridge.a2a.topology()


@router.get("/api/a2a/demo/inbound-log")
def demo_inbound_log(request: Request, demo: DemoGateway = Depends(_demo_dep),
                     bridge: BridgeRuntime = Depends(get_bridge)):
    if not demo.read_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="リクエストが多すぎます")
    return {"agent_id": bridge.a2a.agent_id, "items": bridge.a2a.inbound_log(limit=15)}


class DemoAclProbeRequest(BaseModel):
    peer: str = Field(min_length=1, max_length=50)


@router.post("/api/a2a/demo/acl-probe")
async def demo_acl_probe(body: DemoAclProbeRequest, request: Request,
                         demo: DemoGateway = Depends(_demo_dep),
                         bridge: BridgeRuntime = Depends(get_bridge)):
    """機密狙いの質問は設定済みの固定文だけ(訪問者は文面を選べない)。Peer キーは Bridge の外に出さない。"""
    if not demo.ask_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="AI回答の利用回数の上限に達しました。しばらくしてからお試しください")
    try:
        return await bridge.a2a.acl_probe(body.peer)
    except KeyError:
        raise HTTPException(status_code=404, detail="この Peer には ACL 検証が設定されていません") from None


# ---------------- 分散トレース・可観測性(公開デモ) ----------------
@router.get("/api/a2a/demo/trace/{trace_id}")
async def demo_trace(trace_id: str, request: Request, demo: DemoGateway = Depends(_demo_dep),
                     bridge: BridgeRuntime = Depends(get_bridge)):
    """trace_id(128bit 乱数。実行した本人しか知らない)で、各システムの監査記録と受領証の突き合わせを返す。
    相手システムの記録は、この Bridge が自分の Peer 資格情報で相手の /a2a/audit/trace から取る。"""
    if not demo.read_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="リクエストが多すぎます")
    if not proto.parse_traceparent(f"00-{trace_id}-{'1' * 16}-01"):
        raise HTTPException(status_code=404, detail="not found")
    return await bridge.a2a.collect_trace(trace_id)


@router.get("/api/a2a/demo/metrics")
def demo_metrics(request: Request, demo: DemoGateway = Depends(_demo_dep),
                 bridge: BridgeRuntime = Depends(get_bridge)):
    if not demo.read_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="リクエストが多すぎます")
    m = bridge.a2a.metrics()
    m["audit_chain"] = {k: m["audit_chain"].get(k) for k in ("ok", "checked")}
    return m


# ---------------- 書き込み提案の承認(受信側の担当者) ----------------
class DemoDecideRequest(BaseModel):
    persona: str = Field(max_length=50)
    decision: str = Field(default="approve", pattern="^(approve|reject)$")


class DemoUndoRequest(BaseModel):
    persona: str = Field(max_length=50)


@router.get("/api/a2a/demo/approvals")
def demo_approvals(request: Request, demo: DemoGateway = Depends(_demo_dep),
                   bridge: BridgeRuntime = Depends(get_bridge)):
    if not demo.read_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="リクエストが多すぎます")
    return {
        "agent_id": bridge.a2a.agent_id,
        "actions": [a.public() for a in bridge.a2a.actions.specs.values()],
        "approvers": [{"id": p.id, "label": p.label, "roles": list(p.principal.roles)}
                      for p in demo.personas.values()
                      if any(set(a.approver_roles) & set(p.principal.roles) for a in bridge.a2a.actions.specs.values())],
        "items": bridge.a2a.list_actions(limit=20),
    }


@router.post("/api/a2a/demo/approvals/{action_id}/decide")
async def demo_decide(action_id: str, body: DemoDecideRequest, request: Request,
                      demo: DemoGateway = Depends(_demo_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    _check_gov_limit(request)
    persona = _persona(demo, body.persona)
    try:
        return await bridge.a2a.decide_action(action_id, body.decision, persona.principal)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown action") from None
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from None
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None


@router.post("/api/a2a/demo/approvals/{action_id}/undo")
async def demo_undo(action_id: str, body: DemoUndoRequest, request: Request,
                    demo: DemoGateway = Depends(_demo_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    _check_gov_limit(request)
    persona = _persona(demo, body.persona)
    from app.bridge.a2a_actions import ActionError
    try:
        return await bridge.a2a.undo_action(action_id, persona.principal)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown action") from None
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from None
    except (ValueError, ActionError) as e:
        raise HTTPException(status_code=409, detail=getattr(e, "reason", str(e))) from None


@router.get("/api/a2a/demo/outbound")
def demo_outbound(request: Request, trace_id: str | None = None, demo: DemoGateway = Depends(_demo_dep),
                  bridge: BridgeRuntime = Depends(get_bridge)):
    """こちらから送った書き込み提案の状態(相手の承認・実行は Push で更新される)。"""
    if not demo.read_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="リクエストが多すぎます")
    return {"agent_id": bridge.a2a.agent_id, "items": bridge.a2a.list_outbound(limit=12, trace_id=trace_id)}


# ---------------- Playbook(照会 → 書き込み提案を複数 Agent に順に) ----------------
class DemoPlaybookRequest(BaseModel):
    persona: str = Field(max_length=50)
    inputs: dict[str, str] = Field(default_factory=dict)


@router.get("/api/a2a/demo/playbooks")
def demo_playbooks(bridge: BridgeRuntime = Depends(get_bridge), _: DemoGateway = Depends(_demo_dep)):
    return {"agent_id": bridge.a2a.agent_id, "playbooks": [
        {"id": pb["id"], "name": pb.get("name"), "description": pb.get("description", ""),
         "persona": pb.get("persona"),
         "inputs": {k: {"default": (v or {}).get("default"), "pattern": (v or {}).get("pattern")}
                    for k, v in (pb.get("inputs") or {}).items()},
         "steps": [{"id": st.get("id"), "kind": "ask" if "ask" in st else "action",
                    "peer": (st.get("ask") or st.get("action") or {}).get("peer"),
                    "action": (st.get("action") or {}).get("action"),
                    "label": st.get("label", "")} for st in pb.get("steps") or []]}
        for pb in bridge.a2a.playbooks.values()]}


@router.post("/api/a2a/demo/playbooks/{playbook_id}/stream")
async def demo_playbook_stream(playbook_id: str, body: DemoPlaybookRequest, request: Request,
                               demo: DemoGateway = Depends(_demo_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    if playbook_id not in bridge.a2a.playbooks:
        raise HTTPException(status_code=404, detail="unknown playbook")
    persona = _persona(demo, body.persona)
    _check_gov_limit(request)
    ip = client_ip(request)
    asks = sum(1 for st in bridge.a2a.playbooks[playbook_id].get("steps") or [] if "ask" in st)
    if not all(demo.ask_limiter.allow(ip) for _ in range(max(1, asks))):
        raise HTTPException(status_code=429, detail="AI回答の利用回数の上限に達しました。しばらくしてからお試しください")

    async def work(emit):
        try:
            return await bridge.a2a.run_playbook(playbook_id, body.inputs, principal=persona.principal,
                                                 overlay=bridge.a2a.demo_overlay(), on_event=emit)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
    return _sse(_pump(work))


# ---------------- ガバナンス: 方針の変更申請 → 別の人が承認(公開デモは demo 層) ----------------
DEMO_GOV_ACTORS = {
    "requester": {"id": "requester", "label": "申請者: 田中(情報システム部)"},
    "approver": {"id": "approver", "label": "承認者: 鈴木(CISO)"},
    "approver2": {"id": "approver2", "label": "承認者: 高橋(監査室)"},
}


class PolicyProposeRequest(BaseModel):
    actor: str = Field(max_length=40)
    peer: str = Field(max_length=40)
    field: str = Field(max_length=40)
    value: Any = None
    reason: str = Field(default="", max_length=300)


class PolicyDecideRequest(BaseModel):
    actor: str = Field(max_length=40)
    decision: str = Field(pattern="^(approve|reject)$")


def _policy_view(bridge: BridgeRuntime, scope: str) -> dict:
    return {
        "scope": scope,
        "agent_id": bridge.a2a.agent_id,
        "effective": bridge.a2a.effective_policy(scope),
        "editable_fields": __import__("app.bridge.a2a_policy", fromlist=["EDITABLE"]).EDITABLE,
        "known_roles": sorted({r for p in bridge.a2a.peers.values() for r in p.allowed_roles}
                              | ({r for per in bridge.demo.personas.values() for r in per.principal.roles}
                                 if bridge.demo else set())),
        "known_actions": sorted(bridge.a2a.actions.specs),
        "changes": bridge.a2a.list_policy_changes(scope),
        "yaml": bridge.a2a.policy_yaml(scope),
        "governance_expires_in": bridge.a2a.governance_expires_in() if scope == "demo" else None,
    }


@router.get("/api/a2a/demo/policy")
def demo_policy(request: Request, demo: DemoGateway = Depends(_demo_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    if not demo.read_limiter.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="リクエストが多すぎます")
    bridge.a2a.maybe_expire_governance()
    return {**_policy_view(bridge, "demo"), "actors": list(DEMO_GOV_ACTORS.values())}


@router.post("/api/a2a/demo/policy/changes")
def demo_policy_propose(body: PolicyProposeRequest, request: Request, demo: DemoGateway = Depends(_demo_dep),
                        bridge: BridgeRuntime = Depends(get_bridge)):
    _check_gov_limit(request)
    if body.actor not in DEMO_GOV_ACTORS:
        raise HTTPException(status_code=404, detail="unknown actor")
    try:
        ch = bridge.a2a.propose_policy_change("demo", body.peer, body.field, body.value, body.reason, body.actor)
    except PolicyError as e:
        raise HTTPException(status_code=e.status, detail=e.message) from None
    return {"change": ch.to_dict(), **_policy_view(bridge, "demo")}


@router.post("/api/a2a/demo/policy/changes/{change_id}/decide")
def demo_policy_decide(change_id: str, body: PolicyDecideRequest, request: Request,
                       demo: DemoGateway = Depends(_demo_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    _check_gov_limit(request)
    if body.actor not in DEMO_GOV_ACTORS:
        raise HTTPException(status_code=404, detail="unknown actor")
    try:
        ch = bridge.a2a.decide_policy_change(change_id, body.decision, body.actor)
    except PolicyError as e:
        raise HTTPException(status_code=e.status, detail=e.message) from None
    return {"change": ch.to_dict(), **_policy_view(bridge, "demo")}


# ---------------- 運用者向け(実際の方針。bridge_admin のキーが2人分あれば四つの目で変更できる) ----------------
def _admin_dep(principal: Principal = Depends(_not_peer_dep)) -> Principal:
    require_admin(principal)
    return principal


@router.get("/api/a2a/admin/policy")
def admin_policy(_: Principal = Depends(_admin_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    return {**_policy_view(bridge, "live"), "keys": bridge.resolver.key_inventory(),
            "token_signing_kid": bridge.a2a.tokens.signing_kid}


@router.post("/api/a2a/admin/policy/changes")
def admin_policy_propose(body: PolicyProposeRequest, principal: Principal = Depends(_admin_dep),
                         bridge: BridgeRuntime = Depends(get_bridge)):
    try:
        ch = bridge.a2a.propose_policy_change("live", body.peer, body.field, body.value, body.reason,
                                              principal.user_id)
    except PolicyError as e:
        raise HTTPException(status_code=e.status, detail=e.message) from None
    return {"change": ch.to_dict()}


@router.post("/api/a2a/admin/policy/changes/{change_id}/decide")
def admin_policy_decide(change_id: str, body: PolicyDecideRequest, principal: Principal = Depends(_admin_dep),
                        bridge: BridgeRuntime = Depends(get_bridge)):
    try:
        ch = bridge.a2a.decide_policy_change(change_id, body.decision, principal.user_id)
    except PolicyError as e:
        raise HTTPException(status_code=e.status, detail=e.message) from None
    return {"change": ch.to_dict()}


@router.get("/api/a2a/admin/metrics")
def admin_metrics(_: Principal = Depends(_admin_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    return bridge.a2a.metrics()
