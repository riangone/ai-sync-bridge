"""
PII 可逆脱敏器 (Reversible PII Masker)。

在将业务文档与用户提问发送给外部/本地 LLM 之前，将敏感个人信息替换为确定性占位符
(如 [PII_EMAIL_1], [PII_PHONE_1])；收到 LLM 回答后再按本次会话映射表还原。
同一文本在同一 Masker 实例内始终映射到同一占位符，保证 LLM 能正确关联跨文档实体。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# 按匹配优先级排列（先长/高特异性模式，后通用模式）
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    # 日本携帯・固定電話 (例: 090-1234-5678, 03-1234-5678, +81-90-1234-5678)
    ("PHONE", re.compile(r"(?:\+81[-\s]?\d{1,4}|\b0\d{1,4})[-\s]?\d{1,4}[-\s]?\d{3,4}\b")),
    # クレジットカード番号 (16桁ハイフン/スペース区切り)
    ("CARD", re.compile(r"\b(?:\d{4}[-\s]){3}\d{4}\b")),
    # マイナンバー (12桁連続、前後に数字なし)
    ("MYNUMBER", re.compile(r"(?<!\d)\d{4}[-\s]?\d{4}[-\s]?\d{4}(?!\d)")),
)


@dataclass
class PiiMasker:
    """单次请求生命周期内的可逆脱敏映射器。"""

    _to_token: dict[str, str] = field(default_factory=dict)
    _to_raw: dict[str, str] = field(default_factory=dict)
    _counters: dict[str, int] = field(default_factory=dict)

    @property
    def masked_count(self) -> int:
        return len(self._to_raw)

    def mask(self, text: str) -> str:
        if not text:
            return text
        out = text
        for kind, pat in _PATTERNS:
            def _repl(m: re.Match[str], _kind: str = kind) -> str:
                raw = m.group(0)
                tok = self._to_token.get(raw)
                if tok is None:
                    n = self._counters.get(_kind, 0) + 1
                    self._counters[_kind] = n
                    tok = f"[PII_{_kind}_{n}]"
                    self._to_token[raw] = tok
                    self._to_raw[tok] = raw
                return tok

            out = pat.sub(_repl, out)
        return out

    def unmask(self, text: str) -> str:
        if not text or not self._to_raw:
            return text
        out = text
        for tok, raw in self._to_raw.items():
            out = out.replace(tok, raw)
        return out
