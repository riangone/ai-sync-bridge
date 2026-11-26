"""
外付け層(aisb_embed.host)が「いまの利用者」をサイドバーへ渡すためのアダプタ。

実システムなら既存ログインのセッションや SSO ヘッダを読む部分。ERP デモでは旧システムの
ロール入口(demo_roles)が発行した署名付き Cookie を、旧システムの公開済みオブジェクト
(main.roles)経由で読むだけで、旧システムのコードは変えない。

どの AI パネルを表示するか(panels)は AI 側の関心なので、旧システムの Persona ではなく
bridge.yaml の demo.personas[].panels からここで引く。表示の制御であり、権限判定は Bridge が行う。
"""
from __future__ import annotations

from pathlib import Path

import yaml

_BRIDGE_YAML = Path(__file__).with_name("bridge.yaml")
_panels: dict[str, list[str]] | None = None


def _panels_of(persona_id: str) -> list[str]:
    global _panels
    if _panels is None:
        profile = yaml.safe_load(_BRIDGE_YAML.read_text(encoding="utf-8")) or {}
        _panels = {
            p["id"]: list(p.get("panels") or ["bridge"])
            for p in ((profile.get("demo") or {}).get("personas") or [])
        }
    return _panels.get(persona_id, ["bridge"])


def current(request) -> dict | None:
    from main import roles  # 旧システムが起動済みであること(host が先に import する)

    # 旧システムのミドルウェアを通った応答では request.state に載っている。
    # 外付け層が自分で返すページ(/ai-panel)では Cookie から読む。
    persona = roles.current(request) or roles.persona_from_cookie(request)
    if persona is None:
        return None
    return {"id": persona.id, "label": persona.label, "note": persona.note, "panels": _panels_of(persona.id)}
