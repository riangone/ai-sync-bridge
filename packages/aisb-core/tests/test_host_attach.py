"""外付けモード(aisb_embed.host)のテスト。ネットワーク不要。

確認すること:
  1. 旧システムのソースを変えずに、起動ラッパーだけで HTML にサイドバーが載る
  2. 旧システムのルート・独自ミドルウェア(公開経路の 404 など)はそのまま効く
  3. 無効化すると応答は旧システム単体と同じ
  4. profile.json の client 設定は </script> で閉じられない形で注入される
  5. 実際の CRM / 物流の main.py が AI 関連のコードを持たない

実行: <demo>/.venv/bin/python -m pytest packages/aisb-core/tests/test_host_attach.py
"""
import json
import os
import sys
import tempfile
import textwrap
from pathlib import Path

from fastapi.testclient import TestClient

from aisb_embed import config, host

ROOT = Path(__file__).resolve().parents[3]

LEGACY_SRC = textwrap.dedent('''
    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse, JSONResponse

    app = FastAPI()

    @app.middleware("http")
    async def gate(request: Request, call_next):
        if request.url.path.startswith("/api/") and "x-forwarded-for" in request.headers:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def index():
        return "<html><body><h1>legacy</h1></body></html>"

    @app.get("/api/rows")
    def rows():
        return {"rows": [1, 2]}
''')


def _make_legacy(client_cfg=None):
    d = Path(tempfile.mkdtemp())
    mod = f"legacy_{d.name.replace('-', '_')}"
    (d / f"{mod}.py").write_text(LEGACY_SRC, encoding="utf-8")
    prof = d / "aisb_profile"
    prof.mkdir()
    meta = {"system_label": "テスト旧システム"}
    if client_cfg is not None:
        meta["client"] = client_cfg
    (prof / "profile.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return d, mod, prof


def _host_client(client_cfg=None):
    d, mod, prof = _make_legacy(client_cfg)
    sys.path.insert(0, str(d))
    os.environ[host.APP_ENV] = f"{mod}:app"
    os.environ[host.PROFILE_ENV] = str(prof)
    os.environ.pop(config._ENV_VAR, None)
    try:
        app = host.create_app()
    finally:
        os.environ.pop(host.APP_ENV, None)
        os.environ.pop(host.PROFILE_ENV, None)
    return TestClient(app), d, mod


def test_sidebar_injected_without_touching_legacy_source():
    client, d, mod = _host_client()
    before = (d / f"{mod}.py").read_text(encoding="utf-8")
    html = client.get("/").text
    assert "<h1>legacy</h1>" in html
    assert "/aisb-embed/static/modules/bootstrap.js" in html
    assert (d / f"{mod}.py").read_text(encoding="utf-8") == before
    assert client.get("/aisb-embed/static/modules/panel-a2a.js").status_code == 200


def test_legacy_routes_and_middleware_still_apply():
    client, _, _ = _host_client()
    assert client.get("/api/rows").json() == {"rows": [1, 2]}
    assert client.get("/api/rows", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 404


def test_disabled_response_equals_legacy_alone():
    client, _, _ = _host_client()
    os.environ[config._ENV_VAR] = "0"
    try:
        assert client.get("/").text == "<html><body><h1>legacy</h1></body></html>"
    finally:
        os.environ.pop(config._ENV_VAR, None)


def test_client_config_is_injected_safely():
    client, _, _ = _host_client({"instance": "crm", "a2a": {"self_label": "</script><b>x"}})
    html = client.get("/", headers={"X-Forwarded-Prefix": "/crm"}).text
    assert "window.AISB_PROFILE_CLIENT = " in html
    assert '"instance": "crm"' in html
    assert "</script><b>x" not in html
    assert '<script src="/crm/aisb-embed/static/shared/config-base.js" defer>' in html


def test_forwarded_prefix_cannot_break_out_of_script():
    client, _, _ = _host_client()
    html = client.get("/", headers={"X-Forwarded-Prefix": "</script><script>alert(1)//"}).text
    head = html.split("window.AISB_BASE_PATH = ", 1)[1].split(";", 1)[0]
    assert "</script>" not in head


def test_rejects_non_fastapi_target():
    try:
        host.load_legacy_app("json:dumps")
    except TypeError:
        return
    raise AssertionError("FastAPI 以外を受け付けてしまった")


def test_real_crm_and_logistics_are_ai_free():
    # 旧システム本体に AI / Bridge / A2A への依存を戻さないための回帰テスト
    for name in ("demo-legacy-system-crm", "demo-legacy-system-logistics"):
        src = (ROOT / name / "main.py").read_text(encoding="utf-8")
        code = src.split('"""', 2)[2]  # モジュール docstring(外付けの説明)は除く
        for word in ("aisb_embed", "a2a", "BRIDGE_URL", "urllib", "5021", "5031"):
            assert word not in code, f"{name}/main.py に {word!r} が残っている"
        profile = json.loads((ROOT / name / "aisb_profile" / "profile.json").read_text(encoding="utf-8"))
        assert profile["client"]["persona_select"] is True
        assert "a2a" in profile["client"]["panels"]
        start = (ROOT / name / "start.sh").read_text(encoding="utf-8")
        assert "aisb_embed.host:create_app" in start
