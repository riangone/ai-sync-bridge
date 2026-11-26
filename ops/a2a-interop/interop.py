"""公式 a2a-sdk クライアントで AI-Sync Bridge(CRM)に接続する相互接続テスト。"""
import asyncio, os, sys, uuid
import httpx
from a2a.client import ClientConfig, create_client
from a2a.types import Message, Part, Role, SendMessageRequest, GetTaskRequest, ListTasksRequest, CancelTaskRequest

URL, KEY = sys.argv[1], os.environ["KEY"]

async def main():
    hx = httpx.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}, timeout=60)
    client = await create_client(URL, client_config=ClientConfig(streaming=False, httpx_client=hx))
    print("CARD: resolved via", URL + "/.well-known/agent-card.json")
    msg = Message(message_id=uuid.uuid4().hex, role=Role.ROLE_USER, parts=[Part(text="山田商事 ORD1015 クレーム")])
    task_id = None
    async for ev in client.send_message(SendMessageRequest(message=msg)):
        kind = ev.WhichOneof("payload") if hasattr(ev, "WhichOneof") else type(ev).__name__
        print("EVENT:", kind)
        t = getattr(ev, "task", None)
        if t is not None and t.id:
            task_id = t.id
            print("  state:", t.status.state,
                  "| text:", (t.status.message.parts[0].text if t.status.message.parts else "")[:80].replace("\n", " "))
    t = await client.get_task(GetTaskRequest(id=task_id, history_length=1))
    print("GET:", t.id == task_id, t.status.state, "history", len(t.history))
    lt = await client.list_tasks(ListTasksRequest())
    print("LIST:", len(lt.tasks), "tasks")
    try:
        await client.cancel_task(CancelTaskRequest(id=task_id))
        raise SystemExit("CANCEL: completed task must not be cancelable")
    except Exception as e:
        print("CANCEL(completed) ->", type(e).__name__, str(e)[:100])
    await hx.aclose()

asyncio.run(main())
