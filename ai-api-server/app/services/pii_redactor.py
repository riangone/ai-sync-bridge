"""
基礎 PII (個人情報) 脱敏モジュール。

外部 LLM への送信前(outbound)や応答返却時(output)に、個人情報らしき文字列を
マスクする。業務データ(金額・日付・URL・バージョン番号・注文ID等)を壊さないよう、
形式が明確なパターンおよび Luhn 検証(クレジットカード)を用いる。
"""
from __future__ import annotations

import re

# メールアドレス
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+\-])"
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9._%+\-])"
)

# 日本の電話番号 (携帯 070/080/090、フリーダイヤル 0120/0800、固定電話 0X-XXXX-XXXX、+81)
_JP_PHONE_RE = re.compile(
    r"(?<![\d-])"
    r"(?:"
    r"\+81[-\s]?(?:[789]0|[1-9]\d{0,3})[-\s]?\d{1,4}[-\s]?\d{4}"
    r"|0(?:70|80|90)[-\s]?\d{4}[-\s]?\d{4}"
    r"|0120[-\s]?\d{3}[-\s]?\d{3}"
    r"|0800[-\s]?\d{3}[-\s]?\d{4}"
    r"|0[1-9]\d{0,3}-\d{1,4}-\d{4}"
    r")"
    r"(?!\d)"
)

# 日本のマイナンバー (12桁)。誤検知を避けるため、明示的なキーワード近傍の12桁のみ対象にする。
_MYNUMBER_RE = re.compile(
    r"((?:マイナンバー|個人番号|my\s*number)\s*[:：=]?\s*)"
    r"(?:\d{4}[-\s]?\d{4}[-\s]?\d{4})",
    re.IGNORECASE,
)

# クレジットカード番号候補 (13〜19桁、ハイフン/スペース区切り可)。Luhn チェックで絞り込む。
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse_digits = digits[::-1]
    for i, ch in enumerate(reverse_digits):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _replace_card(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"[ -]", "", raw)
    # すべて同じ数字(0000-0000-0000-0000等)は実カード番号ではない
    if len(set(digits)) <= 1:
        return raw
    if _luhn_valid(digits):
        return "[CREDIT_CARD]"
    return raw


def redact_pii(text: str) -> str:
    """テキスト中の PII(メール・電話番号・マイナンバー・クレジットカード番号)を伏せ字にする。"""
    if not text:
        return text
    text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _MYNUMBER_RE.sub(r"\1[MYNUMBER]", text)
    text = _CARD_CANDIDATE_RE.sub(_replace_card, text)
    text = _JP_PHONE_RE.sub("[PHONE]", text)
    return text


def redact_pii_in_messages(messages: list[dict] | None) -> list[dict]:
    """チャット履歴(role/content 辞書のリスト)の content に PII 脱敏を適用したコピーを返す。"""
    if not messages:
        return []
    out: list[dict] = []
    for msg in messages:
        copied = dict(msg)
        content = copied.get("content")
        if isinstance(content, str):
            copied["content"] = redact_pii(content)
        out.append(copied)
    return out
