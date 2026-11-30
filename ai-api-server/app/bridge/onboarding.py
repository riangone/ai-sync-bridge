"""
Onboarding Wizard サービス:
既存のレガシーシステムを UI ウィザードから安全に接続・マッピング・試走(Dry-Run)・
bridge.yaml 反映(ホットリロード)するためのステートレスな検証・生成層。

不変条件:
  - Step 1〜4 (probe / preview / dry_run) は本番 BridgeStore / Retriever を一切書き換えない。
  - ${ENV_VAR} プレースホルダは YAML 出力時に展開前の形で保持し、平文シークレットを書き込まない。
  - publish 時は既存の bridge.yaml を .bak にバックアップしてからアトミック置換する。
"""
from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import yaml

from app.bridge.acl import Principal, can_read
from app.bridge.connectors import build_connector
from app.bridge.models import EntitySpec, content_hash
from app.bridge.retriever import Retriever
from app.bridge.runtime import BridgeRuntime, _entity_from_cfg, _expand_env
from app.bridge.store import DocRecord


SANDBOX_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "erp_sqlite_employee",
        "label": "デモ ERP (SQLite) - 従業員マスタ",
        "description": "既存デモ ERP の SQLite DB に読み取り専用接続し、部署別 ACL 付きで従業員を取り込む構成",
        "source": {
            "name": "legacy_db_wizard",
            "type": "sql",
            "config": {"dsn": "sqlite:///${AISB_LEGACY_DB_PATH:-../demo-legacy-system/erp.db}"},
        },
        "entity": {
            "name": "Employee",
            "pk": "Id",
            "title": "Name",
            "label": "従業員 社員",
            "text": ["Name", "Department", "Position", "HireDate"],
            "acl": {"tenant": "acme", "roles": ["hr", "manager"], "depts": "$Department"},
            "options": {
                "query": (
                    "SELECT json_extract(value,'$.Id') AS Id, "
                    "json_extract(value,'$.Name') AS Name, "
                    "json_extract(value,'$.Department') AS Department, "
                    "json_extract(value,'$.Position') AS Position, "
                    "json_extract(value,'$.HireDate') AS HireDate "
                    "FROM employees"
                )
            },
        },
        "sample_query": "経理部の従業員",
    },
    {
        "id": "erp_fixed_shipment",
        "label": "夜間バッチ固定長 (cp932) - 出荷データ",
        "description": "日本のレガシー帳票出力(Shift_JIS 固定長テキスト)をバイト位置指定で取り込む構成",
        "source": {
            "name": "legacy_files_wizard",
            "type": "file",
            "config": {
                "base_dir": "${AISB_LEGACY_EXPORT_DIR:-../demo-legacy-system/aisb_profile/legacy_exports}",
                "encoding": "cp932",
            },
        },
        "entity": {
            "name": "Shipment",
            "pk": "ShipNo",
            "title": "ShipNo",
            "label": "出荷",
            "text": ["ShipDate", "CustomerName", "ItemName", "Qty", "Dept"],
            "acl": {"tenant": "acme", "roles": ["sales"], "depts": "$Dept"},
            "options": {
                "path": "shipments_fixed.txt",
                "format": "fixed",
                "skip_lines": 1,
                "columns": [
                    {"name": "ShipNo", "start": 0, "length": 10},
                    {"name": "ShipDate", "start": 10, "length": 8},
                    {"name": "CustomerName", "start": 18, "length": 20},
                    {"name": "ItemName", "start": 38, "length": 30},
                    {"name": "Qty", "start": 68, "length": 6},
                    {"name": "Dept", "start": 74, "length": 12},
                ],
            },
        },
        "sample_query": "営業部の出荷",
    },
    {
        "id": "erp_http_customer",
        "label": "読み取り専用 HTTP 一覧API - 顧客マスタ",
        "description": "既存の GET /api/Customer/list を非侵襲で取り込む構成",
        "source": {
            "name": "legacy_api_wizard",
            "type": "http_list",
            "config": {"base_url": "${AISB_LEGACY_BASE_URL:-http://localhost:5010}"},
        },
        "entity": {
            "name": "Customer",
            "pk": "Id",
            "title": "Name",
            "label": "顧客 取引先",
            "text": ["Name", "NameKana", "Industry", "Address", "Notes"],
            "acl": {"tenant": "acme", "roles": ["sales", "accounting"]},
            "options": {},
        },
        "sample_query": "製造業の取引先",
    },
]

DEFAULT_PREVIEW_PERSONAS: list[dict[str, Any]] = [
    {"id": "admin", "label": "管理者 (全ロール)", "tenant": "acme", "roles": ["sales", "accounting", "purchasing", "hr", "dept:*"], "depts": []},
    {"id": "sales", "label": "営業担当 (営業部)", "tenant": "acme", "roles": ["sales"], "depts": ["営業部"]},
    {"id": "manager", "label": "経理課長 (経理部)", "tenant": "acme", "roles": ["accounting", "manager"], "depts": ["経理部"]},
    {"id": "hr", "label": "人事 (全部署)", "tenant": "acme", "roles": ["hr", "dept:*"], "depts": []},
    {"id": "other", "label": "別テナント (越境不可)", "tenant": "other-co", "roles": ["sales", "hr", "dept:*"], "depts": []},
]


def is_sandbox_config(source_type: str, config: dict[str, Any] | None) -> bool:
    """接続先が組み込み SANDBOX_TEMPLATES のいずれかと完全一致するか判定する (SSRF / 任意ファイル読取防止)。"""
    cfg = config or {}
    for tpl in SANDBOX_TEMPLATES:
        src = tpl.get("source") or {}
        if src.get("type") == source_type and (src.get("config") or {}) == cfg:
            return True
    return False


def is_sandbox_entity_safe(source_type: str, entity_cfg: dict[str, Any] | None) -> bool:
    """Sandbox モード時に entity options がベースディレクトリ外へ脱出しないことを検証する。"""
    if source_type != "file":
        return True
    opts = (entity_cfg or {}).get("options") or {}
    rel_path = opts.get("path")
    if not rel_path:
        return True
    p = Path(str(rel_path))
    if p.is_absolute() or ".." in p.parts:
        return False
    return True


def is_sandbox_source_safe(source_type: str, entities: list[dict[str, Any]] | None) -> bool:
    """Sandbox モード時に複数エンティティすべてが安全であることを検証する。"""
    return all(is_sandbox_entity_safe(source_type, e) for e in (entities or []))


_ENV_VAR_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)(?::-([^}]*))?\}")
_SENSITIVE_VAR_KEYWORDS = (
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "TOKEN",
    "API_KEY",
    "ADMIN_KEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
)
_CTRL_WS_RE = re.compile(r"[\r\n\x00-\x1f\x7f]+")


def _sanitize_single_line(raw: Any, default: str = "") -> str:
    """制御文字・改行を除去し、YAML コメントや単一行スカラーへのインジェクションを防ぐ。"""
    cleaned = _CTRL_WS_RE.sub(" ", str(raw if raw is not None else "")).strip()
    return cleaned or default


def extract_env_vars(text: str) -> list[tuple[str, str]]:
    """テキスト中の ${VAR_NAME} および ${VAR_NAME:-default_val} を出現順・重複除去で抽出する。"""
    seen: dict[str, int] = {}
    result: list[tuple[str, str]] = []
    for m in _ENV_VAR_RE.finditer(text or ""):
        var_name = m.group(1)
        default_val = m.group(2) if m.group(2) is not None else ""
        if var_name not in seen:
            seen[var_name] = len(result)
            result.append((var_name, default_val))
        elif default_val and not result[seen[var_name]][1]:
            result[seen[var_name]] = (var_name, default_val)
    return result


def _render_env_example(bridge_yaml: str) -> str:
    """bridge.yaml 内のプレースホルダから .env.example を生成する（実シークレットは一切出力しない）。"""
    detected = extract_env_vars(bridge_yaml)
    lines = [
        "# AI-Sync Bridge 環境変数テンプレート (.env.example)",
        "# このファイルを .env にコピーし、本番環境の接続情報・シークレットを設定してください。",
        "# 注意: .env ファイルは Git 管理対象に含めないでください。",
        "",
    ]
    if detected:
        lines.append("# --- bridge.yaml から自動検出された変数 ---")
        for var_name, default_val in detected:
            upper = var_name.upper()
            is_sensitive = any(k in upper for k in _SENSITIVE_VAR_KEYWORDS)
            if is_sensitive:
                lines.append(f"# {var_name}: シークレット値を本番環境で設定してください")
                lines.append(f"{var_name}=")
            elif default_val:
                lines.append(f"# デフォルト値: {default_val}")
                lines.append(f"{var_name}={default_val}")
            else:
                lines.append(f"# {var_name}: 本番環境の値を設定してください")
                lines.append(f"{var_name}=")
        lines.append("")
    else:
        lines.append("# bridge.yaml 内に ${ENV_VAR} プレースホルダは検出されませんでした。")
        lines.append("# 接続文字列や認証情報を環境変数化する場合は ${AISB_...} 記法を推奨します。")
        lines.append("")

    lines.extend([
        "# --- AI-Sync Bridge 共通設定 (任意) ---",
        "# 利用する AI プロバイダ (mock | openai | gemini | openai_compat | vllm | ollama | opencode)",
        "# AISB_AI_PROVIDER=mock",
        "# Bridge プロファイル YAML のパス",
        "# AISB_BRIDGE_PROFILE=./bridge.yaml",
        "# 閉域の OpenAI 互換推論サーバー (AISB_AI_PROVIDER=vllm|ollama|openai_compat のとき)",
        "# AISB_LLM_BASE_URL=http://127.0.0.1:11434/v1",
        "# AISB_LLM_MODEL=qwen2.5:7b",
        "# AISB_LLM_EMBED_MODEL=bge-m3   (省略時は擬似埋め込み + BM25)",
        "# AISB_LLM_API_KEY=             (vLLM/Ollama は通常不要)",
        "# クラウド LLM API キー (外部送信が許可されている場合のみ)",
        "# OPENAI_API_KEY=",
        "# GEMINI_API_KEY=",
        "# 管理 API 用キー (本番運用時は十分に長いランダム文字列を設定)",
        "# AISB_ADMIN_KEY=",
        "",
    ])
    return "\n".join(lines)


def _extract_entities_summary(bridge_yaml: str, source_cfg: dict[str, Any] | None) -> list[dict[str, str]]:
    """README_DEPLOY.md 用の設定済みエンティティ一覧を抽出する。"""
    items: list[dict[str, str]] = []
    if source_cfg and isinstance(source_cfg.get("entities"), list):
        src_name = str(source_cfg.get("name") or "")
        src_type = str(source_cfg.get("type") or "")
        for e in source_cfg["entities"]:
            if isinstance(e, dict):
                items.append({
                    "source": src_name,
                    "type": src_type,
                    "name": str(e.get("name") or ""),
                    "pk": str(e.get("pk") or ""),
                    "title": str(e.get("title") or e.get("pk") or ""),
                })
        if items:
            return items
    try:
        parsed = yaml.safe_load(bridge_yaml) or {}
        for s in parsed.get("sources") or []:
            if not isinstance(s, dict):
                continue
            src_name = str(s.get("name") or "")
            src_type = str(s.get("type") or "")
            for e in s.get("entities") or []:
                if isinstance(e, dict):
                    items.append({
                        "source": src_name,
                        "type": src_type,
                        "name": str(e.get("name") or ""),
                        "pk": str(e.get("pk") or ""),
                        "title": str(e.get("title") or e.get("pk") or ""),
                    })
    except Exception:
        pass
    return items


def _render_customer_docker_compose(
    *,
    sys_name: str,
    slug: str,
    target_url: str,
    public_domain: str,
    bridge_port: int,
    mount_mode: str,
    id_mode: str,
    tenant_default: str,
) -> str:
    """構造化 dict + yaml.safe_dump で顧客専用 docker-compose.yml を安全に生成する (YAML インジェクション防止)。"""
    safe_sys_name = _sanitize_single_line(sys_name, "Legacy System")
    safe_target_url = _sanitize_single_line(target_url, "http://127.0.0.1:5010")
    safe_public_domain = _sanitize_single_line(public_domain, "aisync.example.com")
    safe_mount_mode = _sanitize_single_line(mount_mode, "caddy_proxy")
    safe_id_mode = _sanitize_single_line(id_mode, "http_header")
    safe_tenant = _sanitize_single_line(tenant_default, "acme")
    safe_port = max(1, min(65535, int(bridge_port)))

    compose_obj: dict[str, Any] = {
        "services": {
            "aisb-bridge": {
                "image": "${AISB_BRIDGE_IMAGE:-aisb-bridge:latest}",
                "container_name": f"aisb-bridge-{slug}",
                "restart": "unless-stopped",
                "ports": [f"127.0.0.1:${{AISB_BRIDGE_PORT:-{safe_port}}}:5011"],
                "env_file": [".env"],
                "environment": {
                    "AISB_INSTANCE": slug,
                    "AISB_BRIDGE_PROFILE": "/app/config/bridge.yaml",
                    "AISB_DB_PATH": f"/data/aisb_{slug}.db",
                    "AISB_BRIDGE_DB_PATH": f"/data/bridge_{slug}.db",
                    "AISB_LEGACY_BASE_URL": safe_target_url,
                    "AISB_TENANT_DEFAULT": safe_tenant,
                    "AISB_IDENTITY_MODE": safe_id_mode,
                },
                "volumes": [
                    "./bridge.yaml:/app/config/bridge.yaml:ro",
                    f"aisb_data_{slug}:/data",
                ],
                "security_opt": ["no-new-privileges:true"],
                "labels": {
                    "aisb.system_name": safe_sys_name,
                    "aisb.slug": slug,
                    "aisb.mount_mode": safe_mount_mode,
                    "aisb.public_domain": safe_public_domain,
                },
            }
        },
        "volumes": {
            f"aisb_data_{slug}": {},
        },
    }
    header = (
        f"# AI-Sync Bridge Docker Compose — {safe_sys_name} (slug={slug})\n"
        "# bridge.yaml is mounted read-only (:ro) and bound to 127.0.0.1 by default.\n"
    )
    return header + yaml.safe_dump(compose_obj, allow_unicode=True, sort_keys=False, default_flow_style=False)


def _render_verify_script(slug: str, bridge_port: int) -> str:
    """顧客環境で即時実行できる軽量受け入れ検証スクリプト (verify.sh) を生成する。"""
    safe_port = max(1, min(65535, int(bridge_port)))
    return f"""#!/usr/bin/env bash
# AI-Sync Bridge On-Premise Quick Verification ({slug})
# Zero external dependencies: bash + curl + python3 only.
set -uo pipefail

BASE_URL="${{AISB_BASE_URL:-http://127.0.0.1:${{AISB_BRIDGE_PORT:-{safe_port}}}}}"
ADMIN_KEY="${{AISB_ADMIN_KEY:-${{AISB_BRIDGE_ADMIN_KEY:-}}}}"

if [[ -f "./.env" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${{line%$'\\r'}}"
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    if [[ "$line" =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]]; then
      k="${{BASH_REMATCH[1]}}"
      v="${{BASH_REMATCH[2]}}"
      v="${{v#\\"}}" ; v="${{v%\\"}}"
      v="${{v#\\'}}" ; v="${{v%\\'}}"
      if [[ -z "${{ADMIN_KEY}}" && ( "$k" == "AISB_ADMIN_KEY" || "$k" == "AISB_BRIDGE_ADMIN_KEY" ) && -n "$v" ]]; then
        ADMIN_KEY="$v"
      fi
      if [[ "$k" == "AISB_BRIDGE_PORT" && -n "$v" && -z "${{AISB_BASE_URL:-}}" ]]; then
        BASE_URL="http://127.0.0.1:${{v}}"
      fi
    fi
  done < "./.env"
fi

BASE_URL="${{BASE_URL%/}}"
PASS=0
FAIL=0
SKIP=0

echo "=== AI-Sync Bridge Verification ({slug}) -> $BASE_URL ==="

# 1. Health check
h_tmp="$(mktemp)"
h_code="$(curl -sS -o "$h_tmp" -w '%{{http_code}}' --max-time 5 "$BASE_URL/api/health" || echo 000)"
if [[ "$h_code" == "200" ]] && python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d.get('status')=='ok'" "$h_tmp" 2>/dev/null; then
  echo "[PASS] GET /api/health (HTTP 200)"
  PASS=$((PASS + 1))
else
  echo "[FAIL] GET /api/health (HTTP $h_code)"
  FAIL=$((FAIL + 1))
fi
rm -f "$h_tmp"

# 2. Bridge status
s_tmp="$(mktemp)"
if [[ -n "$ADMIN_KEY" ]]; then
  s_code="$(curl -sS -o "$s_tmp" -w '%{{http_code}}' --max-time 10 -H "X-AISB-Key: $ADMIN_KEY" "$BASE_URL/api/bridge/status" || echo 000)"
else
  s_code="$(curl -sS -o "$s_tmp" -w '%{{http_code}}' --max-time 10 "$BASE_URL/api/bridge/status" || echo 000)"
fi
if [[ "$s_code" == "200" ]] && python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print('  sources:', len(d.get('sources') or []), 'indexed_docs:', d.get('indexed_docs', 0))" "$s_tmp" 2>/dev/null; then
  echo "[PASS] GET /api/bridge/status (HTTP 200)"
  PASS=$((PASS + 1))
elif [[ -z "$ADMIN_KEY" && ( "$s_code" == "401" || "$s_code" == "403" ) ]]; then
  echo "[SKIP] GET /api/bridge/status (HTTP $s_code; set AISB_ADMIN_KEY to inspect)"
  SKIP=$((SKIP + 1))
else
  echo "[FAIL] GET /api/bridge/status (HTTP $s_code)"
  FAIL=$((FAIL + 1))
fi
rm -f "$s_tmp"

# 3. Unauthenticated sync boundary probe
p_code="$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 5 -X POST -H 'Content-Type: application/json' -d '{{}}' "$BASE_URL/api/bridge/sync" || echo 000)"
if [[ "$p_code" == "401" || "$p_code" == "403" ]]; then
  echo "[PASS] Security boundary: unauthenticated /api/bridge/sync rejected (HTTP $p_code)"
  PASS=$((PASS + 1))
else
  echo "[FAIL] Security boundary: /api/bridge/sync returned HTTP $p_code (expected 401/403)"
  FAIL=$((FAIL + 1))
fi

# 4. Audit hash chain verification
if [[ -n "$ADMIN_KEY" ]]; then
  a_tmp="$(mktemp)"
  a_code="$(curl -sS -o "$a_tmp" -w '%{{http_code}}' --max-time 10 -H "X-AISB-Key: $ADMIN_KEY" "$BASE_URL/api/bridge/audit/verify" || echo 000)"
  if [[ "$a_code" == "200" ]] && python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d.get('ok') is True" "$a_tmp" 2>/dev/null; then
    echo "[PASS] Audit hash chain intact (HTTP 200)"
    PASS=$((PASS + 1))
  else
    echo "[FAIL] Audit hash chain check failed (HTTP $a_code)"
    FAIL=$((FAIL + 1))
  fi
  rm -f "$a_tmp"
else
  echo "[SKIP] Audit hash chain check (AISB_ADMIN_KEY not set)"
  SKIP=$((SKIP + 1))
fi

echo "=== Summary: PASS=$PASS FAIL=$FAIL SKIP=$SKIP ==="
[[ "$FAIL" -eq 0 ]]
"""


def build_deployment_zip(
    legacy_system: dict[str, Any],
    identity: dict[str, Any],
    bridge_yaml: str,
    source_cfg: dict[str, Any] | None = None,
) -> tuple[str, bytes]:
    """
    デプロイ構成一式 (bridge.yaml / ゲートウェイ設定 / .env.example / docker-compose.yml / verify.sh / README_DEPLOY.md)
    をメモリ上で ZIP パッケージ化し、(filename, zip_bytes) を返す。
    """
    bundle = build_deployment_bundle(legacy_system, identity, bridge_yaml)
    slug = bundle["slug"]
    zip_filename = f"aisb-deploy-{slug}.zip"
    prefix = f"aisb-deploy-{slug}/"

    env_example = bundle["env_example"]
    entities_summary = _extract_entities_summary(bundle["bridge_yaml"], source_cfg)

    entity_lines = (
        [
            f"- **{e['name']}** (`source={e['source']}`, `type={e['type']}`, `pk={e['pk']}`, `title={e['title']}`)"
            for e in entities_summary
        ]
        if entities_summary
        else ["- (エンティティ情報なし)"]
    )
    checklist_lines = [f"- [ ] {item}" for item in (bundle.get("checklist") or [])]

    readme_md = "\n".join([
        f"# AI-Sync Bridge デプロイパッケージ — {bundle['system_name']}",
        "",
        "## 構成サマリ",
        f"- **対象システム名**: {bundle['system_name']}",
        f"- **スラッグ (slug)**: `{slug}`",
        f"- **搭載方式 (mount_mode)**: `{bundle['mount_mode']}`",
        f"- **認証引き継ぎ方式 (identity_mode)**: `{bundle['identity_mode']}`",
        "",
        "## 同梱ファイル一覧",
        "1. `bridge.yaml` — AI-Sync Bridge データソース・マッピング・ACL 定義",
        f"2. `{bundle['gateway_filename']}` — ゲートウェイ / 起動設定スニペット",
        "3. `.env.example` — 環境変数テンプレート（本番値を `.env` に設定して利用）",
        "4. `docker-compose.yml` — 顧客オンプレミス向け Docker Compose テンプレート（`./bridge.yaml:ro` マウント）",
        "5. `verify.sh` — 現場受け入れ検証スクリプト（ヘルスチェック / 権限境界 / 監査ハッシュ鎖）",
        "6. `README_DEPLOY.md` — 本ドキュメント（導入手順・チェックリスト）",
        "",
        "## 設定済みエンティティ一覧",
        *entity_lines,
        "",
        "## Docker コンテナでの起動・検証手順 (FDE 現場向け)",
        "```bash",
        "# 1. 環境変数テンプレートをコピーして接続情報・シークレットを設定",
        "cp .env.example .env && chmod 600 .env",
        "",
        "# 2. Docker Compose で起動 (127.0.0.1 バインド・非 root 実行・bridge.yaml は :ro マウント)",
        "docker compose up -d",
        "",
        "# 3. 稼働・セキュリティ境界・監査ハッシュ鎖の受け入れ検証を実行",
        "chmod +x verify.sh && ./verify.sh",
        "```",
        "",
        "## 起動・反映コマンド",
        "```bash",
        bundle["embed_snippet"].rstrip("\n"),
        "```",
        "",
        "## 本番導入前チェックリスト",
        *checklist_lines,
        "",
    ])

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}bridge.yaml", bundle["bridge_yaml"])
        zf.writestr(f"{prefix}{bundle['gateway_filename']}", bundle["gateway_config"])
        zf.writestr(f"{prefix}.env.example", env_example)
        zf.writestr(f"{prefix}docker-compose.yml", bundle["docker_compose"])
        verify_info = zipfile.ZipInfo(f"{prefix}verify.sh")
        verify_info.compress_type = zipfile.ZIP_DEFLATED
        verify_info.external_attr = 0o755 << 16
        zf.writestr(verify_info, bundle["verify_script"])
        zf.writestr(f"{prefix}README_DEPLOY.md", readme_md)

    return zip_filename, buf.getvalue()


def dump_single_source_yaml(source_cfg: dict[str, Any]) -> str:
    """Sandbox プレビュー用: 既存 bridge.yaml を読まず、単一 source の YAML 断片のみ生成する。"""
    validated = _validate_source_cfg(source_cfg)
    return dump_profile_yaml({"sources": [validated]})


def _sanitize_slug(raw: str) -> str:
    cleaned = "".join(c if (c.isalnum() or c in "-_") else "-" for c in (raw or "").strip().lower()).strip("-_")
    return cleaned or "legacy"


def build_deployment_bundle(
    legacy_system: dict[str, Any],
    identity: dict[str, Any],
    bridge_yaml: str,
) -> dict[str, Any]:
    """
    旧システムへ AI Side Panel を無侵襲デプロイするための構成一式
    (bridge.yaml / ゲートウェイ設定 / 埋め込みスニペット / 導入チェックリスト) を生成する。
    """
    sys_name = str(legacy_system.get("name") or "レガシー業務システム").strip()
    slug = _sanitize_slug(str(legacy_system.get("slug") or "legacy"))
    target_url = str(legacy_system.get("target_url") or "http://127.0.0.1:5010").strip()
    public_domain = str(legacy_system.get("public_domain") or "aisync.example.com").strip()
    bridge_port = int(legacy_system.get("bridge_port") or 5011)
    api_prefix = f"/{slug}-ai"
    mount_mode = str(legacy_system.get("mount_mode") or "caddy_proxy").strip()

    id_mode = str(identity.get("mode") or "http_header").strip()
    header_user = str(identity.get("header_user") or "X-Remote-User").strip()
    header_roles = str(identity.get("header_roles") or "X-Remote-Roles").strip()
    header_dept = str(identity.get("header_dept") or "X-Remote-Dept").strip()
    cookie_name = str(identity.get("cookie_name") or "JSESSIONID").strip()
    tenant_default = str(identity.get("tenant") or "acme").strip()

    if id_mode == "http_header":
        identity_note = (
            f"# 認証ヘッダ透伝: {header_user} / {header_roles} / {header_dept} (tenant={tenant_default})"
        )
        caddy_id_lines = (
            f"\t\t\theader_up {header_user} {{http.request.header.{header_user}}}\n"
            f"\t\t\theader_up {header_roles} {{http.request.header.{header_roles}}}\n"
            f"\t\t\theader_up {header_dept} {{http.request.header.{header_dept}}}\n"
        )
    elif id_mode == "cookie_session":
        identity_note = f"# Cookie セッション検証: {cookie_name} を Bridge 認証アダプタで解決 (tenant={tenant_default})"
        caddy_id_lines = f"\t\t\theader_up Cookie {{http.request.header.Cookie}}\n"
    elif id_mode == "api_key":
        identity_note = f"# API Key 方式: X-AISB-Key ヘッダでロール/部署を解決 (tenant={tenant_default})"
        caddy_id_lines = "\t\t\theader_up X-AISB-Key {http.request.header.X-AISB-Key}\n"
    else:
        identity_note = f"# Demo ペルソナ切替モード: サイドバー上でロールを切り替えて検証 (tenant={tenant_default})"
        caddy_id_lines = ""

    if mount_mode == "caddy_proxy":
        gateway_filename = "Caddyfile.snippet"
        gateway_config = (
            f"# {sys_name} — AI Side Panel 無侵襲プロキシ設定 (Caddy)\n"
            f"{identity_note}\n"
            f"{public_domain} {{\n"
            f"\t# サイドバーに許可する API のみホワイトリスト公開 (管理API / onboarding は遮断)\n"
            f"\t@sidepanel_{slug}_api path /api/chat /api/bridge/demo/* /api/a2a/demo/*\n\n"
            f"\tredir /{slug} /{slug}/ 308\n"
            f"\thandle_path /{slug}/* {{\n"
            f"\t\treverse_proxy {target_url} {{\n"
            f'\t\t\theader_up X-Forwarded-Prefix "/{slug}"\n'
            f"{caddy_id_lines}"
            f"\t\t}}\n"
            f"\t}}\n\n"
            f"\thandle_path {api_prefix}/* {{\n"
            f"\t\thandle @sidepanel_{slug}_api {{\n"
            f"\t\t\treverse_proxy 127.0.0.1:{bridge_port}\n"
            f"\t\t}}\n"
            f"\t\trespond 404\n"
            f"\t}}\n"
            f"}}\n"
        )
        embed_snippet = (
            f"# 1. Bridge サーバー起動 (ポート {bridge_port})\n"
            f"AISB_BRIDGE_PROFILE=./bridge.yaml uvicorn app.main:app --host 127.0.0.1 --port {bridge_port}\n\n"
            f"# 2. Caddy 設定を反映\n"
            f"caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy\n\n"
            f"# 3. アクセス確認\n"
            f"# 旧システム + AI Side Panel: https://{public_domain}/{slug}/\n"
        )
    elif mount_mode == "nginx_proxy":
        gateway_filename = "nginx.conf.snippet"
        gateway_config = (
            f"# {sys_name} — AI Side Panel 無侵襲プロキシ設定 (Nginx + sub_filter)\n"
            f"{identity_note}\n"
            f"location /{slug}/ {{\n"
            f"    proxy_pass {target_url}/;\n"
            f"    proxy_set_header Host $host;\n"
            f"    proxy_set_header X-Forwarded-Prefix /{slug};\n"
            f"    proxy_set_header Accept-Encoding \"\";\n"
            f"    sub_filter '</body>' '<script src=\"{api_prefix}/static/aisb-sidebar.js\" data-api-base=\"{api_prefix}\"></script></body>';\n"
            f"    sub_filter_once on;\n"
            f"}}\n\n"
            f"location ~ ^{api_prefix}/(api/chat|api/bridge/demo/|api/a2a/demo/) {{\n"
            f"    rewrite ^{api_prefix}/(.*)$ /$1 break;\n"
            f"    proxy_pass http://127.0.0.1:{bridge_port};\n"
            f"}}\n"
        )
        embed_snippet = (
            f"# 1. Bridge サーバー起動\n"
            f"AISB_BRIDGE_PROFILE=./bridge.yaml uvicorn app.main:app --host 127.0.0.1 --port {bridge_port}\n\n"
            f"# 2. Nginx 構文検証 & リロード\n"
            f"sudo nginx -t && sudo systemctl reload nginx\n"
        )
    elif mount_mode == "aisb_embed_host":
        gateway_filename = "start_embed.sh"
        gateway_config = (
            f"#!/usr/bin/env bash\n"
            f"# {sys_name} — aisb_embed.host によるコード無改造外付け起動スクリプト\n"
            f"{identity_note}\n"
            f"set -euo pipefail\n"
            f"export AISB_EMBED_TARGET=\"main:app\"\n"
            f"export AISB_EMBED_PROFILE_DIR=\"./aisb_profile\"\n"
            f"export AISB_API_BASE=\"{api_prefix}\"\n"
            f"exec uvicorn --factory aisb_embed.host:create_app --host 127.0.0.1 --port 5020\n"
        )
        embed_snippet = (
            f"# 旧システムの main.py は一切変更せず、外側から aisb_embed.host でラップ起動します\n"
            f"chmod +x start_embed.sh && ./start_embed.sh\n"
        )
    elif mount_mode == "chrome_extension":
        gateway_filename = "extension_profile.json"
        gateway_config = (
            "{\n"
            f'  "systemName": "{sys_name}",\n'
            f'  "matchUrls": ["{target_url}/*"],\n'
            f'  "apiBase": "https://{public_domain}{api_prefix}",\n'
            f'  "identityMode": "{id_mode}",\n'
            f'  "tenant": "{tenant_default}"\n'
            "}\n"
        )
        embed_snippet = (
            "# ゲートウェイ変更不要 (PoC 最短導入)\n"
            "1. chrome://extensions でデベロッパーモードを有効化\n"
            "2. ai-sync-bridge/chrome-extension を『パッケージ化されていない拡張機能を読み込む』で登録\n"
            f"3. 拡張機能オプションに上記 extension_profile.json の apiBase を設定して {target_url} を開く\n"
        )
    else:
        gateway_filename = "embed_snippet.html"
        gateway_config = (
            f"<!-- {sys_name} 共通レイアウトの </body> 直前に 1 行追加 -->\n"
            f"<script\n"
            f'  src="https://{public_domain}{api_prefix}/static/aisb-sidebar.js"\n'
            f'  data-api-base="https://{public_domain}{api_prefix}"\n'
            f'  data-system-name="{sys_name}"\n'
            f'  data-tenant="{tenant_default}"\n'
            f"  defer\n"
            f"></script>\n"
        )
        embed_snippet = gateway_config

    docker_compose = _render_customer_docker_compose(
        sys_name=sys_name,
        slug=slug,
        target_url=target_url,
        public_domain=public_domain,
        bridge_port=bridge_port,
        mount_mode=mount_mode,
        id_mode=id_mode,
        tenant_default=tenant_default,
    )
    env_example = _render_env_example(bridge_yaml)
    verify_script = _render_verify_script(slug, bridge_port)

    checklist = [
        f"1. 読み取り専用アカウントで {sys_name} のデータソースへ接続できることを確認済み (Step 3)",
        f"2. 部署・ロール別の ACL 遮断が Dry-Run で期待通りに動作することを確認済み (Step 5)",
        f"3. {gateway_filename} で管理 API (/api/bridge/onboarding/* 等) が外部公開されないようホワイトリスト制限",
        f"4. 認証引き継ぎ方式 ({id_mode}) で旧システムのログインユーザーと Bridge Principal が一致することを確認",
        "5. 本番反映時は環境変数 (${ENV_VAR}) を設定し、平文シークレットを bridge.yaml に残さないこと",
        "6. デプロイ後に ./verify.sh を実行し、ヘルスチェック・認証境界・監査ハッシュ鎖が PASS であることを確認",
    ]

    return {
        "system_name": sys_name,
        "slug": slug,
        "mount_mode": mount_mode,
        "identity_mode": id_mode,
        "bridge_yaml": bridge_yaml,
        "gateway_filename": gateway_filename,
        "gateway_config": gateway_config,
        "embed_snippet": embed_snippet,
        "docker_compose": docker_compose,
        "env_example": env_example,
        "verify_script": verify_script,
        "checklist": checklist,
    }


def _to_principal(p: dict[str, Any]) -> Principal:
    return Principal(
        user_id=str(p.get("id") or p.get("user_id") or "preview"),
        tenant=p.get("tenant"),
        roles=tuple(p.get("roles") or ()),
        depts=tuple(p.get("depts") or ()),
    )


async def probe_source(source_type: str, config: dict[str, Any], name: str = "_probe") -> dict[str, Any]:
    """コネクタを一時生成し、接続テストとテーブル/ファイル等の自動検出を行う。"""
    expanded_cfg = _expand_env(config or {})
    conn = build_connector(name, source_type, expanded_cfg)
    return await conn.probe()


async def preview_mapping(
    source_name: str,
    source_type: str,
    config: dict[str, Any],
    entity_cfg: dict[str, Any],
    *,
    limit: int = 5,
    personas: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """ソースからデータを取得し、先頭 limit 件について『元レコード → 文書 + ACL』と権限プレビューを返す。"""
    expanded_cfg = _expand_env(config or {})
    conn = build_connector(source_name, source_type, expanded_cfg)
    spec: EntitySpec = _entity_from_cfg(entity_cfg)
    result = await conn.fetch(spec, None)
    rows = result.rows
    detected_columns = list(rows[0].keys()) if rows else []

    persona_list = personas if personas is not None else DEFAULT_PREVIEW_PERSONAS
    principals = [(p, _to_principal(p)) for p in persona_list]
    visible_counts = {p["id"]: 0 for p, _ in principals}

    samples = []
    skipped_invalid = 0
    for row in rows:
        try:
            pk = spec.pk_of(row)
        except ValueError:
            skipped_invalid += 1
            continue
        title = spec.title_of(row)
        body = spec.render_text(row)
        acl = spec.acl_of(row)
        for p, pr in principals:
            if can_read(pr, acl):
                visible_counts[p["id"]] += 1
        if len(samples) < limit:
            samples.append({
                "pk": pk,
                "raw": row,
                "document": {"title": title, "body": body},
                "acl": acl.to_json(),
                "visible_to": [p["id"] for p, pr in principals if can_read(pr, acl)],
            })

    return {
        "total_fetched": len(rows),
        "skipped_invalid": skipped_invalid,
        "detected_columns": detected_columns,
        "samples": samples,
        "persona_visibility": [
            {"id": p["id"], "label": p.get("label", p["id"]), "visible_count": visible_counts[p["id"]]}
            for p, _ in principals
        ],
    }


async def dry_run_search(
    runtime: BridgeRuntime,
    source_name: str,
    source_type: str,
    config: dict[str, Any],
    entity_cfg: dict[str, Any],
    *,
    query: str,
    personas: list[dict[str, Any]] | None = None,
    sample_limit: int = 30,
    top_k: int = 5,
) -> dict[str, Any]:
    """本番ストアに一切書かず、インメモリ Retriever 上で検索・多権限比較を試走する。"""
    expanded_cfg = _expand_env(config or {})
    conn = build_connector(source_name, source_type, expanded_cfg)
    spec: EntitySpec = _entity_from_cfg(entity_cfg)
    result = await conn.fetch(spec, None)
    rows = result.rows[:sample_limit]

    docs: list[DocRecord] = []
    for idx, row in enumerate(rows, start=1):
        try:
            pk = spec.pk_of(row)
        except ValueError:
            continue
        title = spec.title_of(row)
        body = spec.render_text(row)
        acl = spec.acl_of(row)
        vec = await runtime._embed(f"{title} {body}")
        docs.append(
            DocRecord(
                doc_id=idx,
                source=source_name,
                entity=spec.name,
                pk=pk,
                title=title,
                body=body,
                content_hash=content_hash(body, title, acl),
                acl=acl,
                embedder=runtime.engine.embedder_id,
                vector=vec,
            )
        )

    temp_retriever = Retriever(
        "brute-force",
        hybrid=runtime.retriever.hybrid,
        vector_weight=runtime.retriever.vector_weight,
        lexical_weight=runtime.retriever.lexical_weight,
        min_matched_terms=1,
        min_score_ratio=0.0,
        vector_only_hits=True,
    )
    temp_retriever.load(docs)

    qvec = await runtime._embed_query(query)
    persona_list = personas if personas is not None else DEFAULT_PREVIEW_PERSONAS
    comparisons = []
    for p in persona_list:
        pr = _to_principal(p)
        hits, filtered, strategy = temp_retriever.search(pr, qvec, top_k, None, query=query)
        comparisons.append({
            "persona_id": p["id"],
            "label": p.get("label", p["id"]),
            "strategy": strategy,
            "acl_filtered": filtered,
            "hit_count": len(hits),
            "results": [
                {
                    "pk": d.pk,
                    "title": d.title,
                    "snippet": d.body[:180],
                    "score": round(s, 4),
                    "acl": d.acl.to_json(),
                }
                for d, s in hits
            ],
        })

    return {
        "query": query,
        "indexed_sample_count": len(docs),
        "total_fetched": len(result.rows),
        "comparisons": comparisons,
    }


def _validate_source_cfg(source_cfg: dict[str, Any]) -> dict[str, Any]:
    name = (source_cfg.get("name") or "").strip()
    stype = (source_cfg.get("type") or "").strip()
    if not name or not stype:
        raise ValueError("source には name と type が必須です")
    entities = source_cfg.get("entities") or []
    if not entities:
        raise ValueError("source には少なくとも1つの entity が必要です")
    # 構造検証(環境変数展開後のコピーでコネクタとエンティティを生成確認)
    expanded = _expand_env(source_cfg)
    build_connector(name, stype, expanded.get("config") or {})
    for e in expanded["entities"]:
        _entity_from_cfg(e)
    return {
        "name": name,
        "type": stype,
        "config": dict(source_cfg.get("config") or {}),
        "entities": list(entities),
    }


def load_raw_profile(profile_path: str | None) -> dict[str, Any]:
    """環境変数を展開しない生の bridge.yaml を読み込む(プレースホルダ保持のため)。"""
    if not profile_path or not os.path.exists(profile_path):
        return {}
    with open(profile_path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def merge_source_into_profile(existing_profile: dict[str, Any], source_cfg: dict[str, Any]) -> dict[str, Any]:
    """既存の profile に source_cfg を名前一致で upsert する(auth/demo/a2a 等は保持)。"""
    validated = _validate_source_cfg(source_cfg)
    merged = dict(existing_profile or {})
    sources = [dict(s) for s in (merged.get("sources") or [])]
    replaced = False
    for i, s in enumerate(sources):
        if s.get("name") == validated["name"]:
            sources[i] = validated
            replaced = True
            break
    if not replaced:
        sources.append(validated)
    merged["sources"] = sources
    return merged


def dump_profile_yaml(profile: dict[str, Any]) -> str:
    return yaml.safe_dump(profile, allow_unicode=True, sort_keys=False, default_flow_style=False)


async def publish_source(
    runtime: BridgeRuntime,
    source_cfg: dict[str, Any],
    *,
    actor: str,
    trigger_sync: bool = False,
) -> dict[str, Any]:
    """検証済みの source_cfg を bridge.yaml へアトミック書き込みし、BridgeRuntime をホットリロードする。"""
    raw_profile = load_raw_profile(runtime.profile_path)
    new_profile = merge_source_into_profile(raw_profile, source_cfg)
    yaml_text = dump_profile_yaml(new_profile)

    backup_path: str | None = None
    if runtime.profile_path:
        target = Path(runtime.profile_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            backup_path = f"{runtime.profile_path}.bak"
            shutil.copy2(target, backup_path)
        fd, tmp_name = tempfile.mkstemp(prefix=".bridge_yaml_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(yaml_text)
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    status = await runtime.reload_sources(new_profile, actor=actor)
    sync_result = None
    if trigger_sync:
        sync_result = await runtime.sync(actor=actor, source=source_cfg["name"])

    return {
        "ok": True,
        "profile_path": runtime.profile_path,
        "backup_path": backup_path,
        "yaml": yaml_text,
        "status": status,
        "sync": sync_result,
    }
