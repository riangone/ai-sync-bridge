"""
Principal(呼び出し主体)の解決と、文書ACLとの照合。

認証モード(profile の auth.mode):
  - api_key        : X-AISB-Key / Authorization: Bearer のキーで principal を引く(推奨)
  - trusted_header : 前段ゲートウェイ(SSO/リバースプロキシ)が付与する X-AISB-User/Tenant/
                     Roles/Depts をそのまま信用する。ゲートウェイ配下でのみ使うこと。
  - none           : 全員匿名。ACL未設定(public)の文書だけが見える。

照合ルール(default deny):
  - tenant : 文書に tenant があれば principal.tenant と一致必須(管理者も越境不可)
  - roles  : 文書に roles があれば principal.roles と1つ以上一致
  - depts  : 文書に depts があれば principal.depts と1つ以上一致
             (principal が "dept:*" ロールを持つ場合のみ部門制限を免除)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import HTTPException, Request

from app.bridge.models import DocAcl

ADMIN_ROLE = "bridge_admin"
ALL_DEPTS_ROLE = "dept:*"


@dataclass(frozen=True)
class Principal:
    user_id: str
    tenant: str | None = None
    roles: tuple[str, ...] = ()
    depts: tuple[str, ...] = ()

    @property
    def is_admin(self) -> bool:
        return ADMIN_ROLE in self.roles

    def to_json(self) -> dict:
        return {"user_id": self.user_id, "tenant": self.tenant, "roles": list(self.roles), "depts": list(self.depts)}


ANONYMOUS = Principal(user_id="anonymous")


def can_read(p: Principal, acl: DocAcl) -> bool:
    if acl.tenant is not None and acl.tenant != p.tenant:
        return False
    if acl.roles and not set(acl.roles) & set(p.roles):
        return False
    if acl.depts and ALL_DEPTS_ROLE not in p.roles and not set(acl.depts) & set(p.depts):
        return False
    return True


def _ts(v) -> float | None:
    """auth.api_keys[].expires_at / not_before: ISO 8601 文字列(または epoch 秒)。空なら無期限。"""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp()
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _split(v: str | None) -> tuple[str, ...]:
    return tuple(x.strip() for x in (v or "").split(",") if x.strip())


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def _verify_hs256_jwt(token: str, secret: str, *, issuer: str | None = None, audience: str | None = None) -> dict:
    """最小依存の OIDC/JWT (HS256) 検証。署名・有効期限・iss/aud を検査し payload を返す。"""
    parts = token.split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="malformed bearer token")
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64))
        payload = json.loads(_b64url_decode(payload_b64))
        sig = _b64url_decode(sig_b64)
    except Exception:
        raise HTTPException(status_code=401, detail="invalid bearer token encoding") from None
    if header.get("alg") != "HS256":
        raise HTTPException(status_code=401, detail=f"unsupported jwt alg: {header.get('alg')}")
    expected = hmac.new(secret.encode("utf-8"), f"{header_b64}.{payload_b64}".encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="invalid bearer token signature")
    now = time.time()
    exp = payload.get("exp")
    if exp is not None and now >= float(exp):
        raise HTTPException(status_code=401, detail="bearer token expired")
    nbf = payload.get("nbf")
    if nbf is not None and now < float(nbf):
        raise HTTPException(status_code=401, detail="bearer token not yet valid")
    if issuer and payload.get("iss") != issuer:
        raise HTTPException(status_code=401, detail="invalid token issuer")
    if audience:
        aud = payload.get("aud")
        ok_aud = (aud == audience) or (isinstance(aud, list) and audience in aud)
        if not ok_aud:
            raise HTTPException(status_code=401, detail="invalid token audience")
    return payload


def _as_tuple(v) -> tuple[str, ...]:
    if not v:
        return ()
    if isinstance(v, str):
        return _split(v)
    if isinstance(v, (list, tuple)):
        return tuple(str(x).strip() for x in v if str(x).strip())
    return ()


class PrincipalResolver:
    def __init__(self, auth_cfg: dict | None):
        cfg = auth_cfg or {}
        self.mode: str = cfg.get("mode", "none")
        if self.mode not in ("none", "api_key", "trusted_header", "oidc"):
            raise ValueError(f"unknown auth.mode: {self.mode}")
        self._oidc: dict = dict(cfg.get("oidc") or {})
        # キー → (主体, 有効開始, 有効期限)。同じ user_id に複数キーを並べればローテーション中も両方通る
        self._keys: dict[str, tuple[Principal, float | None, float | None]] = {}
        self._by_user: dict[str, Principal] = {}
        for entry in cfg.get("api_keys", []) or []:
            key = entry.get("key")
            if not key:
                continue
            p = Principal(
                user_id=str(entry["user_id"]),
                tenant=entry.get("tenant"),
                roles=tuple(entry.get("roles") or ()),
                depts=tuple(entry.get("depts") or ()),
            )
            self._keys[key] = (p, _ts(entry.get("not_before")), _ts(entry.get("expires_at")))
            self._by_user.setdefault(p.user_id, p)

    def principal_for_user(self, user_id: str) -> Principal | None:
        """アクセストークンの sub から主体を引く(有効なキーが1本以上残っている主体だけ)。"""
        now = time.time()
        for p, nbf, exp in self._keys.values():
            if p.user_id == user_id and (nbf is None or nbf <= now) and (exp is None or now < exp):
                return p
        return None

    def check_key(self, key: str) -> Principal | None:
        """キー単体の照合(期限切れ・開始前は None)。トークン発行の client_secret 確認に使う。"""
        now = time.time()
        found = None
        for k, (p, nbf, exp) in self._keys.items():
            if hmac.compare_digest(k.encode(), key.encode()):
                found = p if (nbf is None or nbf <= now) and (exp is None or now < exp) else None
        return found

    def key_inventory(self) -> list[dict]:
        """運用画面向けのキー一覧(キー本体は出さない)。"""
        now = time.time()
        out = []
        for k, (p, nbf, exp) in self._keys.items():
            out.append({"user_id": p.user_id, "fingerprint": hashlib.sha256(k.encode()).hexdigest()[:8],
                        "not_before": nbf, "expires_at": exp,
                        "active": (nbf is None or nbf <= now) and (exp is None or now < exp)})
        return out

    def resolve(self, request: Request) -> Principal:
        h = request.headers
        if self.mode == "none":
            return ANONYMOUS
        if self.mode == "trusted_header":
            user = h.get("x-aisb-user")
            if not user:
                return ANONYMOUS
            return Principal(user, h.get("x-aisb-tenant") or None, _split(h.get("x-aisb-roles")), _split(h.get("x-aisb-depts")))
        if self.mode == "oidc":
            auth = h.get("authorization") or ""
            if not auth.lower().startswith("bearer "):
                return ANONYMOUS
            token = auth[7:].strip()
            secret = self._oidc.get("hs256_secret") or ""
            if not secret:
                raise HTTPException(status_code=503, detail="oidc hs256_secret is not configured")
            claims = _verify_hs256_jwt(
                token,
                secret,
                issuer=self._oidc.get("issuer"),
                audience=self._oidc.get("audience"),
            )
            sub_claim = self._oidc.get("user_claim", "sub")
            user = str(claims.get(sub_claim) or "").strip()
            if not user:
                raise HTTPException(status_code=401, detail="missing subject claim")
            tenant = claims.get(self._oidc.get("tenant_claim", "tenant"))
            roles = _as_tuple(claims.get(self._oidc.get("roles_claim", "roles")))
            depts = _as_tuple(claims.get(self._oidc.get("depts_claim", "depts")))
            return Principal(user, str(tenant) if tenant else None, roles, depts)
        # api_key
        key = h.get("x-aisb-key") or ""
        auth = h.get("authorization") or ""
        if not key and auth.lower().startswith("bearer "):
            key = auth[7:].strip()
        if not key:
            return ANONYMOUS
        p = self.check_key(key)
        if p is not None:
            return p
        raise HTTPException(status_code=401, detail="invalid API key")


def require_admin(p: Principal) -> None:
    if not p.is_admin:
        raise HTTPException(status_code=403, detail=f"role '{ADMIN_ROLE}' required")
