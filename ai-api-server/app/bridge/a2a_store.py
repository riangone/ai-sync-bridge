"""
A2A の運行状態を Bridge の SQLite(BridgeStore と同じファイル)に永続化する。

以前はタスク・招待・Peer 状態がプロセス内の dict だけにあり、再起動で消え、複数プロセスでは
食い違っていた。ここでは「DB が正、プロセス内はキャッシュ」とし、読むたびに DB から最新を取る。

  a2a_tasks        : A2A タスク(版に依らない内部形を JSON で)
  a2a_invitations  : 受け取った招待
  a2a_peer_state   : Peer の連携状態・発行中の招待コード・ガバナンスで承認された方針の上書き
  a2a_push_configs : タスクごとの Push 通知先(呼び出し元 Peer のもの)
  a2a_outbound     : こちらから送った依頼(書き込み提案など)の追跡。Push で状態が更新される
  a2a_actions      : 受けた書き込み提案と承認・実行・取り消しの記録(取り消し用の変更前の値を含む)
  a2a_policy_changes: ガバナンス方針の変更申請(申請者と承認者を分ける四つの目の原則)
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Generic, Iterator, TypeVar

from app.bridge.store import BridgeStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS a2a_tasks (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, context_id TEXT NOT NULL,
    state TEXT NOT NULL, body TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_a2a_tasks_owner ON a2a_tasks(owner, updated_at);
CREATE TABLE IF NOT EXISTS a2a_invitations (
    code TEXT PRIMARY KEY, body TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS a2a_peer_state (
    peer TEXT PRIMARY KEY, status TEXT NOT NULL, invite_code TEXT NOT NULL DEFAULT '',
    policy TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS a2a_push_configs (
    task_id TEXT PRIMARY KEY, peer TEXT NOT NULL, body TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS a2a_outbound (
    id TEXT PRIMARY KEY, peer TEXT NOT NULL, task_id TEXT, body TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_a2a_outbound_task ON a2a_outbound(peer, task_id);
CREATE TABLE IF NOT EXISTS a2a_actions (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS a2a_policy_changes (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL, updated_at REAL NOT NULL
);
"""

T = TypeVar("T")
_PK = {"a2a_invitations": "code", "a2a_push_configs": "task_id"}


def _pk(table: str) -> str:
    return _PK.get(table, "id")


class A2AStore:
    def __init__(self, store: BridgeStore):
        self.store = store
        with store.lock:
            store.conn.executescript(_SCHEMA)

    # ---- 汎用: JSON 本文の行 ----
    def put(self, table: str, key: str, body: dict[str, Any], **cols: Any) -> None:
        names = [_pk(table), *cols.keys(), "body", "updated_at"]
        vals = [key, *cols.values(), json.dumps(body, ensure_ascii=False, sort_keys=True), time.time()]
        sql = f"INSERT OR REPLACE INTO {table} ({','.join(names)}) VALUES ({','.join('?' * len(names))})"
        with self.store.lock:
            self.store.conn.execute(sql, vals)

    def get(self, table: str, key: str) -> dict[str, Any] | None:
        pk = _pk(table)
        with self.store.lock:
            row = self.store.conn.execute(f"SELECT body FROM {table} WHERE {pk}=?", (key,)).fetchone()
        return json.loads(row["body"]) if row else None

    def delete(self, table: str, key: str) -> None:
        pk = _pk(table)
        with self.store.lock:
            self.store.conn.execute(f"DELETE FROM {table} WHERE {pk}=?", (key,))

    def select(self, table: str, where: str = "", args: tuple = (), order: str = "updated_at DESC",
               limit: int = 500) -> list[dict[str, Any]]:
        sql = f"SELECT body FROM {table}" + (f" WHERE {where}" if where else "") + f" ORDER BY {order} LIMIT ?"
        with self.store.lock:
            rows = self.store.conn.execute(sql, (*args, limit)).fetchall()
        return [json.loads(r["body"]) for r in rows]

    def count(self, table: str) -> int:
        with self.store.lock:
            return int(self.store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def clear(self, table: str) -> None:
        with self.store.lock:
            self.store.conn.execute(f"DELETE FROM {table}")

    def prune(self, table: str, keep: int) -> None:
        """新しい順に keep 件だけ残す(タスク・招待の溜め込み防止)。"""
        pk = _pk(table)
        with self.store.lock:
            self.store.conn.execute(
                f"DELETE FROM {table} WHERE {pk} NOT IN (SELECT {pk} FROM {table} ORDER BY updated_at DESC LIMIT ?)",
                (keep,),
            )

    # ---- Peer 状態 ----
    def load_peer_states(self) -> dict[str, dict[str, Any]]:
        with self.store.lock:
            rows = self.store.conn.execute("SELECT peer, status, invite_code, policy FROM a2a_peer_state").fetchall()
        return {r["peer"]: {"status": r["status"], "invite_code": r["invite_code"],
                            "policy": json.loads(r["policy"] or "{}")} for r in rows}

    def save_peer_state(self, peer: str, status: str, invite_code: str, policy: dict[str, Any]) -> None:
        with self.store.lock:
            self.store.conn.execute(
                "INSERT OR REPLACE INTO a2a_peer_state (peer, status, invite_code, policy, updated_at) VALUES (?,?,?,?,?)",
                (peer, status, invite_code, json.dumps(policy, ensure_ascii=False, sort_keys=True), time.time()),
            )

    def clear_peer_states(self) -> None:
        self.clear("a2a_peer_state")


class PersistentMap(Generic[T]):
    """DB を正とする dict 風の入れ物。同じキーの Python オブジェクトは使い回し、読むたびに DB の値で更新する
    (呼び出し側が持っている参照も最新になる。他プロセスの更新も見える)。"""

    def __init__(self, store: A2AStore, table: str, *, to_dict: Callable[[T], dict[str, Any]],
                 from_dict: Callable[[dict[str, Any]], T], cols: Callable[[T], dict[str, Any]] | None = None):
        self._s = store
        self._table = table
        self._to = to_dict
        self._from = from_dict
        self._cols = cols or (lambda _o: {})
        self._cache: dict[str, T] = {}

    def _adopt(self, key: str, body: dict[str, Any]) -> T:
        fresh = self._from(body)
        cur = self._cache.get(key)
        if cur is None:
            self._cache[key] = fresh
            return fresh
        cur.__dict__.update(fresh.__dict__)
        return cur

    def get(self, key: str, default: T | None = None) -> T | None:
        body = self._s.get(self._table, str(key))
        if body is None:
            self._cache.pop(str(key), None)
            return default
        return self._adopt(str(key), body)

    def __getitem__(self, key: str) -> T:
        obj = self.get(key)
        if obj is None:
            raise KeyError(key)
        return obj

    def __contains__(self, key: object) -> bool:
        return self._s.get(self._table, str(key)) is not None

    def __setitem__(self, key: str, obj: T) -> None:
        self._cache[str(key)] = obj
        self.save(key, obj)

    def save(self, key: str, obj: T) -> None:
        self._s.put(self._table, str(key), self._to(obj), **self._cols(obj))

    def pop(self, key: str, default: T | None = None) -> T | None:
        obj = self.get(key, default)
        self._s.delete(self._table, str(key))
        self._cache.pop(str(key), None)
        return obj

    def values(self, where: str = "", args: tuple = (), limit: int = 500) -> list[T]:
        out = []
        for body in self._s.select(self._table, where, args, limit=limit):
            key = body.get("id") or body.get("invite_code") or body.get("task_id")
            out.append(self._adopt(str(key), body) if key else self._from(body))
        return out

    def items(self) -> Iterator[tuple[str, T]]:
        for v in self.values():
            yield (getattr(v, "id", None) or getattr(v, "invite_code", "")), v

    def __len__(self) -> int:
        return self._s.count(self._table)

    def clear(self) -> None:
        self._s.clear(self._table)
        self._cache.clear()

    def prune(self, keep: int) -> None:
        self._s.prune(self._table, keep)
