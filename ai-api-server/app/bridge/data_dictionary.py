"""
データ辞書の下書き生成(FDE の現地作業の最初の 1 日を短くするための道具)。

レガシー導入で一番時間がかかるのは接続ではなく「この列は何か」「KBN=3 は何か」を知ること。
このモジュールはプロファイルに宣言した各エンティティを **読み取り専用のコネクタで** 読み、

  1. 列ごとの統計(型の推定・空率・異なり数・最小/最大・例)
  2. コード値らしい列(異なり数が少ない文字列列)の値の一覧と件数
  3. 旧システムのソースコード(COBOL/VB/SQL 等)の中で、その列名・コード値が出てくる箇所
  4. 用語集(bridge.yaml の glossary:)の下書き  — 先頭 = データ上の値、別名は空欄

を作る。別名は業務担当者に聞いて埋めるのが基本。LLM を渡した場合だけ、**コード値の一覧だけ**を
送って別名の候補を出させる(行データ・個人名は送らない)。候補は必ず人が確認してから使う。
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

# コード値とみなす列: 文字列で、異なり数がこれ以下かつ行数に対して十分少ない
CODE_MAX_DISTINCT = 20
CODE_MAX_RATIO = 0.5
_NUM = re.compile(r"^-?\d+(\.\d+)?$")
_DATE = re.compile(r"^\d{4}[-/]?\d{2}[-/]?\d{2}")
# 「C0016」「ORD1001」のような識別子(外部キー)。コード値ではないので用語集に載せない
_IDENT = re.compile(r"^[A-Za-z]{0,4}[-_]?\d{2,}$")
# 個人名・自由記述の可能性が高い列は値を辞書に載せない(列名で判定。導入先で足せる)
SENSITIVE_HINTS = ("name", "氏名", "名前", "address", "住所", "tel", "phone", "mail", "notes", "memo",
                   "備考", "kana", "representative", "contact", "person")


@dataclass
class ColumnProfile:
    name: str
    inferred_type: str
    non_null: int
    null_rate: float
    distinct: int
    min: Any = None
    max: Any = None
    examples: list[str] = field(default_factory=list)
    code_values: list[tuple[str, int]] | None = None   # コード値らしい列だけ
    identifier: bool = False                            # 全値が識別子の形(主キー/外部キー)
    in_text: bool = False                               # 検索本文に入っているか
    acl_ref: bool = False                               # ACL の $列 参照に使われているか
    sensitive: bool = False
    code_refs: list[str] = field(default_factory=list)  # ソースコード中の出現箇所 file:line

    def to_json(self) -> dict:
        d = dict(self.__dict__)
        if d["code_values"] is not None:
            d["code_values"] = [{"value": v, "count": c} for v, c in d["code_values"]]
        return d


def _infer_type(values: list[str]) -> str:
    if not values:
        return "empty"
    if all(_NUM.match(v) for v in values):
        return "number"
    if all(_DATE.match(v) for v in values):
        return "date"
    return "text"


def _is_sensitive(col: str) -> bool:
    c = col.lower()
    return any(h in c for h in SENSITIVE_HINTS)


def profile_rows(rows: list[dict], *, text_fields: tuple[str, ...] = (), acl: dict | None = None) -> list[ColumnProfile]:
    cols: list[str] = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    acl_cols = {v[1:] for v in (acl or {}).values() if isinstance(v, str) and v.startswith("$")}
    out: list[ColumnProfile] = []
    n = len(rows)
    for c in cols:
        vals = [str(r.get(c)).strip() for r in rows if r.get(c) not in (None, "") and str(r.get(c)).strip()]
        cnt = Counter(vals)
        t = _infer_type(vals)
        sensitive = _is_sensitive(c)
        cp = ColumnProfile(
            name=c, inferred_type=t, non_null=len(vals),
            null_rate=round(1 - len(vals) / n, 3) if n else 0.0, distinct=len(cnt),
            in_text=c in text_fields, acl_ref=c in acl_cols, sensitive=sensitive,
        )
        if vals and t in ("number", "date"):
            key = (lambda x: float(x)) if t == "number" else (lambda x: x)
            cp.min, cp.max = min(vals, key=key), max(vals, key=key)
        cp.identifier = bool(vals) and all(_IDENT.match(v) for v in vals)
        if cp.identifier:
            cp.inferred_type = "identifier"
        if not sensitive:
            cp.examples = [v[:40] for v, _ in cnt.most_common(3)]
        if (t == "text" and not sensitive and not cp.identifier and 1 < len(cnt) <= CODE_MAX_DISTINCT
                and len(cnt) <= max(2, CODE_MAX_RATIO * len(vals))):
            cp.code_values = sorted(cnt.items(), key=lambda x: (-x[1], x[0]))
        out.append(cp)
    return out


# ---------------------------------------------------------------- legacy source scan
SOURCE_EXTS = (".cbl", ".cob", ".cpy", ".bas", ".cls", ".frm", ".vb", ".sql", ".pls", ".pkb", ".rpg",
               ".rpgle", ".java", ".cs", ".py", ".php", ".js", ".asp", ".aspx", ".jsp", ".pl", ".txt")


def _read_text(path: str) -> list[str]:
    raw = open(path, "rb").read()
    for enc in ("utf-8", "cp932", "euc_jp", "latin-1"):
        try:
            return raw.decode(enc).splitlines()
        except UnicodeDecodeError:
            continue
    return []


def scan_source(source_dir: str, needles: list[str], *, max_hits: int = 5,
                max_files: int = 5000, max_bytes: int = 2_000_000) -> dict[str, list[str]]:
    """旧システムのソースから列名・コード値の出現箇所(相対パス:行)を集める。読むだけ。"""
    hits: dict[str, list[str]] = {n: [] for n in needles if n}
    # COBOL の項目名は「-」を含む(PROGRAM-ID)ので、「-」も語の一部として境界を判定する
    pats = {n: re.compile(rf"(?<![0-9A-Za-z_\-]){re.escape(n)}(?![0-9A-Za-z_\-])", re.I) for n in hits}
    seen = 0
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", ".venv", "__pycache__")]
        for fn in sorted(files):
            if not fn.lower().endswith(SOURCE_EXTS):
                continue
            p = os.path.join(root, fn)
            try:
                if os.path.getsize(p) > max_bytes:
                    continue
                lines = _read_text(p)
            except OSError:
                continue
            seen += 1
            rel = os.path.relpath(p, source_dir)
            for i, line in enumerate(lines, 1):
                for n, pat in pats.items():
                    if len(hits[n]) < max_hits and pat.search(line):
                        hits[n].append(f"{rel}:{i}: {line.strip()[:120]}")
            if seen >= max_files:
                return hits
    return hits


# ---------------------------------------------------------------- LLM alias proposal
ALIAS_PROMPT = """あなたは日本企業の業務システムの用語に詳しいアシスタントです。
次は業務システムのある列に入っているコード値の一覧です。業務担当者がチャットでこの値を指すときに
使いそうな言い換え(同義語・口語・活用形)を、各値について最大5個まで挙げてください。
推測で業務上の意味を変えないこと。JSON のみを返してください: {{"値": ["言い換え", ...], ...}}

エンティティ: {entity}  列: {column}
値: {values}
"""


def _parse_alias_json(text: str) -> dict[str, list[str]]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}
    out: dict[str, list[str]] = {}
    for k, v in data.items() if isinstance(data, dict) else []:
        if isinstance(v, list):
            out[str(k)] = [str(x).strip() for x in v if str(x).strip() and str(x).strip() != str(k)][:5]
    return out


async def propose_aliases(complete, entity: str, column: str, values: list[str]) -> dict[str, list[str]]:
    """コード値(だけ)を LLM に渡して別名の候補を得る。失敗したら空(下書きは別名なしで出る)。"""
    try:
        text = await complete(ALIAS_PROMPT.format(entity=entity, column=column, values=", ".join(values)))
    except Exception:  # noqa: BLE001
        return {}
    allowed = set(values)
    return {k: v for k, v in _parse_alias_json(text).items() if k in allowed}


# ---------------------------------------------------------------- build
@dataclass
class EntityDictionary:
    source: str
    entity: str
    label: str | None
    rows: int
    columns: list[ColumnProfile]
    error: str | None = None

    def to_json(self) -> dict:
        return {"source": self.source, "entity": self.entity, "label": self.label, "rows": self.rows,
                "error": self.error, "columns": [c.to_json() for c in self.columns]}


async def build_dictionary(runtime, *, source_dir: str | None = None, complete=None,
                           max_rows: int = 50000) -> dict:
    """runtime(BridgeRuntime)の sources を読み取り専用で走査して辞書を作る。索引・カーソルは触らない。"""
    entities: list[EntityDictionary] = []
    for sname, src in runtime.sources.items():
        for spec in src.entities:
            try:
                res = await src.connector.fetch(spec, None)  # cursor=None: 全件(読み取りのみ)
                rows = res.rows[:max_rows]
                cols = profile_rows(rows, text_fields=spec.text_fields, acl=spec.acl)
                entities.append(EntityDictionary(sname, spec.name, spec.label, len(rows), cols))
            except Exception as e:  # noqa: BLE001
                entities.append(EntityDictionary(sname, spec.name, spec.label, 0, [], f"{type(e).__name__}: {e}"))

    if source_dir:
        needles: list[str] = []
        for ed in entities:
            for c in ed.columns:
                needles.append(c.name)
                for v, _ in c.code_values or []:
                    if len(v) >= 2:
                        needles.append(v)
        refs = scan_source(source_dir, sorted(set(needles)))
        for ed in entities:
            for c in ed.columns:
                c.code_refs = list(refs.get(c.name, []))
                for v, _ in c.code_values or []:
                    c.code_refs += [f"[{v}] {h}" for h in refs.get(v, [])[:2]]

    glossary: list[dict] = []
    seen_values: set[str] = set()
    for ed in entities:
        for c in ed.columns:
            if not c.code_values or not c.in_text:
                continue  # 検索本文に入っていない列は用語集に載せても効かない
            values = [v for v, _ in c.code_values]
            aliases = await propose_aliases(complete, ed.entity, c.name, values) if complete else {}
            for v in values:
                if v in seen_values:
                    continue
                seen_values.add(v)
                glossary.append({"value": v, "aliases": aliases.get(v, []), "where": f"{ed.entity}.{c.name}",
                                 "proposed_by": "llm" if aliases.get(v) else None})
    return {"entities": [e.to_json() for e in entities], "glossary_draft": glossary,
            "llm_used": bool(complete)}


def glossary_yaml(draft: list[dict]) -> str:
    """bridge.yaml の glossary: にそのまま貼れる形。別名が空の値は人が埋める前提でコメントにする。"""
    lines = ["# 用語集の下書き(先頭 = データ上の値)。別名は業務担当者と確認して埋める。",
             "# LLM 提案(proposed_by: llm)は未確認の候補。確認後に # を外して使う。",
             "glossary:"]
    for g in draft:
        if g["aliases"]:
            terms = ", ".join([g["value"], *g["aliases"]])
            lines.append(f"  # - [{terms}]   # {g['where']} (LLM 提案・要確認)")
        else:
            lines.append(f"  # - [{g['value']}, ]   # {g['where']} 別名を記入")
    return "\n".join(lines) + "\n"


def to_markdown(d: dict) -> str:
    out = ["# データ辞書(自動生成の下書き)", "",
           "読み取り専用コネクタで取得した値から作成。**意味の欄は業務担当者への確認で埋める。**",
           "個人名・住所・自由記述と思われる列は値を載せていない。", ""]
    for e in d["entities"]:
        out.append(f"## {e['entity']}({e['label'] or '-'}) — {e['source']} / {e['rows']} 行")
        if e["error"]:
            out += [f"取得失敗: `{e['error']}`", ""]
            continue
        out += ["", "| 列 | 型 | 空率 | 異なり | 範囲/例 | 検索本文 | ACL | 意味(要確認) |",
                "|---|---|---|---|---|---|---|---|"]
        for c in e["columns"]:
            rng = f"{c['min']} 〜 {c['max']}" if c["min"] is not None else ", ".join(c["examples"]) or "(非表示)"
            out.append(f"| {c['name']} | {c['inferred_type']} | {c['null_rate']:.0%} | {c['distinct']} | "
                       f"{rng} | {'○' if c['in_text'] else ''} | {'$参照' if c['acl_ref'] else ''} | |")
        for c in e["columns"]:
            if c["code_values"]:
                vals = ", ".join(f"{x['value']}({x['count']})" for x in c["code_values"])
                out += ["", f"**{c['name']} のコード値**: {vals}"]
            if c["code_refs"]:
                out += ["", f"<details><summary>{c['name']} の旧ソース内の出現箇所</summary>", ""]
                out += [f"- `{r}`" for r in c["code_refs"]]
                out += ["", "</details>"]
        out.append("")
    return "\n".join(out)
