"""A2A のデータ型・定数・小さな補助関数。"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any


from app.bridge import a2a_protocol as proto
from app.bridge.acl import Principal


log = logging.getLogger("app.bridge.a2a")  # 分割前と同じロガー名

# Agent 自身の実装版(AgentCard.version)。プロトコル版は a2a_protocol.SPEC_VERSION
AGENT_VERSION = "1.2.0"

_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
MAX_INCOMING_INVITATIONS = 20


class A2AGateError(Exception):
    """受信の入口で相手 Peer を通さないときの理由(HTTP ステータス付き)。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class PeerConfig:
    name: str
    url: str
    api_key: str = ""
    description: str = ""
    timeout_sec: float = 30.0
    # 委譲の上限(呼び出し側の方針): このロールのいずれかを持つ主体だけがこのPeerへ委譲できる。
    # 空なら誰でも委譲可。Peer 側の ACL はキーに紐づく Agent 主体で別途かかる(二重の境界)。
    allowed_roles: frozenset[str] = frozenset()
    # 連携ライフサイクル状態: active | invited | rejected | blocked
    status: str = "active"
    invite_code: str = ""
    # この Peer が「自分を呼ぶとき」に使うキーが自システムで解決される主体の user_id。
    # 受信側の判定(遮断中の Peer を拒否する・招待の送信元をキーから決める)に使う。
    # 空なら受信側の対応付けなし(その Peer からの受信はガバナンス判定の対象外)。
    inbound_user_id: str = ""
    # この Peer から受けた依頼を、さらに中継してよい先(自分の peers の name)。空なら中継しない
    relay_to: tuple[str, ...] = ()
    # この Peer が「中継してきた」依頼(経路長>1)に適用する縮退ロール。空なら中継依頼は受け付けない
    relay_roles: tuple[str, ...] = ()
    # この Peer からの受信の上限(1分あたり)。Peer キーは公開デモの回数制限を通らないため別に絞る
    rate_per_min: int = 30
    # 公開デモの ACL 検証で、この Peer に投げる「機密を狙う質問」と漏洩判定
    acl_probe: dict[str, Any] = field(default_factory=dict)
    # 相手を呼ぶときの認証: oauth2(client_credentials で短命トークン) | bearer(固定キー) | auto(oauth2→無ければ bearer)
    auth: str = "auto"
    # 相手のトークン発行で名乗る client_id(相手側の auth.api_keys[].user_id)。空なら秘密だけで照合される
    client_id: str = ""
    # この Peer から受け付ける書き込み操作(a2a.actions の id)。空なら受けない
    allowed_actions: tuple[str, ...] = ()
    # status / invite_code が変わったら永続化する(A2AAdapter が設定)
    _on_change: Any = field(default=None, repr=False, compare=False)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        hook = self.__dict__.get("_on_change")
        if hook is not None and name in ("status", "invite_code"):
            hook(self)

    def set_quiet(self, **kw: Any) -> None:
        """永続化フックを通さずに値を入れる(DB から読み戻すとき)。"""
        for k, v in kw.items():
            object.__setattr__(self, k, v)

    def allows(self, principal: Principal) -> bool:
        return not self.allowed_roles or bool(self.allowed_roles & set(principal.roles))


@dataclass
class IncomingInvitation:
    invite_code: str
    from_agent: str
    from_peer_name: str
    status: str = "pending"  # pending | approved | rejected
    note: str = ""
    created_at: float = field(default_factory=time.time)

    def raw(self) -> dict[str, Any]:
        return {"invite_code": self.invite_code, "from_agent": self.from_agent, "from_peer_name": self.from_peer_name,
                "status": self.status, "note": self.note, "created_at": self.created_at}

    @classmethod
    def from_raw(cls, d: dict[str, Any]) -> "IncomingInvitation":
        return cls(**{k: d[k] for k in ("invite_code", "from_agent", "from_peer_name", "status", "note", "created_at") if k in d})

    def to_dict(self) -> dict[str, Any]:
        return {
            "invite_code": self.invite_code,
            "from_agent": self.from_agent,
            "from_peer_name": self.from_peer_name,
            "status": self.status,
            "note": self.note,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.created_at)),
        }


@dataclass
class A2ATask:
    """版に依らない内部形のタスク(送受信時の表現は a2a_protocol.task_to_wire)。"""
    id: str
    context_id: str
    owner_user_id: str
    state: str = "submitted"
    message: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_wire(self, version: str = proto.SPEC_VERSION, history_length: int | None = None) -> dict[str, Any]:
        return proto.task_to_wire(self, version, history_length=history_length)

    def raw(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}

    @classmethod
    def from_raw(cls, d: dict[str, Any]) -> "A2ATask":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


_extract_text = proto.message_text


def _agent_message(text: str, task: "A2ATask | None" = None) -> dict[str, Any]:
    m: dict[str, Any] = {"messageId": uuid.uuid4().hex, "role": "agent", "parts": [{"text": text}]}
    if task is not None:
        m["contextId"] = task.context_id
        m["taskId"] = task.id
    return m


def _relay_summary(r: dict[str, Any]) -> dict[str, Any]:
    """中継・委譲の結果のうち、呼び出し元へ返してよい項目だけ(内部URLや例外文は含めない)。"""
    meta = r.get("metadata") or {}
    return {
        "peer": r.get("peer"),
        "status": r.get("status", "unknown"),
        "answer": (r.get("answer") or "")[:2000],
        "acl_filtered": meta.get("acl_filtered"),
        "audit_id": meta.get("audit_id"),
        "path": meta.get("path") or [],
        "attenuated": bool(meta.get("attenuated")),
        "effective_roles": meta.get("effective_roles"),
        "latency_ms": r.get("latency_ms"),
        "error": r.get("error") if r.get("status") not in ("completed", "input-required") else None,
        "audit_receipt": meta.get("audit_receipt"),
    }


def _new_invite_code() -> str:
    return f"inv_{secrets.token_hex(8)}"


def hmac_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _clean_attr(v: str) -> str:
    return "".join(c for c in str(v) if c not in '<>"&')[:80]


def _clip(text: str, limit: int = 1500) -> str:
    # Peer の回答に終了タグが混ざっても囲みから抜け出せないようにする
    return str(text).replace("</agent_response", "&lt;/agent_response")[:limit]
