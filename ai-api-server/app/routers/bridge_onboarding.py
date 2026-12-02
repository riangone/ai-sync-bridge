"""
/api/bridge/onboarding — レガシーシステム接続ウィザード API (bridge_admin 専用)。

  GET  /api/bridge/onboarding/templates        Sandbox テンプレート & プレビュー用ペルソナ一覧
  POST /api/bridge/onboarding/probe            接続テスト & テーブル/ファイル自動検出 (無状態)
  POST /api/bridge/onboarding/preview          フィールドマッピング & ACL プレビュー (無状態)
  POST /api/bridge/onboarding/dry-run          インメモリ試走検索 & 多権限比較 (無状態)
  POST /api/bridge/onboarding/generate-yaml    bridge.yaml プレビュー生成 (無状態)
  POST /api/bridge/onboarding/generate-bundle  デプロイ構成一式 JSON 生成 (無状態)
  POST /api/bridge/onboarding/download-bundle  デプロイ構成一式 ZIP ダウンロード (無状態)
  POST /api/bridge/onboarding/publish          bridge.yaml 反映 + バックアップ + ホットリロード
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from app.bridge.acl import Principal
from app.bridge.onboarding import (
    DEFAULT_PREVIEW_PERSONAS,
    SANDBOX_TEMPLATES,
    build_deployment_bundle,
    build_deployment_zip,
    dry_run_search,
    dump_profile_yaml,
    dump_single_source_yaml,
    is_sandbox_config,
    is_sandbox_entity_safe,
    is_sandbox_source_safe,
    load_raw_profile,
    merge_source_into_profile,
    preview_mapping,
    probe_source,
    publish_source,
)
from app.bridge.runtime import BridgeRuntime
from app.config import get_settings
from app.deps import get_bridge
from app.routers.bridge import admin_dep, resolve_human_principal

router = APIRouter(tags=["bridge-onboarding"])

_WIZARD_HTML_PATH = Path(__file__).resolve().parent.parent / "static" / "onboarding.html"
_POC_HTML_PATH = Path(__file__).resolve().parent.parent / "static" / "poc-demo.html"


def _optional_admin(request: Request, bridge: BridgeRuntime = Depends(get_bridge)) -> Principal | None:
    """有効な bridge_admin なら Principal を返し、未認証/一般ロールなら None (Sandbox Demo モード) を返す。
    明示的に不正なキーが送られた場合の 401 はそのまま返す。"""
    p = resolve_human_principal(bridge, request)
    return p if p.is_admin else None


def _require_admin_or_sandbox(
    admin: Principal | None,
    source_type: str,
    config: dict[str, Any],
    entity: dict[str, Any] | None = None,
) -> None:
    if admin is not None:
        return
    if not is_sandbox_config(source_type, config):
        raise HTTPException(
            status_code=403,
            detail="role 'bridge_admin' required (Sandbox テンプレート以外の接続先は管理者キーが必要です)",
        )
    if entity is not None and not is_sandbox_entity_safe(source_type, entity):
        raise HTTPException(
            status_code=403,
            detail="Sandbox モードでは安全な相対パスのみ指定できます",
        )


class ProbeRequest(BaseModel):
    type: str = Field(pattern="^(sql|file|http_list)$")
    config: dict[str, Any] = Field(default_factory=dict)
    name: str = Field(default="_probe", max_length=80)


class PreviewRequest(BaseModel):
    source_name: str = Field(default="wizard_source", min_length=1, max_length=80)
    type: str = Field(pattern="^(sql|file|http_list)$")
    config: dict[str, Any] = Field(default_factory=dict)
    entity: dict[str, Any]
    limit: int = Field(default=5, ge=1, le=20)
    personas: list[dict[str, Any]] | None = None


class DryRunRequest(BaseModel):
    source_name: str = Field(default="wizard_source", min_length=1, max_length=80)
    type: str = Field(pattern="^(sql|file|http_list)$")
    config: dict[str, Any] = Field(default_factory=dict)
    entity: dict[str, Any]
    query: str = Field(min_length=1, max_length=500)
    sample_limit: int = Field(default=30, ge=1, le=100)
    top_k: int = Field(default=5, ge=1, le=20)
    personas: list[dict[str, Any]] | None = None


class SourceDraftRequest(BaseModel):
    source: dict[str, Any]
    trigger_sync: bool = False


class BundleDraftRequest(BaseModel):
    legacy_system: dict[str, Any] = Field(default_factory=dict)
    identity: dict[str, Any] = Field(default_factory=dict)
    source: dict[str, Any]


@router.get("/onboarding", response_class=HTMLResponse, include_in_schema=False)
def onboarding_page():
    if not _WIZARD_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="onboarding UI not found")
    return HTMLResponse(_WIZARD_HTML_PATH.read_text(encoding="utf-8"))


@router.get("/poc-demo", response_class=HTMLResponse, include_in_schema=False)
def poc_demo_page():
    """顧客向けの反復可能な PoC 演習ページ。状態はブラウザ内だけに保存する。"""
    if not _POC_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="PoC demo UI not found")
    html = _POC_HTML_PATH.read_text(encoding="utf-8")
    erp_path = get_settings().erp_ui_path
    if erp_path != "/erp":
        html = html.replace('href="/erp/', f'href="{erp_path}/')
    return HTMLResponse(html)


@router.get("/api/bridge/onboarding/templates")
def get_templates(
    admin: Principal | None = Depends(_optional_admin),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    is_admin = admin is not None
    return {
        "templates": SANDBOX_TEMPLATES,
        "default_personas": DEFAULT_PREVIEW_PERSONAS,
        "sandbox_mode": not is_admin,
        "profile_path": bridge.profile_path if is_admin else None,
        "existing_sources": list(bridge.sources.keys()) if is_admin else [],
    }


@router.post("/api/bridge/onboarding/probe")
async def api_probe(body: ProbeRequest, admin: Principal | None = Depends(_optional_admin)):
    _require_admin_or_sandbox(admin, body.type, body.config)
    try:
        return await probe_source(body.type, body.config, name=body.name)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None


@router.post("/api/bridge/onboarding/preview")
async def api_preview(body: PreviewRequest, admin: Principal | None = Depends(_optional_admin)):
    _require_admin_or_sandbox(admin, body.type, body.config, body.entity)
    try:
        return await preview_mapping(
            body.source_name,
            body.type,
            body.config,
            body.entity,
            limit=body.limit,
            personas=body.personas,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None


@router.post("/api/bridge/onboarding/dry-run")
async def api_dry_run(
    body: DryRunRequest,
    admin: Principal | None = Depends(_optional_admin),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    _require_admin_or_sandbox(admin, body.type, body.config, body.entity)
    try:
        return await dry_run_search(
            bridge,
            body.source_name,
            body.type,
            body.config,
            body.entity,
            query=body.query,
            personas=body.personas,
            sample_limit=body.sample_limit,
            top_k=body.top_k,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None


@router.post("/api/bridge/onboarding/generate-yaml")
def api_generate_yaml(
    body: SourceDraftRequest,
    admin: Principal | None = Depends(_optional_admin),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    try:
        if admin is None:
            if not is_sandbox_source_safe(str(body.source.get("type") or ""), body.source.get("entities")):
                raise ValueError("Sandbox モードでは安全な相対パスのみ指定できます")
            return {
                "yaml": dump_single_source_yaml(body.source),
                "profile_path": None,
                "sandbox_mode": True,
            }
        raw = load_raw_profile(bridge.profile_path)
        merged = merge_source_into_profile(raw, body.source)
        return {
            "yaml": dump_profile_yaml(merged),
            "profile_path": bridge.profile_path,
            "sandbox_mode": False,
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None


@router.post("/api/bridge/onboarding/generate-bundle")
def api_generate_bundle(
    body: BundleDraftRequest,
    admin: Principal | None = Depends(_optional_admin),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    try:
        if admin is None:
            if not is_sandbox_source_safe(str(body.source.get("type") or ""), body.source.get("entities")):
                raise ValueError("Sandbox モードでは安全な相対パスのみ指定できます")
            yaml_text = dump_single_source_yaml(body.source)
        else:
            raw = load_raw_profile(bridge.profile_path)
            merged = merge_source_into_profile(raw, body.source)
            yaml_text = dump_profile_yaml(merged)
        bundle = build_deployment_bundle(body.legacy_system, body.identity, yaml_text)
        bundle["sandbox_mode"] = admin is None
        bundle["profile_path"] = None if admin is None else bridge.profile_path
        return bundle
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None


@router.post("/api/bridge/onboarding/download-bundle")
def api_download_bundle(
    body: BundleDraftRequest,
    admin: Principal | None = Depends(_optional_admin),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    try:
        if admin is None:
            if not is_sandbox_source_safe(str(body.source.get("type") or ""), body.source.get("entities")):
                raise ValueError("Sandbox モードでは安全な相対パスのみ指定できます")
            yaml_text = dump_single_source_yaml(body.source)
        else:
            raw = load_raw_profile(bridge.profile_path)
            merged = merge_source_into_profile(raw, body.source)
            yaml_text = dump_profile_yaml(merged)
        filename, zip_bytes = build_deployment_zip(
            body.legacy_system,
            body.identity,
            yaml_text,
            source_cfg=body.source,
        )
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None


@router.post("/api/bridge/onboarding/publish")
async def api_publish(
    body: SourceDraftRequest,
    p: Principal = Depends(admin_dep),
    bridge: BridgeRuntime = Depends(get_bridge),
):
    try:
        return await publish_source(
            bridge,
            body.source,
            actor=p.user_id,
            trigger_sync=body.trigger_sync,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None
