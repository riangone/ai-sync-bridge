"""公式 a2a-sdk のサーバ実装で立てる「相手 Agent」。Bridge → 公式 SDK サーバ方向の相互接続確認用。

  python sdk_server.py PORT TOKEN
受け取った質問とメタデータを、状態メッセージと成果物(text + data)にして返すだけのエコー Agent。
Bearer TOKEN 以外は 401。OAuth トークン口は持たない(Bridge の auth=auto が固定キーへ戻ることも確認する)。
"""
import json
import sys

import uvicorn
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.helpers import new_task_from_user_message
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Part
from google.protobuf.json_format import MessageToDict
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

PORT, TOKEN = int(sys.argv[1]), sys.argv[2]


class EchoExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task is None:
            await event_queue.enqueue_event(new_task_from_user_message(context.message))
        up = TaskUpdater(event_queue, context.task_id, context.context_id)
        await up.start_work()
        text = context.get_user_input()
        meta = MessageToDict(context.metadata) if hasattr(context.metadata, "DESCRIPTOR") else dict(context.metadata or {})
        await up.add_artifact([Part(text=f"SDK-ECHO: {text}")], name="answer")
        await up.complete(up.new_agent_message([Part(text=f"SDK-ECHO: {text} | meta={json.dumps(meta, ensure_ascii=False, sort_keys=True)}")]))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError


card = AgentCard(
    name="Official SDK Echo Agent",
    description="a2a-sdk reference server used for interop testing",
    version="1.0.0",
    supported_interfaces=[AgentInterface(url=f"http://127.0.0.1:{PORT}/a2a", protocol_binding="JSONRPC",
                                         protocol_version="1.0")],
    capabilities=AgentCapabilities(streaming=True),
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    skills=[AgentSkill(id="echo", name="echo", description="echo", tags=["test"])],
)
handler = DefaultRequestHandler(agent_executor=EchoExecutor(), task_store=InMemoryTaskStore(), agent_card=card)


class Bearer(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.url.path == "/a2a" and request.headers.get("authorization") != f"Bearer {TOKEN}":
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


app = Starlette(routes=[*create_agent_card_routes(card), *create_jsonrpc_routes(handler, "/a2a")],
                middleware=[Middleware(Bearer)])


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
