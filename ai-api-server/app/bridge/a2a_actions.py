"""
A2A の「受け身でない」連携: 相手 Agent からの書き込み提案(Governed Action)を、人の承認を経て実行する。

照会だけの連携では「遅延を見つけた → CRM にクレーム起票 → 物流に再手配」まで進めない。
一方で Agent に書き込みを任せきりにはできない。ここでは書き込みを次の形に限定する:

  1. 宣言した操作だけ: bridge.yaml の a2a.actions に、操作 ID・入力の型(正規表現・列挙・長さ)・
     書き込み先(コネクタ)・固定値・承認要否・取り消し可能時間を書く。任意の SQL や列は書けない。
  2. 許可した相手だけ: peers[].allowed_actions に載っている Peer の「直接の」依頼だけ(中継された
     書き込みは受けない。権限の又貸しになるため)。
  3. 人の承認: 承認が要る操作は Task を TASK_STATE_AUTH_REQUIRED で止め、受信側の担当者
     (approver_roles を持つ人)が内容(変更前後の差分)を見て承認/却下する。提案した Agent 側の
     利用者は承認できない(職務の分離)。
  4. 取り消し: 実行時に変更前の値を保存し、undo_window_sec 以内なら元に戻せる。その後に旧システム
     側で同じ行が変わっていたら戻さない(上書き事故の防止)。
  5. 全段階を監査ログに残し、提案元へは Push 通知(または GetTask)で結果を返す。

旧システムのコードは変えない。書き込みはコネクタ(ここでは旧システムの SQLite に対する
sqlite_json: 1行 = id + JSON の表)が受け持つ。実運用では旧システムの API・RPA・DB リンクに差し替える。
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any

_CTRL = re.compile(r"[\x00-\x1f\x7f<>]")


class ActionError(Exception):
    def __init__(self, reason: str, *, code: str = "invalid"):
        super().__init__(reason)
        self.reason = reason
        self.code = code


@dataclass
class ParamSpec:
    name: str
    required: bool = False
    pattern: str = ""
    enum: tuple[str, ...] = ()
    max_len: int = 200
    label: str = ""

    def clean(self, raw: Any) -> str | None:
        if raw is None or raw == "":
            if self.required:
                raise ActionError(f"{self.name} is required")
            return None
        v = _CTRL.sub(" ", str(raw)).strip()[: self.max_len]
        if self.enum and v not in self.enum:
            raise ActionError(f"{self.name} must be one of {list(self.enum)}")
        if self.pattern and not re.fullmatch(self.pattern, v):
            raise ActionError(f"{self.name} has invalid format")
        return v


@dataclass
class ActionSpec:
    id: str
    name: str
    description: str
    connector: dict[str, Any]
    params: dict[str, ParamSpec]
    fixed: dict[str, Any] = field(default_factory=dict)
    approval_required: bool = True
    approver_roles: tuple[str, ...] = ()
    undo_window_sec: int = 1800

    @classmethod
    def from_cfg(cls, c: dict[str, Any]) -> "ActionSpec":
        params = {}
        for name, p in (c.get("params") or {}).items():
            p = p or {}
            params[name] = ParamSpec(
                name=name, required=bool(p.get("required")), pattern=str(p.get("pattern") or ""),
                enum=tuple(str(x) for x in (p.get("enum") or ())), max_len=int(p.get("max_len") or 200),
                label=str(p.get("label") or name),
            )
        appr = c.get("approval") or {}
        return cls(
            id=str(c["id"]), name=str(c.get("name") or c["id"]), description=str(c.get("description") or ""),
            connector=dict(c.get("connector") or {}), params=params, fixed=dict(c.get("fixed") or {}),
            approval_required=bool(appr.get("required", True)),
            approver_roles=tuple(str(r) for r in (appr.get("approver_roles") or ())),
            undo_window_sec=int(c.get("undo_window_sec") or 1800),
        )

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "params": {k: {"required": p.required, "enum": list(p.enum) or None, "label": p.label,
                           "max_len": p.max_len} for k, p in self.params.items()},
            "approval_required": self.approval_required, "approver_roles": list(self.approver_roles),
            "undo_window_sec": self.undo_window_sec,
        }


@dataclass
class ActionRequest:
    id: str
    task_id: str
    action: str
    action_name: str
    peer: str | None
    path: list[str]
    params: dict[str, Any]
    status: str = "pending"  # pending | executed | rejected | canceled | undone | failed
    on_behalf_of: str | None = None
    trace_id: str | None = None
    preview: dict[str, Any] = field(default_factory=dict)
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    target_id: str | None = None
    decided_by: str | None = None
    decided_at: float | None = None
    undone_by: str | None = None
    undo_until: float | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ActionRequest":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    def public(self) -> dict[str, Any]:
        now = time.time()
        return {
            "id": self.id, "task_id": self.task_id, "action": self.action, "action_name": self.action_name,
            "peer": self.peer, "path": self.path, "params": self.params, "status": self.status,
            "on_behalf_of": self.on_behalf_of, "trace_id": self.trace_id, "preview": self.preview,
            "target_id": self.target_id, "decided_by": self.decided_by,
            "decided_at": self.decided_at, "error": self.error, "created_at": self.created_at,
            "undo_available": self.status == "executed" and bool(self.undo_until and self.undo_until > now),
            "undo_expires_in": max(0, int(self.undo_until - now)) if self.undo_until else None,
        }


# ---------------- コネクタ ----------------
class SqliteJsonWriter:
    """旧システムの「id + JSON 本文」の表へ書く。入れられる列は宣言した params と fixed だけ。"""

    def __init__(self, cfg: dict[str, Any]):
        self.db = str(cfg["db"])
        self.table = str(cfg["table"])
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,40}", self.table):
            raise ValueError("invalid table name")
        self.mode = str(cfg.get("mode") or "insert")
        self.key_param = str(cfg.get("key_param") or "")
        self.id_prefix = str(cfg.get("id_prefix") or "A2A-")
        self.lookups: dict[str, dict[str, str]] = dict(cfg.get("lookups") or {})
        self.stamp = dict(cfg.get("stamp") or {})  # {"CreatedAt": "date"} のような自動値
        self._lock = threading.Lock()

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db, timeout=5)
        return c

    def _row(self, c: sqlite3.Connection, table: str, rid: str) -> dict[str, Any] | None:
        r = c.execute(f"SELECT value FROM {table} WHERE id=?", (rid,)).fetchone()
        return json.loads(r[0]) if r else None

    def _lookup(self, c: sqlite3.Connection, values: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for field_name, lk in self.lookups.items():
            table, match, src = lk.get("table", ""), lk.get("match", ""), lk.get("field", field_name)
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,40}", table) or match not in values:
                continue
            for (v,) in c.execute(f"SELECT value FROM {table}").fetchall():
                row = json.loads(v)
                if str(row.get(match)) == str(values[match]):
                    out[field_name] = row.get(src)
                    break
        return out

    def _stamp(self) -> dict[str, Any]:
        out = {}
        for k, kind in self.stamp.items():
            out[k] = time.strftime("%Y-%m-%d") if kind == "date" else time.strftime("%Y-%m-%d %H:%M")
        return out

    def preview(self, params: dict[str, Any], fixed: dict[str, Any]) -> dict[str, Any]:
        c = self._conn()
        try:
            if self.mode == "insert":
                row = {**params, **fixed, **self._lookup(c, params), **self._stamp()}
                return {"mode": "insert", "table": self.table, "before": None, "after": row}
            rid = str(params.get(self.key_param) or "")
            cur = self._row(c, self.table, rid)
            if cur is None:
                raise ActionError(f"target {rid} not found", code="not_found")
            changes = {k: v for k, v in {**params, **fixed, **self._stamp()}.items() if k != self.key_param}
            return {"mode": "update", "table": self.table, "target_id": rid,
                    "before": {k: cur.get(k) for k in changes}, "after": changes}
        finally:
            c.close()

    def execute(self, params: dict[str, Any], fixed: dict[str, Any]) -> tuple[str, dict | None, dict]:
        """(対象ID, 変更前の行 or None, 変更後の行) を返す。"""
        with self._lock:
            c = self._conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                if self.mode == "insert":
                    rid = f"{self.id_prefix}{time.strftime('%Y%m%d')}-{secrets.token_hex(2).upper()}"
                    row = {"Id": rid, **params, **fixed, **self._lookup(c, params), **self._stamp()}
                    c.execute(f"INSERT INTO {self.table} (id, value) VALUES (?, ?)",
                              (rid, json.dumps(row, ensure_ascii=False)))
                    c.commit()
                    return rid, None, row
                rid = str(params.get(self.key_param) or "")
                cur = self._row(c, self.table, rid)
                if cur is None:
                    raise ActionError(f"target {rid} not found", code="not_found")
                new = {**cur, **{k: v for k, v in {**params, **fixed, **self._stamp()}.items() if k != self.key_param}}
                c.execute(f"UPDATE {self.table} SET value=? WHERE id=?", (json.dumps(new, ensure_ascii=False), rid))
                c.commit()
                return rid, cur, new
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()

    def undo(self, rid: str, before: dict | None, after: dict) -> None:
        with self._lock:
            c = self._conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                cur = self._row(c, self.table, rid)
                if cur != after:
                    # 実行後に旧システム側で同じ行が変わった。戻すと人の変更を消すので止める
                    raise ActionError("target was modified after execution; undo refused", code="conflict")
                if before is None:
                    c.execute(f"DELETE FROM {self.table} WHERE id=?", (rid,))
                else:
                    c.execute(f"UPDATE {self.table} SET value=? WHERE id=?", (json.dumps(before, ensure_ascii=False), rid))
                c.commit()
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()


def build_writer(cfg: dict[str, Any]) -> SqliteJsonWriter:
    t = cfg.get("type", "sqlite_json")
    if t != "sqlite_json":
        raise ValueError(f"unsupported action connector: {t}")
    return SqliteJsonWriter(cfg)


class ActionRegistry:
    def __init__(self, cfgs: list[dict[str, Any]] | None):
        self.specs: dict[str, ActionSpec] = {}
        self.writers: dict[str, SqliteJsonWriter] = {}
        for c in cfgs or []:
            if not c.get("id") or not c.get("connector"):
                continue
            spec = ActionSpec.from_cfg(c)
            self.specs[spec.id] = spec
            self.writers[spec.id] = build_writer(spec.connector)

    def validate(self, action_id: str, raw: Any) -> tuple[ActionSpec, dict[str, Any]]:
        spec = self.specs.get(action_id)
        if spec is None:
            raise ActionError(f"unknown action: {action_id}", code="unknown_action")
        if not isinstance(raw, dict):
            raise ActionError("params must be an object")
        unknown = set(raw) - set(spec.params)
        if unknown:
            raise ActionError(f"unexpected params: {sorted(unknown)}")
        clean: dict[str, Any] = {}
        for name, p in spec.params.items():
            v = p.clean(raw.get(name))
            if v is not None:
                clean[name] = v
        return spec, clean


def find_action_part(message: dict[str, Any]) -> dict[str, Any] | None:
    for p in message.get("parts") or []:
        d = p.get("data") if isinstance(p, dict) else None
        if isinstance(d, dict) and isinstance(d.get("action"), str):
            return d
    return None
