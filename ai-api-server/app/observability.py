"""
運用観測: リクエスト単位の trace-id と Prometheus 形式のメトリクス。

trace-id
  - 受信した W3C traceparent が正しければその trace-id を引き継ぎ、無ければ 128bit 乱数を振る。
    X-Request-ID は相関用にログへ残すだけで trace-id には採用しない(trace-id は A2A の監査突合で
    「実行した本人しか知らない値」として扱われるため、他人が値を決められる経路を増やさない)。
  - contextvar に置くので、そのリクエスト中の A2A 発信(a2a_protocol.new_trace_id)・監査記録
    (AuditLog.append が detail.trace_id に自動付与)・ログ(TraceLogFilter)が同じ id でつながる。
  - 応答ヘッダ: X-Trace-Id と traceparent(この応答の span)。

metrics
  - 依存ライブラリなし(閉域網のオフライン導入で wheel を増やさない)。text exposition 0.0.4。
  - ラベルの route はルートのパステンプレート(/api/x/{id})。実パスを使うと系列数が際限なく増える。
  - プロセス単位(PM2 は 1 プロセス 1 ワーカー)。複数インスタンスは Prometheus 側で instance ラベルで分ける。
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from contextvars import ContextVar
from typing import Callable, Iterable

current_trace: ContextVar[str | None] = ContextVar("aisb_trace_id", default=None)
current_request_id: ContextVar[str | None] = ContextVar("aisb_request_id", default=None)

_TP_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_RID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def trace_from_headers(traceparent: str | None) -> str:
    m = _TP_RE.match((traceparent or "").strip().lower())
    if m and m.group(1) != "0" * 32 and m.group(2) != "0" * 16:
        return m.group(1)
    return secrets.token_hex(16)


# ----------------------------------------------------------------- metrics
_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)


def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(names: tuple[str, ...], values: tuple, extra: str = "") -> str:
    parts = [f'{n}="{_esc(v)}"' for n, v in zip(names, values)]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def _num(v: float) -> str:
    if v == float("inf"):
        return "+Inf"
    return repr(float(v)) if not float(v).is_integer() else str(int(v))


class Counter:
    def __init__(self, name: str, help_: str, labels: tuple[str, ...] = ()):
        self.name, self.help, self.labels = name, help_, labels
        self._v: dict[tuple, float] = {}
        self._lock = threading.Lock()

    def inc(self, *values, by: float = 1.0) -> None:
        with self._lock:
            self._v[values] = self._v.get(values, 0.0) + by

    def value(self, *values) -> float:
        return self._v.get(values, 0.0)

    def render(self) -> Iterable[str]:
        yield f"# HELP {self.name} {self.help}"
        yield f"# TYPE {self.name} counter"
        with self._lock:
            items = sorted(self._v.items())
        for k, v in items:
            yield f"{self.name}{_labels(self.labels, k)} {_num(v)}"


class Histogram:
    def __init__(self, name: str, help_: str, labels: tuple[str, ...] = (), buckets=_BUCKETS):
        self.name, self.help, self.labels, self.buckets = name, help_, labels, tuple(buckets)
        self._v: dict[tuple, list] = {}  # key -> [bucket_counts..., sum, count]
        self._lock = threading.Lock()

    def observe(self, value: float, *values) -> None:
        with self._lock:
            row = self._v.setdefault(values, [0] * len(self.buckets) + [0.0, 0])
            for i, b in enumerate(self.buckets):
                if value <= b:
                    row[i] += 1
            row[-2] += value
            row[-1] += 1

    def render(self) -> Iterable[str]:
        yield f"# HELP {self.name} {self.help}"
        yield f"# TYPE {self.name} histogram"
        with self._lock:
            items = sorted((k, list(v)) for k, v in self._v.items())
        for k, row in items:
            for i, b in enumerate(self.buckets):
                yield f"{self.name}_bucket{_labels(self.labels, k, f'le=\"{_num(b)}\"')} {row[i]}"
            yield f"{self.name}_bucket{_labels(self.labels, k, 'le=\"+Inf\"')} {row[-1]}"
            yield f"{self.name}_sum{_labels(self.labels, k)} {_num(round(row[-2], 6))}"
            yield f"{self.name}_count{_labels(self.labels, k)} {row[-1]}"


class Gauge:
    """スクレイプ時に値を集めるゲージ(collect が [(label_values, value)] を返す)。"""

    def __init__(self, name: str, help_: str, labels: tuple[str, ...] = (), collect: Callable | None = None):
        self.name, self.help, self.labels, self.collect = name, help_, labels, collect
        self._v: dict[tuple, float] = {}
        self._lock = threading.Lock()

    def set(self, value: float, *values) -> None:
        with self._lock:
            self._v[values] = float(value)

    def add(self, by: float, *values) -> None:
        with self._lock:
            self._v[values] = self._v.get(values, 0.0) + by

    def render(self) -> Iterable[str]:
        if self.collect is not None:
            try:
                rows = list(self.collect())
            except Exception:  # noqa: BLE001 — 収集失敗で /metrics 全体を落とさない
                logging.getLogger("aisb.metrics").exception("metric collect failed: %s", self.name)
                return
        else:
            with self._lock:
                rows = sorted(self._v.items())
        yield f"# HELP {self.name} {self.help}"
        yield f"# TYPE {self.name} gauge"
        for k, v in rows:
            if v is None:
                continue
            yield f"{self.name}{_labels(self.labels, tuple(k))} {_num(v)}"


class Registry:
    def __init__(self):
        self._metrics: dict[str, object] = {}

    def register(self, m):
        self._metrics[m.name] = m
        return m

    def get(self, name: str):
        return self._metrics.get(name)

    def render(self) -> str:
        out: list[str] = []
        for m in self._metrics.values():
            out.extend(m.render())
        return "\n".join(out) + "\n"


REGISTRY = Registry()
HTTP_REQUESTS = REGISTRY.register(Counter(
    "aisb_http_requests_total", "HTTP requests by method, route template and status", ("method", "route", "status")))
HTTP_LATENCY = REGISTRY.register(Histogram(
    "aisb_http_request_duration_seconds", "HTTP request latency by method and route template", ("method", "route")))
HTTP_INFLIGHT = REGISTRY.register(Gauge("aisb_http_requests_in_flight", "HTTP requests currently being served"))
HTTP_INFLIGHT.set(0)


def _route_template(scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if path else "<unmatched>"


# ----------------------------------------------------------------- middleware
_SKIP_METRICS = {"/metrics"}


class TraceMetricsMiddleware:
    """trace-id の付与・応答ヘッダ・HTTP メトリクス。ASGI で直接書く(contextvar をエンドポイントへ伝えるため)。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        trace_id = trace_from_headers(headers.get("traceparent"))
        rid = headers.get("x-request-id", "")
        rid = rid if _RID_RE.match(rid) else None
        t_trace, t_rid = current_trace.set(trace_id), current_request_id.set(rid)
        span = secrets.token_hex(8)
        status = {"code": 500}
        start = time.perf_counter()
        HTTP_INFLIGHT.add(1)

        async def _send(msg):
            if msg["type"] == "http.response.start":
                status["code"] = msg["status"]
                extra = [(b"x-trace-id", trace_id.encode()), (b"traceparent", f"00-{trace_id}-{span}-01".encode())]
                if rid:
                    extra.append((b"x-request-id", rid.encode()))
                msg = {**msg, "headers": list(msg.get("headers") or []) + extra}
            await send(msg)

        try:
            await self.app(scope, receive, _send)
        finally:
            HTTP_INFLIGHT.add(-1)
            current_trace.reset(t_trace)
            current_request_id.reset(t_rid)
            path = scope.get("path", "")
            if path not in _SKIP_METRICS:
                route = _route_template(scope)
                method = scope.get("method", "")
                elapsed = time.perf_counter() - start
                HTTP_REQUESTS.inc(method, route, str(status["code"]))
                HTTP_LATENCY.observe(elapsed, method, route)
                if status["code"] >= 500 or elapsed > 5:
                    logging.getLogger("aisb.access").warning(
                        "%s %s -> %s in %.3fs trace=%s rid=%s", method, route, status["code"], elapsed, trace_id, rid or "-")


_factory_installed = False


def install_log_trace() -> None:
    """全ログレコードに trace_id 属性を付け、リクエスト中のログ本文先頭に [trace=…] を足す。
    ロガー単位の Filter は子ロガーから伝播したレコードに効かないので LogRecord factory で行う。"""
    global _factory_installed
    if _factory_installed:
        return
    base = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = base(*args, **kwargs)
        tid = current_trace.get()
        record.trace_id = tid or "-"
        if tid and isinstance(record.msg, str) and "trace=" not in record.msg:
            record.msg = f"[trace={tid}] {record.msg}"
        return record

    logging.setLogRecordFactory(factory)
    _factory_installed = True
