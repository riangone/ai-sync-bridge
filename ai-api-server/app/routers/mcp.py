"""
/mcp — AI-Sync Bridge Streamable HTTP MCP 端点 (JSON-RPC 2.0)。

支持远程 Agent / IDE (Claude Desktop, Cursor, OpenAI Agents SDK 等) 直接通过 HTTP 连接：
  - POST   /mcp : JSON-RPC 2.0 请求 (initialize / ping / tools/list / tools/call / notifications/*)
  - GET    /mcp : 客户端请求 SSE 流 (Accept: text/event-stream) 时按规范返回 405；
                  普通浏览器/人类访问返回端点元数据
  - DELETE /mcp : 结束会话

传输层规范一致性 (MCP 2025-06-18 Streamable HTTP):
  - Origin 校验 (防 DNS rebinding)，不在白名单 → 403
  - MCP-Protocol-Version 请求头：不支持的版本 → 400；缺省按 2025-03-26 处理
  - Mcp-Session-Id：initialize 时签发 (HMAC 签名、无状态、多 worker 共享)，
    无效/过期/与主体不符 → 404 (客户端据此重新 initialize)
  - 仅含 notification / response 的请求 → 202

安全与治理:
  - 复用 resolve_human_principal() (支持 api_key / trusted_header / oidc)，并禁止 Peer Agent key 绕过 /a2a
  - 只暴露只读工具 (bridge_search / bridge_ask / list_queries / run_query)
  - 每次 tools/call 均写入防篡改 AuditLog (kind="mcp.tool_call", detail.protocol="mcp")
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
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.bridge.acl import Principal
from app.bridge.query_catalog import QueryError
from app.bridge.runtime import BridgeRuntime
from app.config import get_settings
from app.deps import get_bridge
from app.mcp_server import (
    PROTOCOL_VERSION,
    SERVER_INFO,
    SUPPORTED_VERSIONS,
    TOOLS,
    _ok,
    _tool_error,
    negotiate_version,
)
from app.routers.bridge import answer_or_http_error, principal_dep

router = APIRouter(tags=["mcp"])


SESSION_HEADER = "Mcp-Session-Id"


RATE_LIMITED_CODE = -32029  # 実装定義のサーバエラー帯(-32000..-32099)


def _rpc_error(status: int, code: int, message: str, mid=None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}},
    )


def _allowed_origins() -> set[str]:
    s = get_settings()
    return set(s.mcp_allowed_origins or s.cors_origins)


def check_origin(request: Request) -> JSONResponse | None:
    """ブラウザ経由の DNS リバインディング対策。Origin が無い(非ブラウザ)要求は通す。"""
    origin = request.headers.get("origin")
    if not origin:
        return None
    if origin.rstrip("/") in _allowed_origins():
        return None
    return _rpc_error(403, -32000, "origin not allowed")


def check_protocol_version(request: Request) -> JSONResponse | None:
    ver = request.headers.get("mcp-protocol-version")
    if ver is None or ver in SUPPORTED_VERSIONS:
        return None
    return _rpc_error(400, -32000, f"unsupported MCP-Protocol-Version: {ver}")


# ---------------------------------------------------------------- session ----
@lru_cache
def _session_key() -> bytes:
    s = get_settings()
    if s.mcp_session_secret:
        return s.mcp_session_secret.encode()
    # 複数 worker で同じ鍵を使えるよう、DB と同じディレクトリに一度だけ生成して保存する
    path = os.path.join(os.path.dirname(os.path.abspath(s.bridge_db_path)), ".mcp_session_key")
    try:
        with open(path, "rb") as f:
            key = f.read().strip()
            if len(key) >= 32:
                return key
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    key = secrets.token_hex(32).encode()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        return key
    except FileExistsError:  # 別 worker が先に作った
        with open(path, "rb") as f:
            return f.read().strip()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _sign(body: str) -> str:
    return _b64(hmac.new(_session_key(), body.encode("ascii"), hashlib.sha256).digest())


def issue_session(p: Principal, version: str) -> str:
    """無状態セッション ID: <nonce>.<exp>.<ver>.<sig>。主体(tenant/user)に束縛する。
    可視 ASCII のみ(仕様要件)。"""
    exp = int(time.time()) + get_settings().mcp_session_ttl_seconds
    body = f"{secrets.token_urlsafe(12)}.{exp}.{version}"
    sig = _sign(f"{body}|{p.tenant}|{p.user_id}")
    return f"{body}.{sig}"


def verify_session(sid: str, p: Principal) -> bool:
    parts = sid.split(".")
    if len(parts) != 4:
        return False
    nonce, exp, ver, sig = parts
    body = f"{nonce}.{exp}.{ver}"
    if not hmac.compare_digest(sig, _sign(f"{body}|{p.tenant}|{p.user_id}")):
        return False
    try:
        return int(exp) >= int(time.time())
    except ValueError:
        return False


@router.get("/mcp")
def mcp_info(request: Request):
    if (err := check_origin(request)) is not None:
        return err
    # 仕様: サーバ発の SSE ストリームを提供しない場合は 405 を返す
    if "text/event-stream" in request.headers.get("accept", ""):
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})
    return {
        "protocol": "mcp",
        "transport": "streamable-http",
        "protocolVersion": PROTOCOL_VERSION,
        "supportedVersions": list(SUPPORTED_VERSIONS),
        "serverInfo": SERVER_INFO,
        "tools": [t["name"] for t in TOOLS],
    }


@router.delete("/mcp")
def mcp_delete(request: Request, p: Principal = Depends(principal_dep)):
    if (err := check_origin(request)) is not None:
        return err
    sid = request.headers.get(SESSION_HEADER)
    if not sid:
        return _rpc_error(400, -32000, "missing Mcp-Session-Id")
    if not verify_session(sid, p):
        return Response(status_code=404)
    # 無状態セッションなので保持物は無い。クライアントは以後この ID を使わない。
    return Response(status_code=204)


async def _dispatch_tool(bridge: BridgeRuntime, p: Principal, name: str, args: dict) -> dict:
    trace_id = f"mcp-{uuid.uuid4().hex[:12]}"
    try:
        if name == "bridge_search":
            query = str(args.get("query") or "").strip()
            if not query:
                return _tool_error("必須の引数がありません: query")
            top_k = max(1, min(int(args.get("top_k", 5)), 50))
            entities = args.get("entities")
            result = await bridge.search(p, query, top_k, entities)
        elif name == "bridge_ask":
            question = str(args.get("question") or "").strip()
            if not question:
                return _tool_error("必須の引数がありません: question")
            session_id = str(args.get("session_id") or "mcp")[:100]
            result = await answer_or_http_error(bridge, p, question, session_id)
        elif name == "list_queries":
            result = {"queries": bridge.list_queries()}
        elif name == "run_query":
            if p.user_id == "anonymous":
                raise HTTPException(status_code=401, detail="authentication required")
            qid = str(args.get("query_id") or "")
            if not qid or not qid.replace("_", "").isalnum():
                return _tool_error("query_id が不正です")
            result = await bridge.run_query(p, qid, args.get("args") or {})
        else:
            return _tool_error(f"unknown tool: {name}")
    except HTTPException as e:
        bridge.audit.append(
            "mcp.tool_call",
            p.user_id,
            ref=trace_id,
            detail={"protocol": "mcp", "tool": name, "ok": False, "status": e.status_code, "error": str(e.detail)},
        )
        return _tool_error(f"HTTP {e.status_code}: {e.detail}")
    except QueryError as e:
        bridge.audit.append(
            "mcp.tool_call",
            p.user_id,
            ref=trace_id,
            detail={"protocol": "mcp", "tool": name, "ok": False, "error": str(e)},
        )
        return _tool_error(str(e))

    pii_masked = 0
    policy = getattr(bridge, "pii", None)
    if policy is not None and policy.mask_mcp:
        # MCP クライアント(外部 LLM を背負った IDE/エージェント)へ出る直前で不可逆マスク
        masker = policy.masker()
        result = masker.mask_obj(result)
        pii_masked = masker.masked_count
    bridge.audit.append(
        "mcp.tool_call",
        p.user_id,
        ref=trace_id,
        detail={"protocol": "mcp", "tool": name, "ok": True, "tenant": p.tenant, "pii_masked_count": pii_masked},
    )
    return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}], "isError": False}


async def _handle_rpc(bridge: BridgeRuntime, p: Principal, msg: dict) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    mid = msg.get("id")
    method = msg.get("method")
    if mid is None or method is None:
        # notification、またはクライアントからの response: 応答しない
        return None
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32600, "message": "invalid request"}}
    if method == "initialize":
        ver = negotiate_version((msg.get("params") or {}).get("protocolVersion"))
        return _ok(mid, {
            "protocolVersion": ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        })
    if method == "ping":
        return _ok(mid, {})
    if method == "tools/list":
        return _ok(mid, {"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        res = await _dispatch_tool(bridge, p, str(params.get("name") or ""), params.get("arguments") or {})
        return _ok(mid, res)
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def enforce_limits(bridge: BridgeRuntime, p: Principal, items: list) -> JSONResponse | None:
    """テナント単位の毎分レート(request 件数)と 1日クォータ(tools/call 件数)。超過は 429。"""
    reqs = [m for m in items if isinstance(m, dict) and m.get("id") is not None and m.get("method") is not None]
    billable = sum(1 for m in reqs if m.get("method") == "tools/call")
    d = bridge.limits.check("mcp", bridge.limits.subjects(p.tenant), calls=len(reqs), billable=billable)
    if d.allowed:
        return None
    if bridge.limits.should_audit_reject("mcp", d):
        bridge.audit.append("limit.rejected", p.user_id,
                            detail={"protocol": "mcp", **d.as_error_data(), "calls": len(reqs), "billable": billable})
    mid = reqs[0].get("id") if len(items) == 1 and reqs else None
    body = {"jsonrpc": "2.0", "id": mid,
            "error": {"code": RATE_LIMITED_CODE, "message": d.message, "data": d.as_error_data()}}
    return JSONResponse(status_code=429, content=body, headers=d.headers())


@router.post("/mcp")
async def mcp_endpoint(
    request: Request,
    p: Principal = Depends(principal_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    if (err := check_origin(request)) is not None:
        return err
    if (err := check_protocol_version(request)) is not None:
        return err
    try:
        payload = await request.json()
    except Exception:
        return _rpc_error(400, -32700, "parse error")

    is_batch = isinstance(payload, list)
    items = payload if is_batch else [payload]
    if is_batch and not items:
        return _rpc_error(400, -32600, "empty batch")
    is_init = any(isinstance(m, dict) and m.get("method") == "initialize" for m in items)
    if is_init and is_batch:
        # 仕様: initialize は単独で送る
        return _rpc_error(400, -32600, "initialize must not be batched")

    headers = {"MCP-Protocol-Version": PROTOCOL_VERSION}
    sid = request.headers.get(SESSION_HEADER)
    if not is_init:
        if sid:
            if not verify_session(sid, p):
                # 期限切れ・改ざん・別主体の ID → 404 でクライアントに再 initialize させる
                return Response(status_code=404)
        elif get_settings().mcp_require_session:
            return _rpc_error(400, -32000, "missing Mcp-Session-Id")

    if (err := enforce_limits(bridge, p, items)) is not None:
        return err

    responses = []
    for item in items:
        resp = await _handle_rpc(bridge, p, item)
        if resp is not None:
            responses.append(resp)
    if not responses:
        return Response(status_code=202)

    if is_init:
        result = responses[0].get("result") or {}
        ver = result.get("protocolVersion", PROTOCOL_VERSION)
        headers["MCP-Protocol-Version"] = ver
        headers[SESSION_HEADER] = issue_session(p, ver)
    elif sid:
        headers[SESSION_HEADER] = sid
    return JSONResponse(content=responses if is_batch else responses[0], headers=headers)
