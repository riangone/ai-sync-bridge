"""Bridge(こちらのクライアント実装)→ 公式 a2a-sdk サーバ への委譲を確認する。アプリ本体の venv で動かす。

  python reverse.py SDK_PEER_URL STORE_DIR
SendMessage(同期)と SendStreamingMessage(SSE)の両方で委譲し、応答を Bridge が正しく解釈できることを見る。
"""
import asyncio
import sys
import tempfile

from fixture_bridge import build

URL, STORE = sys.argv[1], sys.argv[2]


def check(cond: bool, label: str) -> None:
    print(("OK   " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


async def main() -> None:
    _, rt = build(0, tempfile.mkdtemp(dir=STORE), URL)
    a2a = rt.a2a

    card = await a2a.discover_peer("sdk")
    check(card.get("name") == "Official SDK Echo Agent", "discover: SDK の Agent Card を取得")

    res = await a2a._delegate_safe("sdk", "ORD1015 の在庫は?", session_id="s1", metadata={"trace": "x"})
    check(res["status"] == "completed", f"SendMessage: completed ({res.get('status')} {res.get('error', '')})")
    check("SDK-ECHO: ORD1015 の在庫は?" in (res.get("answer") or ""), "SendMessage: 回答本文を取り出せる")
    check(bool(res.get("task_id")), "SendMessage: taskId を受け取る")

    events: list[dict] = []
    res = await a2a._delegate_safe("sdk", "ストリーミング確認", session_id="s2", on_event=events.append)
    check(res["status"] == "completed", f"SendStreamingMessage: completed ({res.get('status')} {res.get('error', '')})")
    check("SDK-ECHO: ストリーミング確認" in (res.get("answer") or ""), "SendStreamingMessage: 回答本文を組み立てられる")
    states = [e.get("state") for e in events if e.get("type") == "state"]
    check("working" in states, f"SendStreamingMessage: 途中状態を受け取る {states}")

    bad = rt.a2a.peers["sdk"]
    bad.api_key = "wrong-key"
    a2a.token_client.invalidate("sdk")
    res = await a2a._delegate_safe("sdk", "x", session_id="s3")
    check(res["status"] == "error" and "401" in res.get("error", ""), "誤ったキーは 401 として扱う")


asyncio.run(main())
