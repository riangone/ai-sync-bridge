"""
/mcp — AI-Sync Bridge Streamable HTTP MCP 端点 (JSON-RPC 2.0)。

支持远程 Agent / IDE (Claude Desktop, Cursor, OpenAI Agents SDK 等) 直接通过 HTTP 连接：
  - POST /mcp : JSON-RPC 2.0 请求 (initialize / ping / tools/list / tools/call / notifications/*)
  - GET  /mcp : 端点能力与协议版本信息

安全与治理:
  - 复用 resolve_human_principal() (支持 api_key / trusted_header / oidc)，并禁止 Peer Agent key 绕过 /a2a
  - 只暴露只读工具 (bridge_search / bridge_ask / list_queries / run_query)
  - 每次 tools/call 均写入防篡改 AuditLog (kind="mcp.tool_call", detail.protocol="mcp")
"""
from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.bridge.acl import Principal
from app.bridge.query_catalog import QueryError
from app.bridge.runtime import BridgeRuntime
from app.deps import get_bridge
from app.mcp_server import PROTOCOL_VERSION, SERVER_INFO, TOOLS, _ok, _tool_error
from app.routers.bridge import answer_or_http_error, principal_dep

router = APIRouter(tags=["mcp"])


@router.get("/mcp")
def mcp_info():
    return {
        "protocol": "mcp",
        "transport": "streamable-http",
        "protocolVersion": PROTOCOL_VERSION,
        "serverInfo": SERVER_INFO,
        "tools": [t["name"] for t in TOOLS],
    }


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
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    mid = msg.get("id")
    method = msg.get("method")
    if mid is None:
        return None
    if method == "initialize":
        client_ver = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION
        ver = client_ver if client_ver <= PROTOCOL_VERSION else PROTOCOL_VERSION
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


@router.post("/mcp")
async def mcp_endpoint(
    request: Request,
    p: Principal = Depends(principal_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
        )

    if isinstance(payload, list):
        responses = []
        for item in payload:
            resp = await _handle_rpc(bridge, p, item)
            if resp is not None:
                responses.append(resp)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(content=responses, headers={"MCP-Protocol-Version": PROTOCOL_VERSION})

    resp = await _handle_rpc(bridge, p, payload)
    if resp is None:
        return Response(status_code=202)
    return JSONResponse(content=resp, headers={"MCP-Protocol-Version": PROTOCOL_VERSION})
