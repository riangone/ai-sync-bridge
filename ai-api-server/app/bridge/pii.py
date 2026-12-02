"""
PII マスキング (可逆/不可逆)。

用途は2つ:
  - LLM 送信前の可逆マスク : 文書・質問の PII を [PII_EMAIL_1] 等に置き換えて送り、回答を受けたら戻す
                             (GroundedAnswerer。profile の pii.mask_llm)
  - 外部への出口の不可逆マスク : MCP tools/call の結果、A2A で Peer に返す成果物
                             (pii.mask_mcp / pii.mask_a2a)。置換表は捨てるので外部からは戻せない

検出対象(誤検知を減らすため数値系は検査桁で裏を取る):
  EMAIL    : メールアドレス
  CARD     : 13〜19桁 + Luhn 検査
  MYNUMBER : 12桁 + マイナンバー検査用数字(「個人番号/マイナンバー」ラベル付きは検査なしで対象)
  PHONE    : 日本の電話番号(0 始まり 10〜11桁 / +81)
  POSTAL   : 〒 または「郵便番号」ラベル付きの郵便番号
  ADDRESS  : 都道府県で始まり市区町村と番地を含む住所 / 「住所・所在地」ラベルの値
  NAME     : 「氏名・名前・顧客名・担当者」等のラベルの値 / 敬称(様・さん・殿・氏)の前の漢字氏名
  FIELD    : profile の pii.fields に列挙した列名の値(構造化データ。mask_obj)

全角数字・全角ハイフンも対象。同じ値は同じ Masker 内で常に同じプレースホルダになる。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_D = "[0-9０-９]"
_SEP = "[-‐−－ー 　]"
# 数値系ルールの境界: 英字に接した数字列(16進 ID・ハッシュ・型番)は個人情報とみなさない
_NB = "0-9０-９A-Za-z_"
_TO_ASCII = str.maketrans("０１２３４５６７８９", "0123456789")

_PREFS = (
    "北海道|東京都|大阪府|京都府|青森県|岩手県|宮城県|秋田県|山形県|福島県|茨城県|栃木県|群馬県|埼玉県|"
    "千葉県|神奈川県|新潟県|富山県|石川県|福井県|山梨県|長野県|岐阜県|静岡県|愛知県|三重県|滋賀県|兵庫県|"
    "奈良県|和歌山県|鳥取県|島根県|岡山県|広島県|山口県|徳島県|香川県|愛媛県|高知県|福岡県|佐賀県|長崎県|"
    "熊本県|大分県|宮崎県|鹿児島県|沖縄県"
)
_STOP_CHARS = r"\s、,，。;；「」『』()（）\[\]<>/／|｜"
# 敬称の前に来ても人名ではない語
_NAME_STOPWORDS = frozenset({
    "顧客", "担当", "担当者", "皆", "皆様", "各位", "先方", "御社", "貴社", "弊社", "当社", "利用者", "管理者",
    "取引先", "仕入先", "得意先", "代表", "代表者", "責任者", "購入者", "契約者", "申込者", "会員", "関係者",
})


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s.translate(_TO_ASCII))


def _luhn_ok(s: str) -> bool:
    d = _digits(s)
    if not 13 <= len(d) <= 19 or len(set(d)) == 1:
        return False
    total = 0
    for i, ch in enumerate(reversed(d)):
        n = int(ch)
        if i % 2 == 1:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def mynumber_ok(s: str) -> bool:
    """個人番号の検査用数字(総務省令の算式)。"""
    d = _digits(s)
    if len(d) != 12 or len(set(d)) == 1:
        return False
    body, check = d[:11], int(d[11])
    total = 0
    for n in range(1, 12):  # n=1 が検査用数字の直前の桁
        p = int(body[11 - n])
        q = n + 1 if n <= 6 else n - 5
        total += p * q
    r = total % 11
    return check == (0 if r <= 1 else 11 - r)


def _phone_ok(s: str) -> bool:
    d = _digits(s)
    if d.startswith("81") and s.lstrip().startswith("+"):
        return 11 <= len(d) <= 12
    return d.startswith("0") and 10 <= len(d) <= 11


def _address_ok(s: str) -> bool:
    return bool(re.search("[市区町村郡]", s)) and bool(re.search(f"{_D}|丁目|番地|番|号", s))


def _name_ok(s: str) -> bool:
    return s not in _NAME_STOPWORDS


@dataclass(frozen=True)
class _Rule:
    kind: str
    pattern: re.Pattern[str]
    group: int | str = 0  # 置換する部分(ラベル付きパターンは値だけ置換する)
    check: Any = None


# 適用順: 特異性の高いもの → 低いもの(先に置換された箇所は [PII_...] になり後続に当たらない)
_RULES: tuple[_Rule, ...] = (
    _Rule("EMAIL", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    _Rule("MYNUMBER", re.compile(
        rf"(?:個人番号|マイナンバー)\s*[:：]?\s*(?P<v>{_D}{{4}}{_SEP}?{_D}{{4}}{_SEP}?{_D}{{4}})(?!{_D})"), "v"),
    _Rule("CARD", re.compile(rf"(?<![{_NB}])(?:{_D}{_SEP}?){{12,18}}{_D}(?![{_NB}])"), 0, _luhn_ok),
    _Rule("MYNUMBER", re.compile(rf"(?<![{_NB}])(?:{_D}{{4}}{_SEP}?){{2}}{_D}{{4}}(?![{_NB}])"), 0, mynumber_ok),
    _Rule("PHONE", re.compile(
        rf"(?<![{_NB}\-－])(?:\+81{_SEP}?|[0０]){_D}{{0,4}}(?:{_SEP}|[(（]){_D}{{1,4}}(?:{_SEP}|[)）]){_D}{{3,4}}(?![{_NB}])"
        rf"|(?<![{_NB}])[0０]{_D}{{9,10}}(?![{_NB}])"), 0, _phone_ok),
    _Rule("POSTAL", re.compile(rf"(?:〒|郵便番号\s*[:：]?)\s*(?P<v>{_D}{{3}}[-‐−－ー]?{_D}{{4}})(?!{_D})"), "v"),
    _Rule("ADDRESS", re.compile(rf"(?:住所|所在地|送付先)\s*[:：]\s*(?P<v>[^\n、,，;；|｜/／\[\]]{{4,80}}?)(?=\s*(?:[\n、,，;；|｜/／]|$))"), "v"),
    _Rule("ADDRESS", re.compile(rf"(?:{_PREFS})[^{_STOP_CHARS}]{{2,60}}"), 0, _address_ok),
    _Rule("NAME", re.compile(
        rf"(?:氏名|お名前|名前|顧客名|契約者名?|担当者名?|代表者名?|申込者名?|患者名|社員名|フリガナ)\s*[:：]\s*"
        rf"(?P<v>[^{_STOP_CHARS}\d]{{1,20}}(?:[ 　][^{_STOP_CHARS}\d]{{1,20}})?)"), "v"),
    _Rule("NAME", re.compile(r"(?P<v>[一-龥々]{2,6})(?=様|さん|殿|氏(?![名族]))"), "v", _name_ok),
)


_ID_KEYS = frozenset({
    "audit_id", "retrieval_audit_id", "trace_id", "hash", "content_hash", "seq", "messageId", "taskId",
    "contextId", "artifactId", "kind", "role", "source", "entity", "ref", "query_id", "id",
})


@dataclass
class PiiMasker:
    """1リクエスト分の可逆マスク表。"""

    fields: frozenset[str] = frozenset()
    _to_token: dict[str, str] = field(default_factory=dict)
    _to_raw: dict[str, str] = field(default_factory=dict)
    _counters: dict[str, int] = field(default_factory=dict)

    @property
    def masked_count(self) -> int:
        return len(self._to_raw)

    def _token(self, kind: str, raw: str) -> str:
        tok = self._to_token.get(raw)
        if tok is None:
            n = self._counters.get(kind, 0) + 1
            self._counters[kind] = n
            tok = f"[PII_{kind}_{n}]"
            self._to_token[raw] = tok
            self._to_raw[tok] = raw
        return tok

    def mask(self, text: str) -> str:
        if not text or not isinstance(text, str):
            return text
        out = text
        for rule in _RULES:
            def _repl(m: re.Match[str], r: _Rule = rule) -> str:
                whole = m.group(0)
                val = m.group(r.group)
                if not val or (r.check is not None and not r.check(val)):
                    return whole
                tok = self._token(r.kind, val.strip())
                start, end = m.start(r.group) - m.start(0), m.end(r.group) - m.start(0)
                return whole[:start] + tok + whole[end:]

            out = rule.pattern.sub(_repl, out)
        return out

    def mask_obj(self, obj: Any, _key: str | None = None) -> Any:
        """dict/list を再帰的にマスクする。pii.fields に挙げた列は値全体を FIELD として置換する。
        識別子・ハッシュ類のキー(_ID_KEYS)は触らない(監査照合やタスク追跡を壊さないため)。"""
        if isinstance(obj, dict):
            return {k: (v if str(k) in _ID_KEYS else self.mask_obj(v, str(k))) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.mask_obj(v, _key) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self.mask_obj(v, _key) for v in obj)
        if _key is not None and _key.lower() in self.fields and obj not in (None, ""):
            return self._token("FIELD", str(obj))
        if isinstance(obj, str):
            return self.mask(obj)
        return obj

    def unmask(self, text: str) -> str:
        if not text or not self._to_raw:
            return text
        # 長いトークンから戻す([PII_NAME_1] が [PII_NAME_10] の一部を壊さないように)
        out = text
        for tok in sorted(self._to_raw, key=len, reverse=True):
            out = out.replace(tok, self._to_raw[tok])
        return out


@dataclass(frozen=True)
class PiiPolicy:
    """profile の pii: ブロック。"""

    mask_llm: bool = False
    mask_mcp: bool = False
    mask_a2a: bool = False
    fields: frozenset[str] = frozenset()

    @classmethod
    def from_cfg(cls, cfg: dict | None, *, legacy_mask_llm: bool = False) -> "PiiPolicy":
        c = cfg or {}
        return cls(
            mask_llm=bool(c.get("mask_llm", legacy_mask_llm)),
            mask_mcp=bool(c.get("mask_mcp", False)),
            mask_a2a=bool(c.get("mask_a2a", False)),
            fields=frozenset(str(f).lower() for f in c.get("fields") or ()),
        )

    def masker(self) -> PiiMasker:
        return PiiMasker(fields=self.fields)
