"""
OIDC アクセストークン(JWT)検証。Entra ID / Okta / Keycloak / Google 等の実 IdP を想定する。

profile 例:
  auth:
    mode: oidc
    oidc:
      issuer: https://login.microsoftonline.com/<tenant>/v2.0
      audience: api://aisb
      jwks_uri: https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys  # 省略時は issuer の discovery から解決
      # jwks: {keys: [...]}        # 閉域網向け: JWKS を直接埋め込む(取得しない)
      algorithms: [RS256, ES256]   # 既定。HS256 は hs256_secret を設定したときだけ追加で許可
      leeway_sec: 60
      jwks_cache_sec: 3600
      user_claim: sub / tenant_claim: tenant / roles_claim: roles / depts_claim: depts

安全上の決まり:
  - 受け付けるアルゴリズムは設定で固定する(ヘッダの alg を信用しない)。none は常に拒否。
  - 非対称アルゴリズムの鍵は JWKS からだけ取り、HS* の鍵は hs256_secret からだけ取る
    (公開鍵を HMAC 秘密鍵として使わせる「アルゴリズム混同」攻撃を構造的に防ぐ)。
  - 未知の kid は鍵ローテーションとみなし JWKS を取り直すが、取り直しは min_refresh_sec に1回まで
    (偽 kid の連打で IdP へのリクエストを増幅させない)。
  - exp は必須。iss/aud は設定されていれば必須。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

import jwt
from fastapi import HTTPException

ASYMMETRIC_ALGS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"})
HMAC_ALGS = frozenset({"HS256", "HS384", "HS512"})
DEFAULT_ALGS = ("RS256", "ES256")

FetchJson = Callable[[str], dict]


def _http_get_json(url: str) -> dict:
    import httpx

    r = httpx.get(url, timeout=5.0, follow_redirects=False)
    r.raise_for_status()
    return r.json()


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})


class JwksCache:
    """JWKS の取得とキャッシュ。kid → PyJWK。スレッド安全。"""

    def __init__(self, *, jwks_uri: str | None, static_jwks: dict | None, fetch: FetchJson,
                 ttl_sec: float = 3600, min_refresh_sec: float = 30):
        self._uri = jwks_uri
        self._fetch = fetch
        self._ttl = ttl_sec
        self._min_refresh = min_refresh_sec
        self._lock = threading.Lock()
        self._keys: dict[str, jwt.PyJWK] = {}
        self._loaded_at = 0.0
        self._static = static_jwks is not None
        if static_jwks is not None:
            self._keys = self._parse(static_jwks)
            self._loaded_at = time.time()

    @staticmethod
    def _parse(doc: dict) -> dict[str, jwt.PyJWK]:
        out: dict[str, jwt.PyJWK] = {}
        for i, k in enumerate(doc.get("keys") or []):
            if k.get("use", "sig") != "sig":
                continue
            try:
                jwk = jwt.PyJWK(k)
                jwk._aisb_alg = k.get("alg")  # JWK が alg を宣言していればそれ以外では使わせない
            except Exception:  # noqa: BLE001 — 未対応の鍵種別は飛ばす(他の鍵は使える)
                continue
            out[str(k.get("kid") or f"_idx{i}")] = jwk
        return out

    def _refresh(self, *, force: bool) -> None:
        if self._static or not self._uri:
            return
        now = time.time()
        if force and now - self._loaded_at < self._min_refresh:
            return
        if not force and self._keys and now - self._loaded_at < self._ttl:
            return
        try:
            keys = self._parse(self._fetch(self._uri))
        except Exception:  # noqa: BLE001
            if self._keys:
                return  # IdP 一時障害: 期限切れでも手持ちの鍵で検証を続ける
            raise HTTPException(status_code=503, detail="OIDC JWKS を取得できません") from None
        self._keys = keys
        self._loaded_at = now

    def get(self, kid: str | None) -> jwt.PyJWK:
        with self._lock:
            self._refresh(force=False)
            key = self._lookup(kid)
            if key is None:
                self._refresh(force=True)
                key = self._lookup(kid)
        if key is None:
            raise _unauthorized("unknown token signing key")
        return key

    def _lookup(self, kid: str | None) -> jwt.PyJWK | None:
        if kid is not None:
            return self._keys.get(kid)
        # kid なしのトークンは、鍵が1本だけのときに限り受け付ける
        return next(iter(self._keys.values())) if len(self._keys) == 1 else None


class OidcVerifier:
    def __init__(self, cfg: dict, *, fetch: FetchJson | None = None):
        self.cfg = dict(cfg or {})
        self.issuer: str | None = self.cfg.get("issuer") or None
        self.audience: str | None = self.cfg.get("audience") or None
        self.leeway = float(self.cfg.get("leeway_sec", 60))
        self._hs_secret: str = self.cfg.get("hs256_secret") or ""
        algs = [str(a) for a in (self.cfg.get("algorithms") or DEFAULT_ALGS)]
        if self._hs_secret and "HS256" not in algs:
            algs.append("HS256")  # 後方互換: 旧設定(hs256_secret のみ)をそのまま動かす
        bad = [a for a in algs if a not in ASYMMETRIC_ALGS | HMAC_ALGS]
        if bad:
            raise ValueError(f"auth.oidc.algorithms に未対応/禁止のアルゴリズム: {bad}")
        self.algorithms = tuple(algs)
        self._fetch = fetch or _http_get_json
        self._jwks: JwksCache | None = None
        self._jwks_init_lock = threading.Lock()
        if any(a in HMAC_ALGS for a in algs) and not self._hs_secret:
            raise ValueError("auth.oidc: HS* を許可するには hs256_secret が必要です")
        self._needs_jwks = any(a in ASYMMETRIC_ALGS for a in algs)
        if self._needs_jwks and not (self.cfg.get("jwks") or self.cfg.get("jwks_uri") or self.issuer):
            raise ValueError("auth.oidc: jwks / jwks_uri / issuer のいずれかが必要です")

    def _jwks_cache(self) -> JwksCache:
        if self._jwks is not None:
            return self._jwks
        with self._jwks_init_lock:
            if self._jwks is None:
                uri = self.cfg.get("jwks_uri")
                static = self.cfg.get("jwks")
                if not static and not uri:
                    try:
                        disc = self._fetch(self.issuer.rstrip("/") + "/.well-known/openid-configuration")
                    except Exception:  # noqa: BLE001
                        raise HTTPException(status_code=503, detail="OIDC discovery に失敗しました") from None
                    uri = disc.get("jwks_uri")
                    if not uri:
                        raise HTTPException(status_code=503, detail="OIDC discovery に jwks_uri がありません")
                self._jwks = JwksCache(
                    jwks_uri=uri, static_jwks=static, fetch=self._fetch,
                    ttl_sec=float(self.cfg.get("jwks_cache_sec", 3600)),
                    min_refresh_sec=float(self.cfg.get("jwks_min_refresh_sec", 30)),
                )
        return self._jwks

    def verify(self, token: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise _unauthorized("malformed bearer token") from None
        alg = header.get("alg")
        if alg not in self.algorithms:
            raise _unauthorized(f"unsupported jwt alg: {alg}")
        if alg in HMAC_ALGS:
            key: Any = self._hs_secret
        else:
            jwk = self._jwks_cache().get(header.get("kid"))
            pinned = getattr(jwk, "_aisb_alg", None)
            if pinned and pinned != alg:
                raise _unauthorized("token alg does not match signing key")
            key = jwk.key
        options = {"require": ["exp"], "verify_aud": bool(self.audience), "verify_iss": bool(self.issuer)}
        try:
            return jwt.decode(
                token, key, algorithms=[alg], audience=self.audience, issuer=self.issuer,
                leeway=self.leeway, options=options,
            )
        except jwt.ExpiredSignatureError:
            raise _unauthorized("bearer token expired") from None
        except jwt.ImmatureSignatureError:
            raise _unauthorized("bearer token not yet valid") from None
        except jwt.InvalidIssuerError:
            raise _unauthorized("invalid token issuer") from None
        except jwt.InvalidAudienceError:
            raise _unauthorized("invalid token audience") from None
        except jwt.MissingRequiredClaimError as e:
            raise _unauthorized(f"missing required claim: {e.claim}") from None
        except jwt.InvalidSignatureError:
            raise _unauthorized("invalid bearer token signature") from None
        except jwt.PyJWTError:
            raise _unauthorized("invalid bearer token") from None

