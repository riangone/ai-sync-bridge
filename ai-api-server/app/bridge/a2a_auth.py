"""
A2A の Agent 間認証: OAuth 2.0 client_credentials + 短命アクセストークン(JWT / HS256)。

以前は Peer ごとの固定 Bearer キーを毎回の依頼に載せていた。漏れれば失効まで使われ放題で、
ローテーションの手順もなかった。ここでは:

  1. 長期の秘密(client_secret = Peer キー)は POST /a2a/oauth/token にだけ送る。
  2. 受信側(=認可サーバ兼リソースサーバ)が 5 分の JWT を発行し、/a2a ではその JWT だけを受け付ける
     (a2a.auth.accept_static_keys: false のとき。互換のため既定は true、公開デモの3システムは false)。
  3. JWT は aud=この Agent、scope=a2a に限定。/api/bridge/* など他の経路では JWT は使えない
     (PrincipalResolver は JWT を知らない → 401)。
  4. 署名鍵は kid 付きで複数持てる(先頭で署名、全部で検証)。鍵の入れ替えは
     「新しい鍵を後ろに足す → 先頭へ移す → 古い鍵を消す」で、発行済みトークンを無効にせずに行える。
  5. Peer キー自体のローテーションは auth.api_keys の expires_at(期限後は無効)と、同じ user_id に
     複数キーを並べることで行う(ops/gen-a2a-secrets.sh rotate)。

発行者と検証者が同じ Bridge なので共通鍵(HS256)で足りる。alg はヘッダの値に従わず HS256 に固定する
(alg=none / 鍵混同攻撃の防止)。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from app.bridge.a2a import PeerConfig

TOKEN_PATH = "/a2a/oauth/token"
TOKEN_TTL_SEC = 300
SCOPE = "a2a"
_SKEW = 30


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2 and token.startswith("eyJ")


class TokenError(Exception):
    pass


@dataclass
class SigningKey:
    kid: str
    secret: bytes


class TokenService:
    """この Agent 宛てのアクセストークンの発行と検証。"""

    def __init__(self, agent_id: str, cfg: dict[str, Any] | None = None):
        cfg = cfg or {}
        self.agent_id = agent_id
        self.issuer = f"urn:aisb:a2a:{agent_id}"
        self.audience = f"urn:aisb:a2a:{agent_id}"
        self.ttl = int(cfg.get("token_ttl_sec") or TOKEN_TTL_SEC)
        self.accept_static_keys = bool(cfg.get("accept_static_keys", True))
        keys: list[SigningKey] = []
        for i, k in enumerate(cfg.get("token_keys") or []):
            secret = str((k or {}).get("secret") or "")
            if len(secret) >= 32:
                keys.append(SigningKey(kid=str(k.get("kid") or f"k{i}"), secret=secret.encode()))
        if not keys:
            # 鍵が未設定なら起動ごとの乱数鍵(単一プロセス向け。複数プロセスなら token_keys を必ず設定)
            env = os.getenv(f"AISB_A2A_TOKEN_SECRET_{agent_id.upper()}") or ""
            keys.append(SigningKey(kid="env" if len(env) >= 32 else f"eph-{secrets.token_hex(4)}",
                                   secret=(env.encode() if len(env) >= 32 else secrets.token_bytes(32))))
        self.keys = keys
        self.issued = 0

    @property
    def signing_kid(self) -> str:
        return self.keys[0].kid

    def issue(self, subject: str, *, peer: str) -> dict[str, Any]:
        now = int(time.time())
        key = self.keys[0]
        header = {"alg": "HS256", "typ": "JWT", "kid": key.kid}
        claims = {"iss": self.issuer, "aud": self.audience, "sub": subject, "peer": peer,
                  "scope": SCOPE, "iat": now, "nbf": now - 5, "exp": now + self.ttl, "jti": uuid.uuid4().hex}
        signing_input = f"{_b64(json.dumps(header, separators=(',', ':')).encode())}." \
                        f"{_b64(json.dumps(claims, separators=(',', ':')).encode())}"
        sig = hmac.new(key.secret, signing_input.encode("ascii"), hashlib.sha256).digest()
        self.issued += 1
        return {"access_token": f"{signing_input}.{_b64(sig)}", "token_type": "Bearer",
                "expires_in": self.ttl, "scope": SCOPE, "_claims": claims}

    def verify(self, token: str) -> dict[str, Any]:
        try:
            h64, c64, s64 = token.split(".")
            header = json.loads(_unb64(h64))
        except Exception:
            raise TokenError("malformed token") from None
        if header.get("alg") != "HS256" or header.get("typ") not in (None, "JWT"):
            raise TokenError("unsupported token algorithm")
        key = next((k for k in self.keys if k.kid == header.get("kid")), None)
        if key is None:
            raise TokenError("unknown signing key")
        expected = hmac.new(key.secret, f"{h64}.{c64}".encode("ascii"), hashlib.sha256).digest()
        try:
            sig = _unb64(s64)
        except Exception:
            raise TokenError("malformed token") from None
        if not hmac.compare_digest(expected, sig):
            raise TokenError("invalid token signature")
        claims = json.loads(_unb64(c64))
        now = time.time()
        if claims.get("iss") != self.issuer or claims.get("aud") != self.audience:
            raise TokenError("token not issued for this agent")
        if SCOPE not in str(claims.get("scope", "")).split():
            raise TokenError("insufficient scope")
        if float(claims.get("exp", 0)) < now - _SKEW:
            raise TokenError("token expired")
        if float(claims.get("nbf", 0)) > now + _SKEW:
            raise TokenError("token not yet valid")
        return claims


class TokenClient:
    """相手 Agent のトークンを取得し、期限の少し前まで使い回す(Peer ごと)。"""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[str, float]] = {}
        self.fetched = 0

    def invalidate(self, peer_name: str) -> None:
        self._cache.pop(peer_name, None)

    async def token_for(self, peer: "PeerConfig", *, transport: httpx.AsyncBaseTransport | None = None,
                        client: httpx.AsyncClient | None = None) -> str:
        cached = self._cache.get(peer.name)
        if cached and cached[1] - 30 > time.time():
            return cached[0]
        form = {"grant_type": "client_credentials", "scope": SCOPE}
        if peer.client_id:
            form["client_id"] = peer.client_id
        basic = base64.b64encode(f"{peer.client_id or ''}:{peer.api_key}".encode()).decode()
        url = f"{peer.url}{TOKEN_PATH}"
        headers = {"Authorization": f"Basic {basic}"}
        if client is not None:
            resp = await client.post(url, data=form, headers=headers, timeout=peer.timeout_sec)
        else:
            async with httpx.AsyncClient(timeout=peer.timeout_sec, transport=transport) as c:
                resp = await c.post(url, data=form, headers=headers)
        resp.raise_for_status()
        body = resp.json()
        token = str(body["access_token"])
        self._cache[peer.name] = (token, time.time() + float(body.get("expires_in") or 60))
        self.fetched += 1
        return token


def parse_basic(auth_header: str) -> tuple[str, str] | None:
    if not auth_header.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
    except Exception:
        return None
    if ":" not in raw:
        return None
    cid, secret = raw.split(":", 1)
    return cid, secret
