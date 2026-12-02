"""
A2A (Agent-to-Agent) Adapter for AI-Sync Bridge.

Exposes each BridgeRuntime instance as an opaque, permission-bounded A2A Agent:
  - Agent Card discovery (`/.well-known/agent-card.json`, A2A 1.0 AgentCard)
  - JSON-RPC 2.0 binding: A2A 1.0 (SendMessage / GetTask / CancelTask / ListTasks) と
    0.3 互換(message/send / tasks/get / tasks/cancel)。版差は a2a_protocol.py が吸収する
  - Task states: submitted -> working -> input-required / completed / failed / canceled / rejected
  - Peer delegation (`A2APeerClient`) & cross-system federated Q&A (`federated_ask`)
  - Full hash-chained audit logging for inbound & outbound agent interactions

信頼モデル(2026-11-26 見直し):
  - 受信側は「キー → 主体 → Peer」を自分の設定で引く(peers[].inbound_user_id)。本文の自己申告
    (from_peer_name 等)では相手を決めない。招待・承認コールバックも認証済みの Peer にだけ紐づく。
  - 遮断/未承認は双方向: 相手を blocked にすると送信だけでなく相手からの受信も 403 で止める。
  - 多段委譲(A→B→C): 依頼は経路(a2a_chain)を運ぶ。受信側は認証済みの直前 Agent を自分で末尾に足し、
    ループ・最大ホップを検査し、中継された依頼(経路長>1)には relay_roles の縮退ロールだけを適用する
    (混乱した代理人問題の防止: 中継者 B の権限を、B を経由しただけの A に貸さない)。
  - 相手 Agent の回答は信頼できない入力として扱い、統合回答では「データ」として囲んで渡す。
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx

from app.bridge import a2a_policy as policy_mod
from app.bridge.a2a_actions import ActionRegistry, ActionRequest
from app.bridge.a2a_auth import TokenClient, TokenService
from app.bridge.a2a_store import A2AStore, PersistentMap
from app.services.rate_limit import SlidingWindowLimiter

# 旧 a2a.py(単一ファイル)の公開名を、この入口からも引けるように維持する
from app.bridge.a2a.models import *  # noqa: F401,F403
from app.bridge.a2a.models import (  # noqa: F401
    AGENT_VERSION, MAX_INCOMING_INVITATIONS, A2AGateError, A2ATask, IncomingInvitation, PeerConfig, hmac_eq, log,
)
from app.bridge.a2a.actions import ActionsMixin
from app.bridge.a2a.governance import GovernanceMixin
from app.bridge.a2a.inbound import InboundMixin
from app.bridge.a2a.outbound import OutboundMixin

if TYPE_CHECKING:
    from app.bridge.runtime import BridgeRuntime

__all__ = ["A2AAdapter", "A2AGateError", "A2ATask", "AGENT_VERSION", "IncomingInvitation", "PeerConfig"]


class A2AAdapter(InboundMixin, OutboundMixin, ActionsMixin, GovernanceMixin):
    """Wraps a BridgeRuntime to speak the A2A protocol and delegate to peer agents.

    責務ごとのモジュール:
      inbound.py    受信(Agent Card・受信統制・JSON-RPC・ストリーミング・プッシュ)
      outbound.py   送信(Peer 呼び出し・委譲・連邦質問・統合回答・分散トレース)
      actions.py    書き込み提案と HITL 承認・実行・取り消し・プレイブック
      governance.py 連携統制(Peer 状態・招待・方針変更・トークン・可視化・指標)
      models.py     データ型・定数
    """

    def __init__(self, runtime: "BridgeRuntime", cfg: dict[str, Any] | None = None):
        cfg = cfg or {}
        self.runtime = runtime
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.discoverable: bool = bool(cfg.get("discoverable", True))
        self._initial_discoverable: bool = self.discoverable
        # 公開デモの状態と本番相当の設定状態は独立して保持する。
        self.demo_discoverable: bool = self.discoverable
        self.agent_name: str = str(cfg.get("name") or "AI-Sync Bridge Agent")
        # 他 Agent の peers[].name と一致させる短い ID(経路 a2a_chain・招待の差出人に使う)
        self.agent_id: str = str(cfg.get("id") or self._guess_id(self.agent_name))
        # 受け付ける経路長の上限(1 = 直接の依頼だけ、2 = A→B→自分 まで)
        self.max_hops: int = max(1, int(cfg.get("max_hops", 2)))
        # 公開デモのガバナンス操作(遮断・非公開など)は全訪問者で共有されるため、一定時間で初期状態へ戻す
        self.governance_ttl_sec: float = float(cfg.get("governance_ttl_sec", 600))
        self._gov_changed_at: float | None = None
        self.agent_description: str = str(
            cfg.get("description")
            or "Opaque, ACL-enforced legacy system agent powered by AI-Sync Bridge."
        )
        self.public_url: str = str(cfg.get("url") or "http://localhost:5011").rstrip("/")
        self.provider_org: str = str(cfg.get("organization") or "AI-Sync Bridge")
        self.custom_skills: list[dict[str, Any]] = list(cfg.get("skills") or [])
        self.peers: dict[str, PeerConfig] = {}
        for p in cfg.get("peers") or []:
            if not p.get("name") or not p.get("url"):
                continue
            self.peers[p["name"]] = PeerConfig(
                name=str(p["name"]),
                url=str(p["url"]).rstrip("/"),
                api_key=str(p.get("api_key") or ""),
                description=str(p.get("description") or ""),
                timeout_sec=float(p.get("timeout_sec") or 30.0),
                allowed_roles=frozenset(str(r) for r in (p.get("allowed_roles") or ())),
                inbound_user_id=str(p.get("inbound_user_id") or ""),
                relay_to=tuple(str(x) for x in (p.get("relay_to") or ())),
                relay_roles=tuple(str(x) for x in (p.get("relay_roles") or ())),
                rate_per_min=int(p.get("rate_per_min") or 30),
                acl_probe=dict(p.get("acl_probe") or {}),
                auth=str(p.get("auth") or "auto"),
                client_id=str(p.get("client_id") or ""),
                allowed_actions=tuple(str(x) for x in (p.get("allowed_actions") or ())),
                status=str(p.get("status") or "active"),
            )
        self._initial_peer_names: set[str] = set(self.peers.keys())
        # bridge.yaml に書かれた方針(ガバナンスの承認済み変更はこの上に重ねる)
        self._yaml_policy: dict[str, dict[str, Any]] = {n: self._policy_of(p) for n, p in self.peers.items()}
        self._demo_peer_status: dict[str, str] = {name: "active" for name in self.peers}
        # 公開デモのガバナンス変更(scope=demo)。デモの委譲にだけ効き、TTL で消える
        self._demo_policy: dict[str, dict[str, Any]] = {}

        # ---- 永続化(タスク・招待・Peer 状態・Push・書き込み提案・方針変更) ----
        self.db = A2AStore(runtime.store)
        self._tasks: PersistentMap[A2ATask] = PersistentMap(
            self.db, "a2a_tasks", to_dict=A2ATask.raw, from_dict=A2ATask.from_raw,
            cols=lambda t: {"owner": t.owner_user_id, "context_id": t.context_id, "state": t.state})
        self.incoming_invitations: PersistentMap[IncomingInvitation] = PersistentMap(
            self.db, "a2a_invitations", to_dict=IncomingInvitation.raw, from_dict=IncomingInvitation.from_raw)
        self.action_requests: PersistentMap[ActionRequest] = PersistentMap(
            self.db, "a2a_actions", to_dict=ActionRequest.to_dict, from_dict=ActionRequest.from_dict,
            cols=lambda a: {"task_id": a.task_id, "status": a.status})
        self.policy_changes: PersistentMap[policy_mod.PolicyChange] = PersistentMap(
            self.db, "a2a_policy_changes", to_dict=policy_mod.PolicyChange.to_dict,
            from_dict=policy_mod.PolicyChange.from_dict, cols=lambda c: {"scope": c.scope, "status": c.status})
        self._max_tasks = 500
        self._load_peer_state()
        for peer in self.peers.values():
            peer.set_quiet(_on_change=self._save_peer)

        self._inbound_limiters: dict[str, SlidingWindowLimiter] = {
            name: SlidingWindowLimiter(p.rate_per_min, 60) for name, p in self.peers.items()
        }
        # ---- 認証(OAuth2 client_credentials の発行側と取得側) ----
        auth_cfg = dict(cfg.get("auth") or {})
        self.tokens = TokenService(self.agent_id, auth_cfg)
        self.token_client = TokenClient()
        # ---- 書き込み操作(人の承認つき)と、他 Agent を順に動かす手順(playbook) ----
        self.actions = ActionRegistry(cfg.get("actions"))
        self.playbooks: dict[str, dict[str, Any]] = {
            str(pb["id"]): dict(pb) for pb in (cfg.get("playbooks") or []) if pb.get("id")
        }
        # 実行中の依頼の進み具合を購読する口(SSE)。task_id → キューの一覧
        self._subscribers: dict[str, list[asyncio.Queue]] = {}
        # 外向き HTTP の差し替え口(テストや同一プロセス内の Peer で ASGITransport を渡す)
        self.transport: httpx.AsyncBaseTransport | None = None
