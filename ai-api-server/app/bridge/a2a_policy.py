"""
A2A の連携方針(誰が・どの相手に・何を委譲/書き込みできるか)を「変更申請 → 別の人が承認 → 適用」で
変えるための仕組み。これまでは bridge.yaml を直接書き換えるしかなく、誰がいつ何を変えたかが残らなかった。

  - 変えられる項目は決め打ち(EDITABLE)。値の形も検査する(任意の設定は入れられない)。
  - 申請者と承認者は別人でなければならない(四つの目の原則)。自分の申請は承認できない。
  - 承認時に「申請時点の値」と現在値を比べ、間に別の変更が入っていたら適用しない(後勝ちの上書き防止)。
  - 申請・承認・却下・適用はすべて監査ログ(ハッシュチェーン)に残る。履歴は差分つきで見られる。
  - scope=live は運用者キー(bridge_admin)だけ。公開デモは scope=demo で、デモ用の上書き層にだけ効き、
    ガバナンスの TTL で初期状態に戻る(実際の Agent 間の認可は変えない)。
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

_ID = re.compile(r"^[a-z0-9_:-]{1,40}$")

# 項目 → (説明, 値の検査)
EDITABLE: dict[str, str] = {
    "status": "連携状態(active / blocked)",
    "allowed_roles": "このPeerへ委譲できる自システムのロール",
    "relay_to": "このPeerからの依頼を中継してよい先",
    "relay_roles": "このPeerが中継してきた依頼に適用する縮退ロール",
    "allowed_actions": "このPeerから受け付ける書き込み操作",
    "rate_per_min": "このPeerからの受信上限(1分あたり)",
}


class PolicyError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def normalize(field_name: str, value: Any, *, known_peers: set[str], known_actions: set[str]) -> Any:
    if field_name not in EDITABLE:
        raise PolicyError(f"field not editable: {field_name}")
    if field_name == "status":
        if value not in ("active", "blocked"):
            raise PolicyError("status must be active or blocked")
        return value
    if field_name == "rate_per_min":
        try:
            v = int(value)
        except (TypeError, ValueError):
            raise PolicyError("rate_per_min must be an integer") from None
        if not 1 <= v <= 600:
            raise PolicyError("rate_per_min must be 1..600")
        return v
    if not isinstance(value, list) or len(value) > 16:
        raise PolicyError(f"{field_name} must be a list (max 16)")
    items = sorted({str(x).strip() for x in value if str(x).strip()})
    if any(not _ID.match(x) for x in items):
        raise PolicyError(f"{field_name} has invalid item")
    if field_name == "relay_to" and not set(items) <= known_peers:
        raise PolicyError("relay_to must reference configured peers")
    if field_name == "allowed_actions" and not set(items) <= known_actions:
        raise PolicyError("allowed_actions must reference declared actions")
    return items


@dataclass
class PolicyChange:
    id: str
    scope: str  # live | demo
    peer: str
    field: str
    old: Any
    new: Any
    reason: str
    proposed_by: str
    status: str = "proposed"  # proposed | applied | rejected | conflict
    decided_by: str | None = None
    decided_at: float | None = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PolicyChange":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def new_change(scope: str, peer: str, field_name: str, old: Any, new: Any, reason: str, actor: str) -> PolicyChange:
    return PolicyChange(id=f"chg_{uuid.uuid4().hex[:12]}", scope=scope, peer=peer, field=field_name,
                        old=old, new=new, reason=reason[:300], proposed_by=actor[:64])
