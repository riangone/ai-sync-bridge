"""MCP サーバー(app/mcp_server.py)の回帰テスト。ブリッジ API はアプリ内で直結(ネットワーク不要)。"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile

import httpx
from fastapi import FastAPI

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from app import deps  # noqa: E402
from app.mcp_server import BridgeMCP  # noqa: E402
from app.routers import bridge as bridge_router  # noqa: E402
from test_query_catalog import _rt  # noqa: E402


def _call(server, method, params=None, mid=1):
    return asyncio.run(server.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}))


def _server(rt, key):
    app = FastAPI()
    app.include_router(bridge_router.router)
    app.dependency_overrides[deps.get_bridge] = lambda: rt
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge.local")
    return BridgeMCP(client, key)


def test_handshake_and_tool_list_are_read_only():
    with tempfile.TemporaryDirectory() as tmp:
        s = _server(_rt(tmp), "k-east")
        init = _call(s, "initialize", {"protocolVersion": "2025-03-26"})["result"]
        assert init["protocolVersion"] == "2025-03-26" and "tools" in init["capabilities"]
        assert asyncio.run(s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})) is None
        tools = _call(s, "tools/list")["result"]["tools"]
        assert {t["name"] for t in tools} == {"bridge_search", "bridge_ask", "list_queries", "run_query"}
        assert all(t["annotations"]["readOnlyHint"] for t in tools), "書き込み系の道具は出さない"
        assert _call(s, "nope")["error"]["code"] == -32601


def test_tools_use_the_callers_key_and_server_side_acl():
    with tempfile.TemporaryDirectory() as tmp:
        rt = _rt(tmp)
        asyncio.run(rt.sync("t"))
        east = _server(rt, "k-east")
        r = _call(east, "tools/call", {"name": "run_query", "arguments": {"query_id": "by_customer"}})["result"]
        data = json.loads(r["content"][0]["text"])
        assert not r["isError"] and data["groups"][0]["key"] == "加藤商会"
        assert all(g["key"] != "秘密商事" for g in data["groups"]), "MCP 経由でも権限は広がらない"
        r = _call(east, "tools/call", {"name": "bridge_search", "arguments": {"query": "加藤商会"}})["result"]
        assert json.loads(r["content"][0]["text"])["results"]
        r = _call(east, "tools/call", {"name": "list_queries", "arguments": {}})["result"]
        assert "overdue" in r["content"][0]["text"]
        # 匿名(キーなし)では定型クエリは 401 → isError
        anon = _server(rt, None)
        r = _call(anon, "tools/call", {"name": "run_query", "arguments": {"query_id": "overdue"}})["result"]
        assert r["isError"] and "401" in r["content"][0]["text"]
        # 監査はサーバー側に残る
        assert rt.audit.query(kind="query.run", limit=5)[0]["actor"] == "east"


def test_bad_arguments_are_tool_errors_not_crashes():
    with tempfile.TemporaryDirectory() as tmp:
        s = _server(_rt(tmp), "k-east")
        for name, args in [("run_query", {"query_id": "../../admin"}), ("bridge_search", {}),
                           ("unknown_tool", {}), ("run_query", {"query_id": "by_status", "args": {}})]:
            r = _call(s, "tools/call", {"name": name, "arguments": args})["result"]
            assert r["isError"], (name, r)


def test_stdio_transport_end_to_end():
    """実プロセスで 1 行 1 JSON の往復ができる(ブリッジへの接続失敗は isError で返る)。"""
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            "not json",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "list_queries", "arguments": {}}}]
    stdin = "\n".join(m if isinstance(m, str) else json.dumps(m) for m in msgs) + "\n"
    env = {**os.environ, "AISB_BRIDGE_URL": "http://127.0.0.1:9", "AISB_MCP_TIMEOUT": "2"}
    out = subprocess.run([sys.executable, "-m", "app.mcp_server"], input=stdin, capture_output=True, text=True,
                         cwd=os.path.join(os.path.dirname(__file__), ".."), env=env, timeout=30)
    lines = [json.loads(x) for x in out.stdout.splitlines()]
    assert [x.get("id") for x in lines] == [1, None, 2]
    assert lines[1]["error"]["code"] == -32700
    assert lines[2]["result"]["isError"] and "接続できません" in lines[2]["result"]["content"][0]["text"]
