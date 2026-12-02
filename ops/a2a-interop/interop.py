"""公式 a2a-sdk クライアント → AI-Sync Bridge の相互接続テスト。失敗すると終了コード 1。

  KEY=<bearer> python interop.py BRIDGE_URL
"""
import asyncio
import os
import sys
import uuid

import httpx
from a2a.client import ClientConfig, create_client
from a2a.types import (CancelTaskRequest, GetTaskRequest, ListTasksRequest, Message, Part, Role,
                       SendMessageRequest, TaskState)

URL, KEY = sys.argv[1], os.environ["KEY"]
TERMINAL = {TaskState.TASK_STATE_COMPLETED, TaskState.TASK_STATE_INPUT_REQUIRED}


def check(cond: bool, label: str) -> None:
    print(("OK   " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


def _msg(text: str) -> SendMessageRequest:
    return SendMessageRequest(message=Message(message_id=uuid.uuid4().hex, role=Role.ROLE_USER,
                                              parts=[Part(text=text)]))


async def send(client, text: str) -> tuple[list[str], object]:
    kinds, task = [], None
    async for ev in client.send_message(_msg(text)):
        kinds.append(ev.WhichOneof("payload") if hasattr(ev, "WhichOneof") else type(ev).__name__)
        t = getattr(ev, "task", None)
        if t is not None and t.id:
            task = t
    return kinds, task


async def main() -> None:
    hx = httpx.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}, timeout=60)

    # 1) 同期(SendMessage)
    client = await create_client(URL, client_config=ClientConfig(streaming=False, httpx_client=hx))
    _, task = await send(client, "山田商事 ORD1015 クレーム")
    check(task is not None and task.status.state in TERMINAL, f"SendMessage -> {task and task.status.state}")
    text = task.status.message.parts[0].text if task.status.message.parts else ""
    check("ORD1015" in text or bool(task.artifacts), "SendMessage: 回答または成果物がある")

    t = await client.get_task(GetTaskRequest(id=task.id, history_length=1))
    check(t.id == task.id and t.status.state == task.status.state, "GetTask: 同じタスクを返す")
    lt = await client.list_tasks(ListTasksRequest())
    check(any(x.id == task.id for x in lt.tasks), f"ListTasks: {len(lt.tasks)} 件に含まれる")
    try:
        await client.cancel_task(CancelTaskRequest(id=task.id))
        check(False, "CancelTask(完了済み)はエラーになる")
    except Exception as e:  # noqa: BLE001
        check("cancel" in str(e).lower() or "Task" in type(e).__name__ or "Error" in type(e).__name__,
              f"CancelTask(完了済み) -> {type(e).__name__}")

    # 2) ストリーミング(SendStreamingMessage / SSE)
    sclient = await create_client(URL, client_config=ClientConfig(streaming=True, httpx_client=hx))
    kinds, task = await send(sclient, "山田商事 ORD1015 クレーム")
    check(len(kinds) >= 2, f"SendStreamingMessage: 複数イベントを受信 {kinds}")
    final = await sclient.get_task(GetTaskRequest(id=task.id)) if task else None
    check(final is not None and final.status.state in TERMINAL, f"SendStreamingMessage: 終端状態 {final and final.status.state}")

    # 3) 認証なしは拒否
    anon = httpx.AsyncClient(timeout=30)
    aclient = await create_client(URL, client_config=ClientConfig(streaming=False, httpx_client=anon))
    try:
        await send(aclient, "x")
        check(False, "認証なしの SendMessage は拒否される")
    except Exception as e:  # noqa: BLE001
        check(True, f"認証なしの SendMessage は拒否される ({type(e).__name__})")
    await anon.aclose()
    await hx.aclose()


asyncio.run(main())
