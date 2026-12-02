"""
AI-Sync Bridge の MCP サーバー(stdio)。Claude Desktop / IDE などの MCP クライアントから
ブリッジの権限付き検索・回答・定型クエリを道具として使えるようにする。

    AISB_BRIDGE_URL=http://127.0.0.1:5011 AISB_BRIDGE_KEY=<利用者の API キー> \\
    python -m app.mcp_server

設計:
  - **このプロセスはデータを直接読まない。** ブリッジの HTTP API を、利用者本人のキーで呼ぶだけ。
    ACL・監査ログ・回数制限はすべてサーバー側でそのまま効く(MCP 経由で権限が広がらない)。
  - 依存ライブラリなし(httpx のみ)。MCP の stdio トランスポート(1 行 1 JSON-RPC)を最小実装する。
  - 書き込み系(同期・承認・A2A の操作)は道具として出さない。読み取りだけ。

Claude Desktop の設定例(claude_desktop_config.json):
  {"mcpServers": {"aisb": {"command": "/path/ai-api-server/.venv/bin/python",
     "args": ["-m", "app.mcp_server"], "cwd": "/path/ai-api-server",
     "env": {"AISB_BRIDGE_URL": "http://127.0.0.1:5011", "AISB_BRIDGE_KEY": "..."}}}}
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import httpx

PROTOCOL_VERSION = "2025-06-18"
# 新しい順。stdio / HTTP の両方で使う
SUPPORTED_VERSIONS = (PROTOCOL_VERSION, "2025-03-26", "2024-11-05")


def negotiate_version(requested) -> str:
    """クライアントの希望が対応版ならそれを、未対応なら最新版を返す(切断判断はクライアント側)。"""
    return requested if requested in SUPPORTED_VERSIONS else PROTOCOL_VERSION
SERVER_INFO = {"name": "aisb-bridge", "version": "0.1.0"}

TOOLS = [
    {
        "name": "bridge_search",
        "description": "旧システムから同期した業務データを、呼び出し利用者の権限で検索する。"
                       "閲覧できない文書は返らない。根拠文書の一覧(source/entity/pk/抜粋)を返す。",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "検索語(日本語の自然文でよい)"},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
            "entities": {"type": "array", "items": {"type": "string"}, "description": "対象エンティティで絞る(任意)"}},
            "required": ["query"]},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "bridge_ask",
        "description": "閲覧可能な文書だけを根拠に、ブリッジ側の LLM が日本語で回答する(根拠の参照付き)。",
        "inputSchema": {"type": "object", "properties": {
            "question": {"type": "string"},
            "session_id": {"type": "string", "default": "mcp"}},
            "required": ["question"]},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "list_queries",
        "description": "導入先で定義された定型クエリ(期日超過の請求・在庫順など、集計や日付比較が要る質問)の一覧と引数。",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "run_query",
        "description": "定型クエリを引数付きで実行する。行単位の権限で絞った結果(行・件数・集計)を返す。"
                       "検索では答えられない一覧・集計・日付比較はこちらを使う。",
        "inputSchema": {"type": "object", "properties": {
            "query_id": {"type": "string"},
            "args": {"type": "object", "description": "list_queries の params に従う"}},
            "required": ["query_id"]},
        "annotations": {"readOnlyHint": True},
    },
]

# tool 名 → (HTTP メソッド, パス, 本文を作る関数)
_ROUTES = {
    "bridge_search": ("POST", "/api/bridge/search",
                      lambda a: {k: a[k] for k in ("query", "top_k", "entities") if k in a}),
    "bridge_ask": ("POST", "/api/bridge/ask",
                   lambda a: {"question": a["question"], "session_id": a.get("session_id", "mcp")}),
    "list_queries": ("GET", "/api/bridge/queries", lambda a: None),
    "run_query": ("POST", None, lambda a: {"args": a.get("args") or {}}),
}


class BridgeMCP:
    def __init__(self, client: httpx.AsyncClient, api_key: str | None):
        self.client = client
        self.headers = {"X-AISB-Key": api_key} if api_key else {}

    async def call_tool(self, name: str, args: dict) -> dict:
        if name not in _ROUTES:
            return _tool_error(f"unknown tool: {name}")
        method, path, body = _ROUTES[name]
        try:
            if name == "run_query":
                qid = str(args.get("query_id") or "")
                if not qid.replace("_", "").isalnum():
                    return _tool_error("query_id が不正です")
                path = f"/api/bridge/queries/{qid}"
            payload = body(args)
        except KeyError as e:
            return _tool_error(f"必須の引数がありません: {e}")
        try:
            r = await self.client.request(method, path, headers=self.headers, json=payload)
        except httpx.HTTPError as e:
            return _tool_error(f"ブリッジに接続できません: {type(e).__name__}")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except Exception:  # noqa: BLE001
                detail = r.text[:300]
            return _tool_error(f"HTTP {r.status_code}: {detail}")
        return {"content": [{"type": "text", "text": json.dumps(r.json(), ensure_ascii=False)}],
                "isError": False}

    async def handle(self, msg: dict) -> dict | None:
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:  # 通知(notifications/initialized 等)には応答しない
            return None
        if method == "initialize":
            ver = negotiate_version((msg.get("params") or {}).get("protocolVersion"))
            return _ok(mid, {"protocolVersion": ver,
                             "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO})
        if method == "ping":
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": TOOLS})
        if method == "tools/call":
            p = msg.get("params") or {}
            return _ok(mid, await self.call_tool(p.get("name", ""), p.get("arguments") or {}))
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _tool_error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


async def serve_stdio() -> None:
    base = os.environ.get("AISB_BRIDGE_URL", "http://127.0.0.1:5011").rstrip("/")
    key = os.environ.get("AISB_BRIDGE_KEY") or None
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(base_url=base, timeout=float(os.environ.get("AISB_MCP_TIMEOUT", "120"))) as client:
        server = BridgeMCP(client, key)
        while True:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                return
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            else:
                resp = await server.handle(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    asyncio.run(serve_stdio())
