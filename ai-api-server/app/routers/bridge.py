"""
/api/bridge — Legacy-to-AI 増分ブリッジのコアAPI(業種非依存)。

  GET  /api/bridge/whoami        呼び出し主体(Principal)の確認
  POST /api/bridge/search        権限フィルタ付き検索(全件監査)
  POST /api/bridge/ask           権限付きRAG: 閲覧可能な文書だけを根拠にAIが回答(全件監査)
  DELETE /api/bridge/ask/{sid}   会話履歴のリセット(呼び出し主体の分のみ)
  GET  /api/bridge/queries       定型クエリの一覧(定義のみ)
  POST /api/bridge/queries/{id}  定型クエリの実行(ACL は行単位で絞り込み前に適用・全件監査)
  POST /api/bridge/queries/route 質問 → 定型クエリを選んで実行(該当なしなら matched=false)
  GET  /api/bridge/status        同期状態・カーソル・件数            [bridge_admin]
  POST /api/bridge/sync          差分同期の実行                      [bridge_admin]
  GET  /api/bridge/audit         監査ログ参照                        [bridge_admin]
  GET  /api/bridge/audit/verify  ハッシュチェーン検証                [bridge_admin]
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.bridge.acl import Principal, require_admin
from app.bridge.query_catalog import QueryError
from app.bridge.runtime import BridgeRuntime
from app.deps import get_bridge
from app.public_errors import AI_RATE_LIMITED, AI_UNAVAILABLE, log_upstream
from app.services.ai_client import AIProviderError, AIRateLimitError

router = APIRouter(prefix="/api/bridge", tags=["bridge"])


def principal_dep(request: Request, bridge: BridgeRuntime = Depends(get_bridge)) -> Principal:
    return resolve_human_principal(bridge, request)


def resolve_human_principal(bridge: BridgeRuntime, request: Request) -> Principal:
    """利用者・運用者の主体を解決する。Peer Agent のキーはここでは使えない。
    Peer の入口は /a2a だけにして、遮断・未承認・回数上限・経路検査をそこで必ず通す
    (でないと遮断した相手が /api/bridge/ask で直接読めてしまう)。"""
    p = bridge.resolver.resolve(request)
    if bridge.a2a.peer_for_principal(p) is not None:
        raise HTTPException(status_code=403, detail="peer agent keys are limited to /a2a")
    return p


def authenticated_dep(p: Principal = Depends(principal_dep)) -> Principal:
    """定型クエリ用: 実行のたびに旧システムを読み取り専用で全件読むため、匿名には開けない
    (検索は同期済み索引を読むだけなので匿名でも旧システムに負荷は掛からない)。"""
    if p.user_id == "anonymous":
        raise HTTPException(status_code=401, detail="authentication required")
    return p


def admin_dep(p: Principal = Depends(principal_dep)) -> Principal:
    require_admin(p)
    return p


class BridgeSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=50)
    entities: list[str] | None = None


class BridgeAskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    session_id: str = Field(default="default", max_length=100)
    top_k: int | None = Field(default=None, ge=1, le=20)
    entities: list[str] | None = None


class QueryRunRequest(BaseModel):
    args: dict = Field(default_factory=dict)


class QueryRouteRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    use_llm: bool = True


class BridgeSyncRequest(BaseModel):
    source: str | None = None
    entity: str | None = None


@router.get("/whoami")
def whoami(p: Principal = Depends(principal_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    return {"principal": p.to_json(), "auth_mode": bridge.resolver.mode, "is_admin": p.is_admin}


@router.post("/search")
async def search(body: BridgeSearchRequest, p: Principal = Depends(principal_dep),
                 bridge: BridgeRuntime = Depends(get_bridge)):
    return await bridge.search(p, body.query, body.top_k, body.entities)


@router.post("/ask")
async def ask(body: BridgeAskRequest, p: Principal = Depends(principal_dep),
              bridge: BridgeRuntime = Depends(get_bridge)):
    return await answer_or_http_error(bridge, p, body.question, body.session_id, body.top_k, body.entities)


@router.delete("/ask/{session_id}")
def reset_ask(session_id: str, p: Principal = Depends(principal_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    bridge.reset_conversation(p, session_id)
    return {"ok": True}


async def answer_or_http_error(bridge: BridgeRuntime, p: Principal, question: str, session_id: str,
                               top_k: int | None = None, entities: list[str] | None = None) -> dict:
    if not bridge.answerer.enabled:
        raise HTTPException(status_code=503, detail="LLM が未設定のため回答生成は利用できません")
    try:
        return await bridge.ask(p, question, session_id, top_k, entities)
    except AIRateLimitError:
        raise HTTPException(status_code=429, detail=AI_RATE_LIMITED) from None
    except AIProviderError as e:
        log_upstream("bridge answer failed", e)
        raise HTTPException(status_code=502, detail=AI_UNAVAILABLE) from None


@router.get("/queries")
def list_queries(_: Principal = Depends(principal_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    return {"queries": bridge.list_queries()}


@router.post("/queries/route")
async def route_query(body: QueryRouteRequest, p: Principal = Depends(authenticated_dep),
                      bridge: BridgeRuntime = Depends(get_bridge)):
    try:
        return await bridge.ask_structured(p, body.question, use_llm=body.use_llm)
    except QueryError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.post("/queries/{query_id}")
async def run_query(query_id: str, body: QueryRunRequest | None = None, p: Principal = Depends(authenticated_dep),
                    bridge: BridgeRuntime = Depends(get_bridge)):
    try:
        return await bridge.run_query(p, query_id, (body or QueryRunRequest()).args)
    except QueryError as e:
        raise HTTPException(status_code=404 if query_id not in bridge.queries else 400, detail=str(e)) from None


@router.get("/status")
def status(_: Principal = Depends(admin_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    return bridge.status()


@router.post("/sync")
async def sync(body: BridgeSyncRequest | None = None, p: Principal = Depends(admin_dep),
               bridge: BridgeRuntime = Depends(get_bridge)):
    body = body or BridgeSyncRequest()
    try:
        return await bridge.sync(actor=p.user_id, source=body.source, entity=body.entity)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None


@router.get("/audit")
def audit(kind: str | None = Query(default=None, description="例: retrieval / sync.* "),
          limit: int = 100, since_seq: int = 0,
          _: Principal = Depends(admin_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    return {"items": bridge.audit.query(kind=kind, limit=limit, since_seq=since_seq)}


@router.get("/audit/verify")
def audit_verify(_: Principal = Depends(admin_dep), bridge: BridgeRuntime = Depends(get_bridge)):
    return bridge.audit.verify()
