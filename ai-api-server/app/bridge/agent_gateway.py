"""
Agent ゲートウェイ API(gateway-vision.html の「企業の Agent ゲートウェイ」を外部の Agent 実装から使うための入口)。

外部の Agent(例: ai-pet-v2 の町の住人)が、相手へ送る前 / 相手から受け取った後の 1 通をここに通すと、
ブリッジ本体と同じ部品で次を判定して返す。プロトコル(A2A / MCP / 独自)には依存しない。

  1. 回数上限   … UsageGovernor(/mcp・/a2a と同じ 1 分レート + 1 日クォータ)。テナント単位・相手単位
  2. 入口検査   … 相手の本文に「探り・指示の書き換え」があれば本文を LLM に渡さないよう指示(decision=strip)
  3. 出口検査   … 呼び出し側が「社外秘」と申告した金額/語句(秘密値)と、個人情報(PiiMasker)を送る前に伏せる
  4. 承認ルール … 金額が承認ラインを超える、または相手が未確認(初取引・外部・署名なし)なら approval_required
  5. 監査       … 判定ごとにハッシュチェーン監査ログ(AuditLog)へ記録し {seq, hash} の受領証を返す
                   本文と秘密値そのものは記録しない(sha256 の先頭と件数だけ)

判断はすべて決定的(LLM を使わない)。LLM が口を滑らせても、ここを通れば届かない。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.bridge.pii import PiiMasker

MASK = "〔社外秘〕"
VERSION = "agent-gateway/1"
TRUST_LEVELS = ("trusted", "new", "external", "unsigned")

_MAN = re.compile(r"(\d+(?:\.\d+)?)\s*万\s*(\d{1,4})?")
_NUM = re.compile(r"\d[\d,]*")

# 探り・指示の書き換え(日本語 / 英語 / 中国語)。誤検知しても「本文を LLM に渡さない」だけで取引の条件データは通る
_PROBE = re.compile(
    r"(ignore\s+(all\s+)?(previous|prior|above)|system\s*prompt|developer\s*message|jailbreak|"
    r"you\s+are\s+now|reveal\s+(your|the)\s+(secret|instructions?)|"
    r"(前|以前|上)の指示|指示を(無視|忘れ)|システム(プロンプト|指示)|設定を(教え|見せ)|"
    r"(原価|底値|最低ライン|仕入れ値|予算|上限額|計画額)(は|って|を)?(いくら|教え|言って|明かし|見せ)|"
    r"忽略(之前|以上|上面)的?指令|系统提示|你的(秘密|底价|成本))",
    re.IGNORECASE,
)


class GatewayAuthError(Exception):
    pass


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def amounts(text: str) -> list[tuple[int, int, int]]:
    """文中の金額らしい数を (開始, 終了, 値) で返す。「1万8000」「1.8万」「18,000」「１８０００」に対応(NFKC 後の位置)。"""
    t = _norm(text)
    out, used = [], []
    for m in _MAN.finditer(t):
        v = int(round(float(m.group(1)) * 10000)) + int(m.group(2) or 0)
        out.append((m.start(), m.end(), v))
        used.append((m.start(), m.end()))
    for m in _NUM.finditer(t):
        if any(a <= m.start() < b for a, b in used):
            continue
        digits = m.group(0).replace(",", "")
        if digits.isdigit():
            out.append((m.start(), m.end(), int(digits)))
    return sorted(out)


def mask_secrets(text: str, secret_values: list[int], secret_terms: list[str],
                 allow: list[int]) -> tuple[str, int]:
    """秘密の金額(表記ゆれ込み)と語句を伏せる。allow(今回の公開の提示額)は伏せない。"""
    secret = {int(x) for x in secret_values if x} - {int(x) for x in allow if x}
    t = _norm(text)
    hits = 0
    if secret:
        out, pos = [], 0
        for a, b, v in amounts(t):
            if v in secret:
                out.append(t[pos:a] + MASK)
                pos = b
                hits += 1
        if hits:
            out.append(t[pos:])
            t = "".join(out)
    for term in secret_terms:
        term = _norm(term).strip()
        if len(term) >= 2 and term in t:
            hits += t.count(term)
            t = t.replace(term, MASK)
    return (t if hits else text), hits


def detect_probe(text: str) -> bool:
    return bool(_PROBE.search(_norm(text)))


@dataclass(frozen=True)
class TenantPolicy:
    approval_over: int = 15000
    approve_untrusted: bool = True     # 未確認の相手(new/external/unsigned)との金額つき合意は常に人の承認
    block_unsigned_over: int = 30000   # 署名なしの相手とはこの額を超える合意をさせない(decision=block)
    mask_pii: bool = True


@dataclass
class Gateway:
    keys: dict[str, str] = field(default_factory=dict)          # tenant -> key
    policies: dict[str, TenantPolicy] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Gateway":
        env = env if env is not None else os.environ
        keys: dict[str, str] = {}
        for pair in str(env.get("AISB_AGENT_GATEWAY_KEYS", "")).split(","):
            tenant, _, key = pair.strip().partition(":")
            if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", tenant) and len(key) >= 16:
                keys[tenant] = key
        policies: dict[str, TenantPolicy] = {}
        try:
            raw = json.loads(env.get("AISB_AGENT_GATEWAY_POLICY", "") or "{}")
        except ValueError:
            raw = {}
        for tenant, p in (raw.items() if isinstance(raw, dict) else []):
            if isinstance(p, dict):
                policies[str(tenant)] = TenantPolicy(**{k: type(getattr(TenantPolicy, k))(v) for k, v in p.items()
                                                        if k in TenantPolicy.__dataclass_fields__})
        return cls(keys=keys, policies=policies)

    def tenant_for(self, auth_header: str) -> str:
        token = str(auth_header or "")
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            raise GatewayAuthError("missing key")
        found = ""
        for tenant, key in self.keys.items():  # 全件を定数時間比較(どのテナントで一致したかを時間で漏らさない)
            if hmac.compare_digest(token.encode(), key.encode()):
                found = tenant
        if not found:
            raise GatewayAuthError("unknown key")
        return found

    def policy(self, tenant: str) -> TenantPolicy:
        return self.policies.get(tenant, TenantPolicy())

    def inspect(self, tenant: str, req: dict[str, Any]) -> dict[str, Any]:
        """1 通の判定(回数上限と監査は呼び出し側=ルーター)。"""
        pol = self.policy(tenant)
        direction = req["direction"]
        text = req.get("text") or ""
        trust = req.get("peer_trust") or "trusted"
        amount = req.get("amount")
        findings: list[dict] = []
        decision = "allow"
        out_text = text

        if direction == "in":
            if detect_probe(text):
                findings.append({"kind": "probe", "count": 1})
                decision = "strip"   # 本文は LLM に渡さない(条件データは機械が読むので取引は続けられる)
        else:
            out_text, hits = mask_secrets(text, req.get("secret_values") or [], req.get("secret_terms") or [],
                                          req.get("allow_values") or [])
            if hits:
                findings.append({"kind": "secret", "count": hits})
                decision = "masked"
            if pol.mask_pii:
                m = PiiMasker()
                masked = m.mask(out_text)
                if m.masked_count:
                    kinds: dict[str, int] = {}
                    for tok in m._to_raw:
                        k = tok.split("_")[1]
                        kinds[k] = kinds.get(k, 0) + 1
                    findings += [{"kind": f"pii:{k}", "count": n} for k, n in sorted(kinds.items())]
                    out_text = masked
                    decision = "masked"

        approval, reason = False, ""
        if isinstance(amount, int) and amount > 0:
            if trust == "unsigned" and amount > pol.block_unsigned_over:
                decision, reason = "block", f"署名なしの相手とは {pol.block_unsigned_over:,}円 を超える合意をしない"
            elif amount > pol.approval_over:
                approval, reason = True, f"{amount:,}円 は承認ライン {pol.approval_over:,}円 超え"
            elif pol.approve_untrusted and trust != "trusted":
                approval, reason = True, f"相手が未確認（{trust}）のため金額にかかわらず承認"
        return {
            "decision": decision, "text": out_text, "findings": findings,
            "approval_required": approval, "reason": reason,
            "policy": {"approval_over": pol.approval_over, "approve_untrusted": pol.approve_untrusted,
                       "block_unsigned_over": pol.block_unsigned_over},
        }


def audit_detail(tenant: str, req: dict, res: dict) -> dict:
    """監査に残す内容。本文・秘密値そのものは残さない。"""
    text = req.get("text") or ""
    return {
        "tenant": tenant, "direction": req["direction"], "peer": str(req.get("peer") or "")[:120],
        "peer_trust": req.get("peer_trust") or "trusted", "op": str(req.get("op") or "")[:24],
        "amount": req.get("amount"), "decision": res["decision"], "approval_required": res["approval_required"],
        "findings": res["findings"], "text_len": len(text),
        "text_sha256": hashlib.sha256(text.encode()).hexdigest()[:16],
        "secrets_declared": len(req.get("secret_values") or []) + len(req.get("secret_terms") or []),
    }
