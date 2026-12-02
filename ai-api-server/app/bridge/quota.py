"""
/mcp・/a2a の呼び出し上限(毎分レート + 1日クォータ)。テナント単位と Peer Agent 単位で数える。

目的: Agent からの呼び出しが裏の既存業務システムを詰まらせないようにする。

設定(プロファイル limits:)
    limits:
      enabled: true
      day_tz: Asia/Tokyo                 # 1日クォータの区切り(既定 Asia/Tokyo)
      defaults:                          # 個別指定のない主体に適用。未指定は BUILTIN_DEFAULTS、0 = 無制限
        mcp: {tenant: {per_min: 120, per_day: 5000}}
        a2a: {tenant: {per_min: 600}, peer: {per_day: 20000}}
      tenants:                           # テナント個別(defaults を項目単位で上書き)
        acme: {mcp: {per_min: 30, per_day: 1000}}
      peers:                             # Peer Agent 個別
        crm: {a2a: {per_day: 5000}}

数え方
  - 毎分レート: 呼び出し(JSON-RPC の request 1 件 = 1。notification は数えない)。
    プロセス内のスライディングウィンドウ(PM2 は 1 プロセス 1 ワーカー)。
  - 1日クォータ: 既存システムに届く呼び出しだけ(MCP は tools/call、A2A は SendMessage /
    SendStreamingMessage)。SQLite に保存するので再起動・複数ワーカーでも共有される。
  - 1 回の判定で関わる主体(テナント + Peer)を全部確かめてから消費する。どれか 1 つでも
    超えていれば何も消費しない(拒否された呼び出しが他方の枠を食わない)。
  - Peer の毎分上限は従来どおり Peer ガバナンス(rate_per_min、画面から変更可)でもかかる。
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Iterable

from app.observability import REGISTRY, Counter

log = logging.getLogger(__name__)

SURFACES = ("mcp", "a2a")
KINDS = ("tenant", "peer")
NO_TENANT = "_none"
_MAX_LABEL_SUBJECTS = 200
# limits: を書かなくても効く既定値(既存システム保護の最低線)。0 = 無制限。
# Peer の毎分上限は Peer ガバナンスの rate_per_min が担うのでここでは 0。  # メトリクスの系列数の上限(超えた主体は "_other" にまとめる)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_quota (
    day TEXT NOT NULL, surface TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0, rejected INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
    PRIMARY KEY (day, surface, kind, subject)
);
"""

DECISIONS = REGISTRY.register(Counter(
    "aisb_limit_decisions_total",
    "Rate-limit / quota decisions on /mcp and /a2a by subject",
    ("surface", "kind", "subject", "result")))


@dataclass(frozen=True)
class Limit:
    per_min: int = 0
    per_day: int = 0

    @classmethod
    def from_cfg(cls, c: Any, base: "Limit | None" = None) -> "Limit":
        base = base or cls()
        if c is None:
            return base
        if not isinstance(c, dict):
            raise ValueError(f"limits の値は {{per_min, per_day}} の形にしてください: {c!r}")
        unknown = set(c) - {"per_min", "per_day"}
        if unknown:
            raise ValueError(f"limits に未知の項目があります: {sorted(unknown)}")

        def num(k, d):
            v = c.get(k, d)
            v = int(v or 0)
            if v < 0:
                raise ValueError(f"limits.{k} は 0 以上にしてください")
            return v

        return cls(num("per_min", base.per_min), num("per_day", base.per_day))


BUILTIN_DEFAULTS: dict[tuple[str, str], Limit] = {
    ("mcp", "tenant"): Limit(per_min=120, per_day=10000),
    ("mcp", "peer"): Limit(),
    ("a2a", "tenant"): Limit(per_min=600),
    ("a2a", "peer"): Limit(per_day=20000),
}


@dataclass(frozen=True)
class Subject:
    kind: str      # tenant | peer
    name: str


@dataclass
class LimitDecision:
    allowed: bool
    scope: str = ""          # per_min | per_day
    kind: str = ""
    subject: str = ""
    limit: int = 0
    retry_after: int = 0

    @property
    def message(self) -> str:
        what = "rate limit" if self.scope == "per_min" else "daily quota"
        return f"{self.kind} {self.subject!r} exceeded {what} ({self.limit}/{'min' if self.scope == 'per_min' else 'day'})"

    def headers(self) -> dict[str, str]:
        return {"Retry-After": str(max(1, self.retry_after)),
                "X-RateLimit-Scope": f"{self.kind};{self.scope}",
                "X-RateLimit-Limit": str(self.limit)}

    def as_error_data(self) -> dict[str, Any]:
        return {"scope": self.scope, "kind": self.kind, "subject": self.subject,
                "limit": self.limit, "retry_after": max(1, self.retry_after)}


class _Window:
    """キー単位の 60 秒スライディングウィンドウ。check→commit の 2 段で、複数キーをまとめて判定できる。"""

    def __init__(self, max_keys: int = 10000, window: float = 60.0):
        self.window, self.max_keys = window, max_keys
        self._hits: OrderedDict[tuple, deque[float]] = OrderedDict()

    def _trim(self, key, now) -> deque[float]:
        hits = self._hits.setdefault(key, deque())
        self._hits.move_to_end(key)
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        while len(self._hits) > self.max_keys:
            self._hits.popitem(last=False)
        return hits

    def check(self, key, limit: int, n: int, now: float) -> int | None:
        """通せるなら None、だめなら再試行までの秒数。"""
        hits = self._trim(key, now)
        if len(hits) + n <= limit:
            return None
        if n > limit:
            return int(self.window)
        # n 件分の空きができる時刻
        idx = len(hits) + n - limit - 1
        return max(1, math.ceil(hits[idx] + self.window - now))

    def commit(self, key, n: int, now: float) -> None:
        hits = self._trim(key, now)
        hits.extend([now] * n)


class UsageGovernor:
    def __init__(self, store, cfg: dict | None = None):
        self.store = store
        self._lock = threading.Lock()
        self._window = _Window()
        self._label_subjects: dict[tuple[str, str], None] = {}
        self._last_reject_audit: dict[tuple, float] = {}
        self._pruned_day = ""
        with store.lock:
            store.conn.executescript(_SCHEMA)
        self.configure(cfg)

    # ------------------------------------------------------------------ config
    def configure(self, cfg: dict | None) -> None:
        cfg = cfg or {}
        if not isinstance(cfg, dict):
            raise ValueError("limits は辞書で指定してください")
        enabled = bool(cfg.get("enabled", True))
        tz_name = str(cfg.get("day_tz") or "Asia/Tokyo")
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tz_name)
        except Exception:  # noqa: BLE001 — tzdata の無い閉域環境では UTC に落とす
            log.warning("limits.day_tz=%s を読めないので UTC で区切ります", tz_name)
            tz, tz_name = _dt.timezone.utc, "UTC"
        defaults: dict[tuple[str, str], Limit] = {}
        dcfg = cfg.get("defaults") or {}
        for surface in SURFACES:
            scfg = dcfg.get(surface) or {}
            for kind in KINDS:
                defaults[(surface, kind)] = Limit.from_cfg(scfg.get(kind), BUILTIN_DEFAULTS[(surface, kind)])
        overrides: dict[tuple[str, str, str], Limit] = {}
        for kind, section in (("tenant", "tenants"), ("peer", "peers")):
            for name, per_surface in (cfg.get(section) or {}).items():
                for surface, lim in (per_surface or {}).items():
                    if surface not in SURFACES:
                        raise ValueError(f"limits.{section}.{name}: 未知の入口 {surface!r}(mcp / a2a)")
                    overrides[(surface, kind, str(name))] = Limit.from_cfg(lim, defaults[(surface, kind)])
        with self._lock:
            self.enabled, self.tz, self.tz_name = enabled, tz, tz_name
            self.defaults, self.overrides = defaults, overrides
            for (_, kind, name) in overrides:
                self._label_subjects[(kind, name)] = None

    def limit_for(self, surface: str, s: Subject) -> Limit:
        return self.overrides.get((surface, s.kind, s.name)) or self.defaults[(surface, s.kind)]

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def subjects(tenant: str | None, peer: str | None = None) -> list[Subject]:
        out = [Subject("tenant", tenant or NO_TENANT)]
        if peer:
            out.append(Subject("peer", peer))
        return out

    def day(self, now: float | None = None) -> str:
        return _dt.datetime.fromtimestamp(now if now is not None else time.time(), self.tz).date().isoformat()

    def _seconds_to_midnight(self, now: float) -> int:
        cur = _dt.datetime.fromtimestamp(now, self.tz)
        nxt = (cur + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(1, math.ceil(nxt.timestamp() - now))

    def _label(self, s: Subject) -> str:
        key = (s.kind, s.name)
        if key in self._label_subjects:
            return s.name
        if len(self._label_subjects) < _MAX_LABEL_SUBJECTS:
            self._label_subjects[key] = None
            return s.name
        return "_other"

    # ------------------------------------------------------------------ decide
    def check(self, surface: str, subjects: Iterable[Subject], *, calls: int = 1, billable: int = 0,
              now: float | None = None) -> LimitDecision:
        """呼び出しを通すか判定し、通すなら全主体の枠を消費する(全部通るときだけ消費)。"""
        subjects = list(subjects)
        calls, billable = max(0, int(calls)), max(0, int(billable))
        if not self.enabled or not subjects or (calls == 0 and billable == 0):
            return LimitDecision(True)
        now_wall = time.time() if now is None else now
        mono = time.monotonic() if now is None else now
        with self._lock:
            limits = [(s, self.limit_for(surface, s)) for s in subjects]
            # 1) 毎分レート(プロセス内)
            for s, lim in limits:
                if lim.per_min and calls:
                    wait = self._window.check((surface, s.kind, s.name), lim.per_min, calls, mono)
                    if wait is not None:
                        return self._reject(surface, s, "per_min", lim.per_min, wait)
            # 2) 1日クォータ(SQLite・全ワーカー共有)。判定と加算を 1 トランザクションで行う
            daily = [(s, lim) for s, lim in limits if lim.per_day]
            if daily and billable:
                day = self.day(now_wall)
                with self.store.lock:
                    conn = self.store.conn
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for s, lim in daily:
                            row = conn.execute(
                                "SELECT used FROM usage_quota WHERE day=? AND surface=? AND kind=? AND subject=?",
                                (day, surface, s.kind, s.name)).fetchone()
                            if (row[0] if row else 0) + billable > lim.per_day:
                                conn.execute(
                                    "INSERT INTO usage_quota(day, surface, kind, subject, used, rejected, updated_at) "
                                    "VALUES (?,?,?,?,0,1,?) ON CONFLICT(day, surface, kind, subject) "
                                    "DO UPDATE SET rejected=rejected+1, updated_at=excluded.updated_at",
                                    (day, surface, s.kind, s.name, now_wall))
                                conn.execute("COMMIT")
                                return self._reject(surface, s, "per_day", lim.per_day,
                                                    self._seconds_to_midnight(now_wall))
                        for s, _ in daily:
                            conn.execute(
                                "INSERT INTO usage_quota(day, surface, kind, subject, used, rejected, updated_at) "
                                "VALUES (?,?,?,?,?,0,?) ON CONFLICT(day, surface, kind, subject) "
                                "DO UPDATE SET used=used+excluded.used, updated_at=excluded.updated_at",
                                (day, surface, s.kind, s.name, billable, now_wall))
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
                if day != self._pruned_day:  # 日が変わったら古い集計を捨てる(各ワーカー 1 日 1 回)
                    self._pruned_day = day
                    self.prune(today=day)
            # 3) 全部通ったので毎分枠を消費
            for s, lim in limits:
                if lim.per_min and calls:
                    self._window.commit((surface, s.kind, s.name), calls, mono)
            for s, _ in limits:
                DECISIONS.inc(surface, s.kind, self._label(s), "allowed", by=float(calls or billable))
        return LimitDecision(True)

    def _reject(self, surface: str, s: Subject, scope: str, limit: int, retry_after: int) -> LimitDecision:
        result = "rate_limited" if scope == "per_min" else "quota_exceeded"
        DECISIONS.inc(surface, s.kind, self._label(s), result)
        return LimitDecision(False, scope, s.kind, s.name, limit, int(retry_after))

    def should_audit_reject(self, surface: str, d: LimitDecision, now: float | None = None) -> bool:
        """拒否の監査は主体・区分ごとに 1 分 1 件まで(連打で監査チェーンを膨らませない)。"""
        now = time.monotonic() if now is None else now
        key = (surface, d.kind, d.subject, d.scope)
        with self._lock:
            last = self._last_reject_audit.get(key)
            if last is not None and now - last < 60:
                return False
            self._last_reject_audit[key] = now
            if len(self._last_reject_audit) > 10000:
                self._last_reject_audit.pop(next(iter(self._last_reject_audit)))
            return True

    # ------------------------------------------------------------------ observe
    def usage(self, day: str | None = None) -> list[dict[str, Any]]:
        """当日(既定)の使用量と上限。メトリクスと運用 API 用。"""
        day = day or self.day()
        with self.store.lock:
            rows = self.store.conn.execute(
                "SELECT surface, kind, subject, used, rejected FROM usage_quota WHERE day=? "
                "ORDER BY surface, kind, subject", (day,)).fetchall()
        out = []
        for surface, kind, subject, used, rejected in rows:
            lim = self.limit_for(surface, Subject(kind, subject)) if surface in SURFACES and kind in KINDS else Limit()
            out.append({"day": day, "surface": surface, "kind": kind, "subject": subject, "used": used,
                        "rejected": rejected, "per_day": lim.per_day, "per_min": lim.per_min})
        return out

    def metric_rows(self) -> dict[str, list]:
        # "_other" にまとめた主体は合算する(同じラベル組を 2 行出すと Prometheus が拒否する)
        used: dict[tuple, float] = {}
        rejected: dict[tuple, float] = {}
        limit: dict[tuple, float] = {}
        for r in self.usage():
            lbl = (r["surface"], r["kind"], self._label(Subject(r["kind"], r["subject"])))
            used[lbl] = used.get(lbl, 0) + r["used"]
            rejected[lbl] = rejected.get(lbl, 0) + r["rejected"]
            if r["per_day"] and lbl[2] != "_other":
                limit[lbl] = r["per_day"]
        return {"aisb_quota_used_today": sorted(used.items()),
                "aisb_quota_limit_per_day": sorted(limit.items()),
                "aisb_quota_rejected_today": sorted(rejected.items())}

    def prune(self, keep_days: int = 35, today: str | None = None) -> int:
        """today(既定は現在日)から keep_days より前の日次集計を削除する(監査ログは別に残る)。"""
        base = _dt.date.fromisoformat(today) if today else _dt.datetime.now(self.tz).date()
        cutoff = (base - _dt.timedelta(days=keep_days)).isoformat()
        with self.store.lock:
            return self.store.conn.execute("DELETE FROM usage_quota WHERE day < ?", (cutoff,)).rowcount
