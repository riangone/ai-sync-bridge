"""
ai-api-server 全エンドポイント共通の RBAC / ACL ミドルウェア。

既存では /api/admin, /api/search のみ require_operator、/api/bridge と /api/chat(grounded=true)
のみ PrincipalResolver で保護されていた。企業本番環境では全 /api/* エンドポイントに対して
バックエンド側で強制的にロールベース認可を適用する必要がある。

有効化:
  AISB_API_ACL_ENABLED=true  (既定 false: 公開デモ・既存テストとの互換性を維持)

認証解決の優先順位:
  1. 内部直接呼び出し (リバースプロキシ非経由の loopback かつ AISB_API_ACL_ALLOW_LOCAL_DIRECT=true の場合)
     → 運用者向けローカル呼び出しとして admin 扱い(既定は false: 本番は明示ヘッダ/キー必須)
  2. X-AISB-Key / Authorization: Bearer (api_key モード)
  3. X-AISB-User / X-AISB-Tenant / X-AISB-Roles / X-AISB-Depts (trusted_header モード)
  4. Bridge の PrincipalResolver (mode != "none" の場合)
"""
from __future__ import annotations

import os
from typing import Iterable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.bridge.acl import ADMIN_ROLE, ANONYMOUS, Principal, PrincipalResolver

# 常に ACL を免除するパス(ヘルスチェック、および独自 ACL を持つブリッジ)
EXEMPT_EXACT_PATHS: frozenset[str] = frozenset({"/api/health", "/api/feedback"})
EXEMPT_PREFIXES: tuple[str, ...] = ("/api/bridge/",)

# すべてのロールを許可する管理者ロール集合
SUPER_ROLES: frozenset[str] = frozenset({ADMIN_ROLE, "admin"})

# "*" は「認証済み(非匿名)であれば任意のロールで許可」を意味する
ANY_AUTHENTICATED = "*"

# ルートプレフィックスごとの許可ロール定義(最長一致で評価)
DEFAULT_ROUTE_ROLES: dict[str, frozenset[str]] = {
    "/api/admin": frozenset({"admin", ADMIN_ROLE}),
    "/api/feedback/summary": frozenset({"admin", ADMIN_ROLE}),
    "/api/profit-report": frozenset({"admin", ADMIN_ROLE, "manager", "finance", "accounting"}),
    "/api/ar-ap": frozenset({"admin", ADMIN_ROLE, "manager", "finance", "accounting"}),
    "/api/purchase-order": frozenset({"admin", ADMIN_ROLE, "manager", "inventory", "purchasing", "sales"}),
    "/api/inventory": frozenset({"admin", ADMIN_ROLE, "manager", "inventory", "purchasing", "sales"}),
    "/api/orders": frozenset({"admin", ADMIN_ROLE, "manager", "sales", "support"}),
    "/api/customers": frozenset({"admin", ADMIN_ROLE, "manager", "sales", "support"}),
    "/api/recommend": frozenset({"admin", ADMIN_ROLE, "manager", "sales", "support"}),
    "/api/conversational-input": frozenset({"admin", ADMIN_ROLE, "manager", "sales", "support"}),
    "/api/nlsql": frozenset({"admin", ADMIN_ROLE, "manager", "analyst", "finance"}),
    "/api/cross-analysis": frozenset({"admin", ADMIN_ROLE, "manager", "analyst", "finance"}),
    "/api/analytics": frozenset({"admin", ADMIN_ROLE, "manager", "analyst", "finance"}),
    "/api/analysis-history": frozenset({"admin", ADMIN_ROLE, "manager", "analyst", "finance"}),
    "/api/workflows": frozenset({ANY_AUTHENTICATED}),
    "/api/notifications": frozenset({ANY_AUTHENTICATED}),
    "/api/push": frozenset({ANY_AUTHENTICATED}),
    "/api/ocr": frozenset({ANY_AUTHENTICATED}),
    "/api/chat": frozenset({ANY_AUTHENTICATED}),
    "/api/local-ai": frozenset({ANY_AUTHENTICATED}),
    "/api/web-search": frozenset({ANY_AUTHENTICATED}),
    "/api/realestate": frozenset({ANY_AUTHENTICATED}),
    "/api/search": frozenset({ANY_AUTHENTICATED}),
}


def is_acl_enabled() -> bool:
    return os.getenv("AISB_API_ACL_ENABLED", "false").lower() in ("1", "true", "yes")


def _parse_api_keys_env() -> list[dict]:
    """AISB_API_ACL_KEYS="key1:user1:sales,manager;key2:admin1:admin" 形式をパースする。"""
    raw = os.getenv("AISB_API_ACL_KEYS", "").strip()
    if not raw:
        return []
    entries: list[dict] = []
    for item in raw.split(";"):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":")
        if len(parts) < 2:
            continue
        key = parts[0].strip()
        user_id = parts[1].strip()
        roles = [r.strip() for r in parts[2].split(",") if r.strip()] if len(parts) >= 3 else []
        tenant = parts[3].strip() if len(parts) >= 4 and parts[3].strip() else None
        if key and user_id:
            entries.append({"key": key, "user_id": user_id, "roles": roles, "tenant": tenant})
    return entries


def build_api_resolver() -> PrincipalResolver:
    """環境変数から全API共通の PrincipalResolver を構築する。"""
    mode = os.getenv("AISB_API_ACL_MODE", "trusted_header").strip().lower()
    if mode == "api_key":
        return PrincipalResolver({"mode": "api_key", "api_keys": _parse_api_keys_env()})
    if mode in ("trusted_header", "none"):
        return PrincipalResolver({"mode": mode})
    raise ValueError(f"unknown AISB_API_ACL_MODE: {mode}")


def required_roles_for_path(path: str, route_roles: dict[str, frozenset[str]] | None = None) -> frozenset[str]:
    """指定パスに必要なロール集合を最長プレフィックス一致で返す。未知の /api/* は既定で認証必須。"""
    mapping = route_roles or DEFAULT_ROUTE_ROLES
    best_prefix = ""
    best_roles: frozenset[str] | None = None
    for prefix, roles in mapping.items():
        if (path == prefix or path.startswith(prefix + "/")) and len(prefix) > len(best_prefix):
            best_prefix = prefix
            best_roles = roles
    return best_roles if best_roles is not None else frozenset({ANY_AUTHENTICATED})


def is_authorized(principal: Principal, allowed_roles: Iterable[str]) -> bool:
    if principal == ANONYMOUS or not principal.user_id or principal.user_id == "anonymous":
        return False
    allowed = set(allowed_roles)
    if ANY_AUTHENTICATED in allowed:
        return True
    p_roles = set(principal.roles)
    if p_roles & SUPER_ROLES:
        return True
    return bool(p_roles & allowed)


class ApiAclMiddleware(BaseHTTPMiddleware):
    """AISB_API_ACL_ENABLED=true 時に全 /api/* へロールベース ACL を強制するミドルウェア。"""

    def __init__(self, app, route_roles: dict[str, frozenset[str]] | None = None):
        super().__init__(app)
        self._route_roles = route_roles or DEFAULT_ROUTE_ROLES

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS" or not is_acl_enabled():
            return await call_next(request)

        path = request.url.path
        if not path.startswith("/api/") or path in EXEMPT_EXACT_PATHS or path.startswith(EXEMPT_PREFIXES):
            return await call_next(request)

        resolver = build_api_resolver()
        try:
            principal = resolver.resolve(request)
        except Exception as exc:
            status = getattr(exc, "status_code", 401)
            detail = getattr(exc, "detail", "unauthorized")
            return JSONResponse(status_code=status, content={"error": True, "detail": detail})

        if principal == ANONYMOUS:
            return JSONResponse(status_code=401, content={"error": True, "detail": "authentication required"})

        needed = required_roles_for_path(path, self._route_roles)
        if not is_authorized(principal, needed):
            return JSONResponse(
                status_code=403,
                content={"error": True, "detail": "insufficient role for this endpoint"},
            )

        request.state.principal = principal
        return await call_next(request)
