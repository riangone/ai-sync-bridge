"""
A2A プロトコルの版差を吸収する層(JSON-RPC バインディング)。

業務ロジック(ACL・中継・縮退)は a2a.py が「版に依らない内部形」で扱い、ここは境界での
読み書きだけを受け持つ。内部形は次のとおり:
  - 状態: kebab 小文字(submitted / working / input-required / auth-required /
          completed / failed / canceled / rejected)
  - Message: {"messageId", "role": "user"|"agent", "parts": [{"text"}|{"data"}], "contextId"?, "taskId"?}

対応版(2026-11 時点の公式仕様 a2a-protocol.org, Latest Released 1.0.0):
  - 1.0: メソッド SendMessage / GetTask / CancelTask / ListTasks、列挙は ROLE_* / TASK_STATE_*、
         Part は {"text": ...} のように kind を持たない。SendMessage の結果は {"task": Task}。
  - 0.3: メソッド message/send / tasks/get / tasks/cancel、列挙は小文字、Part と各オブジェクトに kind。
         SendMessage の結果は Task そのもの。
版の決定は A2A-Version ヘッダ(Major.Minor)。仕様上、空・未指定は 0.3 とみなす。
"""
from __future__ import annotations

import time
from typing import Any

SPEC_VERSION = "1.0"
LEGACY_VERSION = "0.3"
SUPPORTED_VERSIONS = (SPEC_VERSION, LEGACY_VERSION)
VERSION_HEADER = "A2A-Version"
WELL_KNOWN_PATH = "/.well-known/agent-card.json"
RPC_PATH = "/a2a"

# 委譲経路(a2a_chain)を運ぶ独自拡張。AgentCard の capabilities.extensions で宣言する
DELEGATION_EXT_URI = "https://aisync.0101.click/a2a/ext/delegation-chain/v1"

# ---- JSON-RPC / A2A エラーコード(仕様 9.5 / 5.4) ----
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_TASK_NOT_FOUND = -32001
ERR_TASK_NOT_CANCELABLE = -32002
ERR_PUSH_NOT_SUPPORTED = -32003
ERR_UNSUPPORTED_OPERATION = -32004
ERR_CONTENT_TYPE_NOT_SUPPORTED = -32005
ERR_EXTENDED_CARD_NOT_CONFIGURED = -32007
ERR_VERSION_NOT_SUPPORTED = -32009

_REASONS = {
    ERR_PARSE: "PARSE_ERROR",
    ERR_INVALID_REQUEST: "INVALID_REQUEST",
    ERR_METHOD_NOT_FOUND: "METHOD_NOT_FOUND",
    ERR_INVALID_PARAMS: "INVALID_PARAMS",
    ERR_INTERNAL: "INTERNAL",
    ERR_TASK_NOT_FOUND: "TASK_NOT_FOUND",
    ERR_TASK_NOT_CANCELABLE: "TASK_NOT_CANCELABLE",
    ERR_PUSH_NOT_SUPPORTED: "PUSH_NOTIFICATION_NOT_SUPPORTED",
    ERR_UNSUPPORTED_OPERATION: "UNSUPPORTED_OPERATION",
    ERR_CONTENT_TYPE_NOT_SUPPORTED: "CONTENT_TYPE_NOT_SUPPORTED",
    ERR_EXTENDED_CARD_NOT_CONFIGURED: "EXTENDED_AGENT_CARD_NOT_CONFIGURED",
    ERR_VERSION_NOT_SUPPORTED: "VERSION_NOT_SUPPORTED",
}

# ---- 状態 ----
STATES = ("submitted", "working", "input-required", "auth-required",
          "completed", "failed", "canceled", "rejected")
TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected"})

# ---- メソッド表: 版ごとの名前 → 内部操作 ----
OP_SEND, OP_GET, OP_CANCEL, OP_LIST = "send", "get", "cancel", "list"
OP_STREAM, OP_PUSH, OP_EXT_CARD = "stream", "push", "ext_card"
METHODS: dict[str, dict[str, str]] = {
    SPEC_VERSION: {
        "SendMessage": OP_SEND,
        "GetTask": OP_GET,
        "CancelTask": OP_CANCEL,
        "ListTasks": OP_LIST,
        "SendStreamingMessage": OP_STREAM,
        "SubscribeToTask": OP_STREAM,
        "CreateTaskPushNotificationConfig": OP_PUSH,
        "GetTaskPushNotificationConfig": OP_PUSH,
        "ListTaskPushNotificationConfigs": OP_PUSH,
        "DeleteTaskPushNotificationConfig": OP_PUSH,
        "GetExtendedAgentCard": OP_EXT_CARD,
    },
    LEGACY_VERSION: {
        "message/send": OP_SEND,
        "tasks/get": OP_GET,
        "tasks/cancel": OP_CANCEL,
        "message/stream": OP_STREAM,
        "tasks/resubscribe": OP_STREAM,
        "tasks/pushNotificationConfig/set": OP_PUSH,
        "tasks/pushNotificationConfig/get": OP_PUSH,
        "tasks/pushNotificationConfig/list": OP_PUSH,
        "tasks/pushNotificationConfig/delete": OP_PUSH,
        "agent/getAuthenticatedExtendedCard": OP_EXT_CARD,
    },
}


def negotiate_version(raw: str | None) -> str | None:
    """A2A-Version の値から使う版を決める。未対応なら None(呼び出し側で -32009)。"""
    v = (raw or "").strip()
    if not v:
        return LEGACY_VERSION  # 仕様 3.6.2: 空は 0.3 とみなす
    parts = v.split(".")
    mm = ".".join(parts[:2]) if len(parts) >= 2 else v  # "1.0.0" のような送信にも寛容に
    return mm if mm in SUPPORTED_VERSIONS else None


def iso_ts(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# ---------------- 状態・ロール ----------------
def state_to_wire(state: str, version: str) -> str:
    if version == SPEC_VERSION:
        return "TASK_STATE_" + state.upper().replace("-", "_")
    return state


def state_from_wire(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.upper().startswith("TASK_STATE_"):
        s = s[len("TASK_STATE_"):].lower().replace("_", "-")
    s = s.lower()
    return s if s in STATES else "unknown"


def _role_to_wire(role: str, version: str) -> str:
    if version == SPEC_VERSION:
        return "ROLE_AGENT" if role == "agent" else "ROLE_USER"
    return role


def _role_from_wire(raw: Any) -> str:
    s = str(raw or "").lower()
    return "agent" if s in ("agent", "role_agent") else "user"


# ---------------- Part / Message ----------------
def parse_part(p: Any) -> dict[str, Any] | None:
    """1.0({"text"}) / 0.3({"kind":"text"}) / 旧草案({"type":"text"}) のどれでも内部形にする。"""
    if not isinstance(p, dict):
        return None
    if isinstance(p.get("text"), str):
        return {"text": p["text"]}
    if "data" in p:
        return {"data": p["data"]}
    return None  # file/raw/url は未対応(defaultInputModes に出していない)


def parse_message(m: Any) -> dict[str, Any] | None:
    if not isinstance(m, dict):
        return None
    parts = [x for x in (parse_part(p) for p in (m.get("parts") or [])) if x is not None]
    out: dict[str, Any] = {
        "messageId": str(m.get("messageId") or "")[:100],
        "role": _role_from_wire(m.get("role")),
        "parts": parts,
    }
    for k in ("contextId", "taskId"):
        if m.get(k):
            out[k] = str(m[k])[:100]
    if isinstance(m.get("metadata"), dict):
        out["metadata"] = m["metadata"]
    return out


def message_text(m: dict[str, Any] | None) -> str:
    if not isinstance(m, dict):
        return ""
    texts = [p["text"].strip() for p in (m.get("parts") or [])
             if isinstance(p, dict) and isinstance(p.get("text"), str)]
    return "\n".join(t for t in texts if t).strip()


def _part_to_wire(p: dict[str, Any], version: str) -> dict[str, Any]:
    if version == SPEC_VERSION:
        return dict(p)
    kind = "text" if "text" in p else "data"
    return {"kind": kind, **p}


def message_to_wire(m: dict[str, Any] | None, version: str) -> dict[str, Any] | None:
    if m is None:
        return None
    out: dict[str, Any] = {
        "messageId": m.get("messageId") or "",
        "role": _role_to_wire(m.get("role", "agent"), version),
        "parts": [_part_to_wire(p, version) for p in m.get("parts") or []],
    }
    for k in ("contextId", "taskId", "metadata"):
        if m.get(k):
            out[k] = m[k]
    if version == LEGACY_VERSION:
        out = {"kind": "message", **out}
    return out


# ---------------- Task ----------------
def task_to_wire(task: Any, version: str, *, history_length: int | None = None) -> dict[str, Any]:
    """A2ATask(a2a.py)を版ごとの Task 表現にする。"""
    history = list(task.history)
    if history_length is not None:
        history = history[-history_length:] if history_length > 0 else []
    out: dict[str, Any] = {
        "id": task.id,
        "contextId": task.context_id,
        "status": {
            "state": state_to_wire(task.state, version),
            "message": message_to_wire(task.message, version),
            "timestamp": iso_ts(task.updated_at),
        },
        "artifacts": [
            {
                "artifactId": a["artifactId"],
                "name": a.get("name", ""),
                "parts": [_part_to_wire(p, version) for p in a.get("parts") or []],
            }
            for a in task.artifacts
        ],
        "history": [message_to_wire(h, version) for h in history],
        "metadata": task.metadata,
    }
    if out["status"]["message"] is None:
        del out["status"]["message"]
    if version == LEGACY_VERSION:
        out = {"kind": "task", **out}
    return out


def send_result(task_wire: dict[str, Any], version: str) -> dict[str, Any]:
    """SendMessage の result。1.0 は {"task": Task}、0.3 は Task そのもの。"""
    return {"task": task_wire} if version == SPEC_VERSION else task_wire


def unwrap_send_result(result: Any) -> dict[str, Any]:
    """クライアント側: どの版の応答でも Task(または Message)を取り出す。"""
    if not isinstance(result, dict):
        return {}
    if isinstance(result.get("task"), dict):
        return result["task"]
    if isinstance(result.get("message"), dict):
        # Task を作らず Message だけ返す Agent もある(状態は完了扱い)
        return {"status": {"state": "completed", "message": result["message"]}}
    return result


# ---------------- エラー ----------------
def rpc_ok(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def rpc_err(req_id: Any, code: int, message: str, version: str = SPEC_VERSION,
            info: dict[str, str] | None = None) -> dict[str, Any]:
    """1.0 は data に google.rpc.ErrorInfo の配列を入れる(仕様 9.5)。0.3 は素の object。"""
    err: dict[str, Any] = {"code": code, "message": message}
    if version == SPEC_VERSION:
        err["data"] = [{
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": _REASONS.get(code, "ERROR"),
            "domain": "a2a-protocol.org",
            "metadata": {k: str(v) for k, v in (info or {}).items()},
        }]
    elif info:
        err["data"] = dict(info)
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


# ---------------- Agent Card ----------------
def build_agent_card(*, name: str, description: str, base_url: str, provider_org: str,
                     provider_url: str, skills: list[dict[str, Any]], agent_version: str) -> dict[str, Any]:
    """1.0 の AgentCard。0.3 クライアントが接続先を見つけられるよう、衝突しない 0.3 の項目も併記する。"""
    rpc_url = f"{base_url}{RPC_PATH}"
    return {
        "name": name,
        "description": description,
        "version": agent_version,
        "supportedInterfaces": [
            {"url": rpc_url, "protocolBinding": "JSONRPC", "protocolVersion": SPEC_VERSION},
            {"url": rpc_url, "protocolBinding": "JSONRPC", "protocolVersion": LEGACY_VERSION},
        ],
        "provider": {"organization": provider_org, "url": provider_url},
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
            "extensions": [{
                "uri": DELEGATION_EXT_URI,
                "description": "Multi-hop delegation path (params.metadata.a2a_chain). "
                               "Relayed requests are evaluated with attenuated roles.",
                "required": False,
            }],
        },
        "securitySchemes": {
            "bearer": {"httpAuthSecurityScheme": {
                "scheme": "Bearer",
                "description": "Per-peer API key issued out of band (Authorization: Bearer <key>)",
            }},
        },
        "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [
            {"id": s["id"], "name": s["name"], "description": s.get("description", ""),
             "tags": list(s.get("tags") or []), **({"examples": s["examples"]} if s.get("examples") else {})}
            for s in skills
        ],
        # ---- 0.3 互換(1.0 クライアントは未知項目として無視する。仕様 5.7) ----
        "protocolVersion": "0.3.0",
        "url": rpc_url,
        "preferredTransport": "JSONRPC",
    }


def pick_interface(card: dict[str, Any]) -> dict[str, Any] | None:
    """相手の AgentCard から、こちらが話せる JSON-RPC インタフェースを選ぶ(1.0 優先)。"""
    ifaces = [i for i in (card.get("supportedInterfaces") or []) if isinstance(i, dict)]
    for want in SUPPORTED_VERSIONS:
        for i in ifaces:
            if i.get("protocolBinding") == "JSONRPC" and str(i.get("protocolVersion")) == want:
                return i
    if card.get("url") and str(card.get("protocolVersion", "")).startswith("0.3"):
        return {"url": card["url"], "protocolBinding": "JSONRPC", "protocolVersion": LEGACY_VERSION}
    return None
