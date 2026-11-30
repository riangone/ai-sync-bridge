"""
定型クエリ(Query Catalog): 導入先が宣言したパラメータ付きの読み取り専用クエリ。

検索(RAG)が苦手な質問 ── 日付の比較(期日を過ぎた)・数値の並べ替え(在庫が多い順)・
件数や金額の集計(顧客別の未入金合計)・一覧の全件 ── は、自由な SQL 生成(Text-to-SQL)ではなく
「業務担当者と合意した質問の型」として宣言し、AI はどの型をどの引数で使うかを選ぶだけにする。

  queries:
    - id: overdue_invoices
      title: 期日を過ぎた未入金の請求
      keywords: [期日, 過ぎ, 未入金, 支払期限]      # LLM なしでの選択に使う
      source: legacy_api
      entity: Invoice
      params:
        - {name: as_of, type: date, default: today, label: 基準日}
        - {name: customer, type: text, label: 顧客名(部分一致)}
      where:
        - {field: Status, op: in, value: [未払い, 延滞]}
        - {field: DueDate, op: lt, param: as_of}
        - {field: CustomerName, op: contains, param: customer}   # 引数が空ならこの条件は外す
      sort: [{field: DueDate}]
      columns: [Id, CustomerName, DueDate, TotalAmount, Status]
      aggregate: {group_by: CustomerName, sum: [TotalAmount]}  # 任意
      limit: 100

安全上の不変条件:
  - 実行するのは宣言された条件だけ。AI が作れるのは「クエリ id + 引数」だけで、引数は型と選択肢で検証する
  - **ACL は絞り込みより前に行単位で適用する**(件数・合計から閲覧不可の行の存在が推測できないように)
  - データの取得はエンティティのコネクタ(読み取り専用)。同期済み索引やカーソルは変更しない
  - 実行はすべて監査ログ(query.run)に残す
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.bridge.acl import Principal, can_read

OPS = ("eq", "ne", "in", "not_in", "lt", "le", "gt", "ge", "contains")
PARAM_TYPES = ("text", "number", "date", "enum")
MAX_LIMIT = 1000
_NUM = re.compile(r"^-?\d+(\.\d+)?$")
_DATE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})")


class QueryError(ValueError):
    """宣言の誤り・引数の検証失敗。利用者に返してよい内容だけを持つ。"""


def _norm_date(v: Any) -> str | None:
    if v is None:
        return None
    m = _DATE.match(str(v).strip())
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    try:
        return _dt.date(y, mo, d).isoformat()
    except ValueError:
        return None


def _cmp_key(v: Any):
    """比較用の正規化: 数値 → float、日付 → ISO 文字列、その他 → 文字列。"""
    if isinstance(v, (int, float)):
        return (0, float(v))
    s = str(v).strip()
    if _NUM.match(s):
        return (0, float(s))
    d = _norm_date(s)
    if d:
        return (1, d)
    return (2, s)


@dataclass
class ParamSpec:
    name: str
    type: str = "text"
    label: str | None = None
    required: bool = False
    default: Any = None
    choices: tuple[str, ...] = ()

    def coerce(self, raw: Any, today: _dt.date) -> Any:
        if raw in (None, ""):
            raw = self.default
        if raw in (None, ""):
            if self.required:
                raise QueryError(f"引数 {self.name} は必須です")
            return None
        if self.type == "date":
            if str(raw).lower() == "today":
                return today.isoformat()
            d = _norm_date(raw)
            if not d:
                raise QueryError(f"引数 {self.name} は日付(YYYY-MM-DD)で指定してください")
            return d
        if self.type == "number":
            s = str(raw).strip()
            if not _NUM.match(s):
                raise QueryError(f"引数 {self.name} は数値で指定してください")
            return float(s)
        if self.type == "enum":
            if str(raw) not in self.choices:
                raise QueryError(f"引数 {self.name} は {list(self.choices)} のいずれかです")
            return str(raw)
        s = str(raw)
        if len(s) > 200:
            raise QueryError(f"引数 {self.name} が長すぎます")
        return s

    def to_json(self) -> dict:
        d = {"name": self.name, "type": self.type, "label": self.label or self.name, "required": self.required}
        if self.default is not None:
            d["default"] = self.default
        if self.choices:
            d["choices"] = list(self.choices)
        return d


@dataclass
class Condition:
    field: str
    op: str
    value: Any = None
    param: str | None = None


@dataclass
class QuerySpec:
    id: str
    title: str
    source: str
    entity: str
    description: str = ""
    keywords: tuple[str, ...] = ()
    params: list[ParamSpec] = field(default_factory=list)
    where: list[Condition] = field(default_factory=list)
    sort: list[tuple[str, bool]] = field(default_factory=list)   # (field, descending)
    columns: tuple[str, ...] = ()
    aggregate: dict | None = None
    limit: int = 100

    def to_json(self) -> dict:
        return {"id": self.id, "title": self.title, "description": self.description,
                "entity": self.entity, "params": [p.to_json() for p in self.params],
                "keywords": list(self.keywords), "aggregate": bool(self.aggregate)}


_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def parse_catalog(raw: list[dict] | None, sources: dict) -> dict[str, QuerySpec]:
    """profile の queries: を検証して読み込む。誤りは起動時に QueryError で止める。"""
    out: dict[str, QuerySpec] = {}
    for q in raw or []:
        qid = str(q.get("id") or "")
        if not _ID.match(qid):
            raise QueryError(f"queries: id は英小文字・数字・_ で指定してください: {qid!r}")
        if qid in out:
            raise QueryError(f"queries: id が重複しています: {qid}")
        src = sources.get(q.get("source"))
        if src is None:
            raise QueryError(f"queries.{qid}: 不明な source {q.get('source')!r}")
        if not any(e.name == q.get("entity") for e in src.entities):
            raise QueryError(f"queries.{qid}: source {q['source']} に entity {q.get('entity')!r} がありません")
        params = []
        for p in q.get("params") or []:
            t = p.get("type", "text")
            if t not in PARAM_TYPES:
                raise QueryError(f"queries.{qid}: 引数 {p.get('name')} の型 {t} は使えません")
            if t == "enum" and not p.get("choices"):
                raise QueryError(f"queries.{qid}: enum 引数 {p.get('name')} には choices が必要です")
            params.append(ParamSpec(p["name"], t, p.get("label"), bool(p.get("required")),
                                    p.get("default"), tuple(str(c) for c in p.get("choices") or ())))
        pnames = {p.name for p in params}
        where = []
        for c in q.get("where") or []:
            if c.get("op") not in OPS:
                raise QueryError(f"queries.{qid}: 演算子 {c.get('op')!r} は使えません({OPS})")
            if c.get("param") and c["param"] not in pnames:
                raise QueryError(f"queries.{qid}: 条件が未宣言の引数 {c['param']} を参照しています")
            if not c.get("field"):
                raise QueryError(f"queries.{qid}: 条件に field がありません")
            where.append(Condition(c["field"], c["op"], c.get("value"), c.get("param")))
        sort = []
        for s in q.get("sort") or []:
            if isinstance(s, str):
                s = {"field": s}
            sort.append((s["field"], str(s.get("dir", "asc")).lower() == "desc"))
        agg = q.get("aggregate")
        if agg is not None and not isinstance(agg, dict):
            raise QueryError(f"queries.{qid}: aggregate は {{group_by, sum}} の形で指定してください")
        out[qid] = QuerySpec(
            id=qid, title=q.get("title") or qid, source=q["source"], entity=q["entity"],
            description=q.get("description") or "", keywords=tuple(q.get("keywords") or ()),
            params=params, where=where, sort=sort, columns=tuple(q.get("columns") or ()),
            aggregate=agg, limit=max(1, min(int(q.get("limit", 100)), MAX_LIMIT)),
        )
    return out


def _match(cond: Condition, row: dict, args: dict) -> bool | None:
    """True/False、または引数が空で条件自体を外す場合 None。"""
    target = args.get(cond.param) if cond.param else cond.value
    if cond.param and target is None:
        return None
    v = row.get(cond.field)
    if cond.op in ("in", "not_in"):
        vals = target if isinstance(target, (list, tuple)) else [target]
        hit = str(v) in {str(x) for x in vals}
        return hit if cond.op == "in" else not hit
    if cond.op == "contains":
        return v is not None and str(target) in str(v)
    if v in (None, ""):
        return cond.op == "ne"
    a, b = _cmp_key(v), _cmp_key(target)
    if cond.op == "eq":
        return a == b
    if cond.op == "ne":
        return a != b
    if a[0] != b[0]:  # 型が違う(数値と文字列など)は比較しない
        return False
    return {"lt": a < b, "le": a <= b, "gt": a > b, "ge": a >= b}[cond.op]


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


async def run_query(runtime, principal: Principal, qid: str, raw_args: dict | None = None,
                    *, today: _dt.date | None = None, purpose: str = "query") -> dict:
    spec: QuerySpec | None = runtime.queries.get(qid)
    if spec is None:
        raise QueryError(f"定型クエリ {qid} はありません")
    raw_args = dict(raw_args or {})
    unknown = set(raw_args) - {p.name for p in spec.params}
    if unknown:
        raise QueryError(f"未宣言の引数です: {sorted(unknown)}")
    today = today or _dt.date.today()
    args = {p.name: p.coerce(raw_args.get(p.name), today) for p in spec.params}

    src = runtime.sources[spec.source]
    ent = next(e for e in src.entities if e.name == spec.entity)
    res = await src.connector.fetch(ent, None)  # 読み取り専用の全件取得(カーソルは保存しない)

    # ACL を最初に適用する: 以降の件数・合計・並べ替えは閲覧可能な行だけで行う
    visible = [r for r in res.rows if can_read(principal, ent.acl_of(r))]
    acl_filtered = len(res.rows) - len(visible)
    rows = []
    for r in visible:
        ok = True
        for c in spec.where:
            m = _match(c, r, args)
            if m is False:
                ok = False
                break
        if ok:
            rows.append(r)
    for f, desc in reversed(spec.sort):
        rows.sort(key=lambda r, f=f: _cmp_key(r.get(f, "")), reverse=desc)
    total = len(rows)

    result: dict = {"query_id": spec.id, "title": spec.title, "entity": spec.entity, "args": args,
                    "total": total, "acl_filtered": acl_filtered}
    if spec.aggregate:
        gb = spec.aggregate.get("group_by")
        sums = spec.aggregate.get("sum") or []
        sums = [sums] if isinstance(sums, str) else list(sums)
        groups: dict[str, dict] = {}
        for r in rows:
            k = str(r.get(gb, "")) if gb else "(全体)"
            g = groups.setdefault(k, {"key": k, "count": 0, **{f"sum_{s}": 0.0 for s in sums}})
            g["count"] += 1
            for s in sums:
                g[f"sum_{s}"] += _num(r.get(s))
        first_sum = f"sum_{sums[0]}" if sums else "count"
        result["groups"] = sorted(groups.values(), key=lambda g: -g[first_sum])[:spec.limit]
        result["group_by"] = gb
    cols = spec.columns or (tuple(rows[0].keys()) if rows else ())
    result["columns"] = list(cols)
    result["rows"] = [{c: r.get(c) for c in cols} for r in rows[:spec.limit]]
    result["truncated"] = total > spec.limit
    pk = ent.pk
    result["audit_id"] = runtime.audit.append(
        "query.run", principal.user_id, source=spec.source, entity=spec.entity, ref=spec.id,
        detail={"query_id": spec.id, "args": args, "purpose": purpose, "total": total,
                "acl_filtered": acl_filtered, "principal": principal.to_json(),
                "returned": [str(r.get(pk)) for r in rows[:spec.limit]]})
    return result


# ---------------------------------------------------------------- 質問 → 定型クエリ
ROUTE_PROMPT = """あなたは業務システムの質問を「定型クエリ」に振り分ける係です。
次の定型クエリの一覧から、質問に答えられるものを 1 つ選び、引数を決めてください。
どれも当てはまらなければ query_id を null にしてください。一覧にない引数は作らないこと。
今日の日付: {today}

定型クエリ:
{catalog}

質問: {question}

JSON だけを返してください: {{"query_id": "..." または null, "args": {{"引数名": "値"}}}}
"""


def keyword_route(runtime, question: str) -> tuple[str | None, int, dict]:
    """LLM なしの選択: keywords(と用語集で足した正規形)が最も多く含まれるクエリ。
    enum 引数は、選択肢(または用語集の別名から求めた正規形)が質問にあれば埋める。"""
    plan = runtime.qu.plan(question)
    text = plan.expanded
    best, score = None, 0
    for q in runtime.queries.values():
        s = sum(1 for k in q.keywords if k and k in text)
        if s > score:
            best, score = q.id, s
    args: dict = {}
    if best:
        for p in runtime.queries[best].params:
            if p.type == "enum":
                hit = [c for c in p.choices if c in text]
                if len(hit) == 1:
                    args[p.name] = hit[0]
    return best, score, args


async def route_question(runtime, question: str, *, complete=None, today: _dt.date | None = None) -> dict:
    """質問から定型クエリと引数を選ぶ。LLM には一覧(定義)と質問だけを渡し、データは渡さない。"""
    today = today or _dt.date.today()
    if complete is not None and runtime.queries:
        catalog = "\n".join(json.dumps(q.to_json(), ensure_ascii=False) for q in runtime.queries.values())
        try:
            text = await complete(ROUTE_PROMPT.format(today=today.isoformat(), catalog=catalog, question=question))
            m = re.search(r"\{.*\}", text or "", re.S)
            data = json.loads(m.group(0)) if m else {}
            qid = data.get("query_id")
            if qid in runtime.queries:
                args = data.get("args") if isinstance(data.get("args"), dict) else {}
                names = {p.name for p in runtime.queries[qid].params}
                return {"query_id": qid, "args": {k: v for k, v in args.items() if k in names}, "router": "llm"}
            if qid is None and m:
                return {"query_id": None, "args": {}, "router": "llm"}
        except Exception:  # noqa: BLE001 — LLM が使えなければキーワードで選ぶ
            pass
    qid, score, args = keyword_route(runtime, question)
    return {"query_id": qid, "args": args, "router": "keyword", "score": score}
