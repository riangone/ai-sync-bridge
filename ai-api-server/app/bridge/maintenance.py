"""
運用ジョブ: SQLite の定期バックアップ(復元検証つき)と監査チェーンの定期検証。

profile:
  ops:
    backup:
      dir: /var/backups/aisb          # 未指定ならバックアップしない(AISB_BACKUP_DIR でも可)
      interval_sec: 86400
      keep: 14                         # 世代数(古いものから削除)
    audit_verify:
      interval_sec: 3600               # 0 で無効。前回検証の続き(差分)だけを検証する
      full_every_sec: 86400            # この間隔で先頭から全件を検証する(過去行の改ざん検出)

バックアップ = 稼働中 DB と同じ内容を SQLite オンラインバックアップ API で複製(WAL 中でも整合)
→ 複製を PRAGMA integrity_check と監査チェーン検証に通す(=「戻せること」を毎回確かめる)
→ gzip + sha256 を書いて原子的に置く。検証に失敗した複製は置かずに失敗として記録する。
対象は bridge store(文書索引・監査・A2A の同伴/タスク/承認・巡回草稿)。

多ワーカー/多プロセス: 実行は DB 上のリース(ops_leases)を取れた 1 つだけ。結果は ops_state に書くので、
どのワーカーの /metrics からも同じ値が見える。

CLI(停止中の復元手順は docs/FDE_DEPLOYMENT_GUIDE.md):
  python -m app.bridge.maintenance backup  --db data/bridge_x.db --dir /var/backups/aisb
  python -m app.bridge.maintenance verify  --db data/bridge_x.db [--full]
  python -m app.bridge.maintenance restore-check <backup.db.gz>
  python -m app.bridge.maintenance restore <backup.db.gz> --to <新しいパス>   # 既存ファイルは上書きしない
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from app.bridge.audit import GENESIS, verify_chain
from app.observability import current_trace

log = logging.getLogger("aisb.maintenance")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_leases (
    job TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL, last_run_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ops_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
_STAMP_RE = re.compile(r"-(\d{8}T\d{6}Z)\.db\.gz$")


def db_path_of(conn: sqlite3.Connection) -> str:
    for _, name, path in conn.execute("PRAGMA database_list"):
        if name == "main":
            return path
    return ""


# ------------------------------------------------------------------ pure helpers (CLI と共用)
def check_copy(path: str) -> dict[str, Any]:
    """非圧縮の SQLite 複製を検証する: integrity_check・監査チェーン・主要表の行数。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        counts = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
        chain = verify_chain(conn) if "audit" in tables else {"ok": True, "checked": 0, "head": GENESIS, "head_seq": 0}
    finally:
        conn.close()
    return {"ok": integ == "ok" and chain["ok"], "integrity": integ, "audit_chain": chain, "rows": counts}


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def backup_db(src_path: str, dest_dir: str, *, keep: int = 14, now: float | None = None) -> dict[str, Any]:
    """オンラインバックアップ → 検証 → gzip。検証に失敗したら置かずに例外。"""
    if not src_path or src_path == ":memory:":
        raise ValueError("ファイルではない DB はバックアップできません")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now or time.time()))
    stem = Path(src_path).stem
    with tempfile.TemporaryDirectory(dir=dest, prefix=".tmp-") as tmp:
        raw = os.path.join(tmp, f"{stem}.db")
        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=30)
        dst = sqlite3.connect(raw)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        report = check_copy(raw)
        if not report["ok"]:
            raise RuntimeError(f"バックアップ複製の検証に失敗: integrity={report['integrity']} chain={report['audit_chain']}")
        gz_tmp = os.path.join(tmp, "out.db.gz")
        with open(raw, "rb") as fi, gzip.open(gz_tmp, "wb", compresslevel=6) as fo:
            shutil.copyfileobj(fi, fo)
        final = dest / f"{stem}-{stamp}.db.gz"
        os.chmod(gz_tmp, 0o600)
        digest = _sha256(gz_tmp)
        os.replace(gz_tmp, final)
        (dest / f"{final.name}.sha256").write_text(f"{digest}  {final.name}\n")
    pruned = prune(dest, stem, keep)
    return {"path": str(final), "size": final.stat().st_size, "sha256": digest, "rows": report["rows"],
            "audit_head": report["audit_chain"]["head"], "audit_head_seq": report["audit_chain"]["head_seq"],
            "pruned": pruned}


def prune(dest: Path, stem: str, keep: int) -> list[str]:
    files = sorted((p for p in dest.glob(f"{stem}-*.db.gz") if _STAMP_RE.search(p.name)), key=lambda p: p.name)
    removed = []
    for p in files[:-keep] if keep > 0 else []:
        p.unlink(missing_ok=True)
        Path(str(p) + ".sha256").unlink(missing_ok=True)
        removed.append(p.name)
    return removed


def restore_check(backup_gz: str) -> dict[str, Any]:
    """バックアップを一時領域に展開して検証する(稼働 DB には触れない)。sha256 も照合する。"""
    side = Path(backup_gz + ".sha256")
    sha_ok = None
    if side.exists():
        sha_ok = side.read_text().split()[0] == _sha256(backup_gz)
    with tempfile.TemporaryDirectory(prefix="aisb-restore-") as tmp:
        raw = os.path.join(tmp, "restore.db")
        with gzip.open(backup_gz, "rb") as fi, open(raw, "wb") as fo:
            shutil.copyfileobj(fi, fo)
        report = check_copy(raw)
    report["sha256_ok"] = sha_ok
    report["ok"] = report["ok"] and sha_ok is not False
    return report


def restore_to(backup_gz: str, target: str) -> dict[str, Any]:
    """検証してから target に展開する。既存ファイルは上書きしない(稼働中 DB の取り違え防止)。"""
    if os.path.exists(target):
        raise FileExistsError(f"{target} は既に存在します。停止して退避してから指定してください")
    report = restore_check(backup_gz)
    if not report["ok"]:
        raise RuntimeError(f"検証に失敗したため復元しません: {report}")
    tmp = target + ".restoring"
    with gzip.open(backup_gz, "rb") as fi, open(tmp, "wb") as fo:
        shutil.copyfileobj(fi, fo)
    os.replace(tmp, target)
    return {"restored_to": target, **report}


# ------------------------------------------------------------------ scheduled jobs
class Maintenance:
    def __init__(self, store, audit, cfg: dict | None):
        cfg = cfg or {}
        self.store, self.audit = store, audit
        b = dict(cfg.get("backup") or {})
        self.backup_dir: str | None = b.get("dir") or os.environ.get("AISB_BACKUP_DIR") or None
        self.backup_interval = float(b.get("interval_sec", 86400))
        self.backup_keep = int(b.get("keep", 14))
        v = dict(cfg.get("audit_verify") or {})
        self.verify_interval = float(v.get("interval_sec", 3600))
        self.full_every = float(v.get("full_every_sec", 86400))
        if self.backup_dir and self.backup_interval < 60:
            raise ValueError("ops.backup.interval_sec は 60 以上にしてください")
        if self.verify_interval and self.verify_interval < 10:
            raise ValueError("ops.audit_verify.interval_sec は 10 以上(0 で無効)にしてください")
        self._owner = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"
        with self.store.lock:
            self.store.conn.executescript(_SCHEMA)

    @property
    def enabled(self) -> bool:
        return bool(self.backup_dir) or self.verify_interval > 0

    # ---- state ----
    def state(self) -> dict[str, Any]:
        with self.store.lock:
            rows = self.store.conn.execute("SELECT key, value FROM ops_state").fetchall()
        return {k: json.loads(v) for k, v in rows}

    def _put(self, **kv) -> None:
        with self.store.lock:
            for k, v in kv.items():
                self.store.conn.execute(
                    "INSERT INTO ops_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, json.dumps(v, ensure_ascii=False)))

    def _bump(self, key: str) -> None:
        self._put(**{key: int(self.state().get(key) or 0) + 1})

    # ---- lease(a2a_patrol と同じ方式)----
    def _acquire(self, job: str, interval: float) -> bool:
        now = time.time()
        lease_until = now + max(60.0, min(interval / 2, 3600.0))
        with self.store.lock:
            self.store.conn.execute(
                "INSERT OR IGNORE INTO ops_leases (job, owner, expires_at, last_run_at) VALUES (?, '', 0, 0)", (job,))
            cur = self.store.conn.execute(
                "UPDATE ops_leases SET owner=?, expires_at=?, last_run_at=? "
                "WHERE job=? AND expires_at < ? AND last_run_at <= ?",
                (self._owner, lease_until, now, job, now, now - interval))
            return cur.rowcount == 1

    def _release(self, job: str) -> None:
        with self.store.lock:
            self.store.conn.execute("UPDATE ops_leases SET expires_at=0 WHERE job=? AND owner=?", (job, self._owner))

    def _retry_soon(self, job: str, interval: float, after: float = 900.0) -> None:
        with self.store.lock:
            self.store.conn.execute("UPDATE ops_leases SET last_run_at=? WHERE job=?",
                                    (time.time() - interval + min(after, interval), job))

    # ---- jobs ----
    def backup_now(self) -> dict[str, Any]:
        if not self.backup_dir:
            raise RuntimeError("ops.backup.dir(または AISB_BACKUP_DIR)が未設定です")
        started = time.time()
        try:
            res = backup_db(db_path_of(self.store.conn), self.backup_dir, keep=self.backup_keep)
        except Exception as e:
            self._bump("backup_failures")
            self._put(backup_last_error={"ts": started, "error": str(e)[:300]})
            self.audit.append("ops.backup.failed", "system", detail={"error": str(e)[:300]})
            log.error("sqlite backup failed: %s", e)
            raise
        self._put(backup_last={"ts": time.time(), "duration_sec": round(time.time() - started, 3),
                               "path": res["path"], "size": res["size"], "sha256": res["sha256"],
                               "audit_head_seq": res["audit_head_seq"]})
        self.audit.append("ops.backup.completed", "system", ref=res["sha256"][:16],
                          detail={"file": os.path.basename(res["path"]), "size": res["size"],
                                  "audit_head_seq": res["audit_head_seq"], "pruned": len(res["pruned"])})
        return res

    def verify_now(self, *, full: bool = False) -> dict[str, Any]:
        st = self.state()
        cp = st.get("audit_checkpoint") or {}
        due_full = full or not cp or time.time() - float(st.get("audit_last_full_ts") or 0) >= self.full_every
        if due_full:
            res = self.audit.verify()
        else:
            res = self.audit.verify(since_seq=int(cp["seq"]), prev_hash=str(cp["hash"]))
            if not res["ok"]:
                # 差分で不一致: audit.rebase(秘匿項目の削除による張り直し)の可能性があるので全件で確かめる
                res, due_full = self.audit.verify(), True
        now = time.time()
        out = {"ok": res["ok"], "mode": "full" if due_full else "incremental", "checked": res["checked"], "ts": now}
        if res["ok"]:
            if res["checked"] or not cp:
                self._put(audit_checkpoint={"seq": res["head_seq"], "hash": res["head"]})
            if due_full:
                self._put(audit_last_full_ts=now)
            self._put(audit_verify_last={**out, "head_seq": res["head_seq"] or int(cp.get("seq") or 0)})
        else:
            out["broken_at_seq"] = res.get("broken_at_seq")
            self._put(audit_verify_last=out)
            self._bump("audit_verify_failures")
            # 壊れたチェーンには追記しても意味が薄いのでログとメトリクスで知らせる
            log.critical("AUDIT CHAIN BROKEN at seq=%s (mode=%s)", res.get("broken_at_seq"), out["mode"])
        return out

    async def tick(self) -> list[str]:
        """期限が来たジョブを実行する(テストから直接呼ぶ)。実行したジョブ名を返す。"""
        ran: list[str] = []
        jobs = []
        if self.verify_interval > 0:
            jobs.append(("audit_verify", self.verify_interval, lambda: self.verify_now()))
        if self.backup_dir:
            jobs.append(("backup", self.backup_interval, self.backup_now))
        for name, interval, fn in jobs:
            if not self._acquire(name, interval):
                continue
            token = current_trace.set(secrets.token_hex(16))  # ジョブ単位の trace(ログ・監査の突合用)
            try:
                await asyncio.to_thread(fn)
                ran.append(name)
            except Exception:  # noqa: BLE001 — 記録済み。周期を待たず最短 15 分後に再試行する
                log.exception("maintenance job %s failed", name)
                self._retry_soon(name, interval)
            finally:
                current_trace.reset(token)
                self._release(name)
        return ran

    async def run_forever(self, poll_sec: float = 30.0) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("maintenance tick failed")
            await asyncio.sleep(poll_sec)

    # ---- metrics ----
    def metric_rows(self) -> dict[str, list]:
        st = self.state()
        b = st.get("backup_last") or {}
        v = st.get("audit_verify_last") or {}
        with self.store.lock:
            seq = self.store.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM audit").fetchone()[0]
        return {
            "aisb_backup_enabled": [((), 1 if self.backup_dir else 0)],
            "aisb_backup_last_success_timestamp_seconds": [((), b.get("ts"))],
            "aisb_backup_last_size_bytes": [((), b.get("size"))],
            "aisb_backup_last_duration_seconds": [((), b.get("duration_sec"))],
            "aisb_backup_failures_total": [((), int(st.get("backup_failures") or 0))],
            "aisb_audit_records": [((), seq)],
            "aisb_audit_chain_ok": [((), (1 if v.get("ok") else 0) if v else None)],
            "aisb_audit_chain_verified_seq": [((), v.get("head_seq"))],
            "aisb_audit_chain_last_verify_timestamp_seconds": [((), v.get("ts"))],
            "aisb_audit_chain_last_full_verify_timestamp_seconds": [((), st.get("audit_last_full_ts"))],
            "aisb_audit_verify_failures_total": [((), int(st.get("audit_verify_failures") or 0))],
        }


# ------------------------------------------------------------------ CLI
def _main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m app.bridge.maintenance")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--db", required=True)
    b.add_argument("--dir", required=True)
    b.add_argument("--keep", type=int, default=14)
    v = sub.add_parser("verify")
    v.add_argument("--db", required=True)
    rc = sub.add_parser("restore-check")
    rc.add_argument("backup")
    rs = sub.add_parser("restore")
    rs.add_argument("backup")
    rs.add_argument("--to", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "backup":
        res = backup_db(a.db, a.dir, keep=a.keep)
    elif a.cmd == "verify":
        conn = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
        res = verify_chain(conn)
        conn.close()
    elif a.cmd == "restore-check":
        res = restore_check(a.backup)
    else:
        res = restore_to(a.backup, a.to)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(_main())
