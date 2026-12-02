"""配備プロファイル(ops/deploy)のテスト: landing の書き出しと pm2 定義の読み込み。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))
import render_landing  # noqa: E402

ORIGIN = "https://aisync.0101.click"


@pytest.fixture
def site(tmp_path):
    src = tmp_path / "landing"
    src.mkdir()
    (src / "architecture.html").write_text("x", encoding="utf-8")
    (src / "guide.html").write_text("x", encoding="utf-8")
    (src / "logo.png").write_bytes(b"\x89PNG/erp/")
    (src / "index.html").write_text(
        "\n".join([
            f'<link rel="canonical" href="{ORIGIN}/">',
            f'<meta property="og:url" content="{ORIGIN}/architecture.html">',
            '<a href="/">home</a>',
            '<a href="/architecture.html#s2">arch</a>',
            '<a href="/guide.html?x=1">guide</a>',
            '<a href="/erp/ai-panel">erp</a>',
            '<a href="/erp">erp-bare</a>',
            '<a href="/crm/">crm</a>',
            '<a href="/logistics/">logi</a>',
            '<a href="/architecture.html.bak">not-a-file</a>',
            '<a href="/erpnext/">other-service</a>',
            f'<loc>{ORIGIN}/erp/role</loc>',
            f'<loc>{ORIGIN}/crm/</loc>',
            '<a href="https://example.com/architecture.html">external</a>',
        ]),
        encoding="utf-8",
    )
    return src


def _render(src, tmp_path, prefix, erp):
    out = tmp_path / "out"
    render_landing.render(src, out, ORIGIN, prefix, erp)
    return out, (out / "index.html").read_text(encoding="utf-8").splitlines()


def test_render_prefixed(site, tmp_path):
    out, lines = _render(site, tmp_path, "/a2a", "/a2a-erp")
    assert lines == [
        f'<link rel="canonical" href="{ORIGIN}/a2a/">',
        f'<meta property="og:url" content="{ORIGIN}/a2a/architecture.html">',
        '<a href="/a2a/">home</a>',
        '<a href="/a2a/architecture.html#s2">arch</a>',
        '<a href="/a2a/guide.html?x=1">guide</a>',
        '<a href="/a2a-erp/ai-panel">erp</a>',
        '<a href="/a2a-erp">erp-bare</a>',
        '<a href="/crm/">crm</a>',
        '<a href="/logistics/">logi</a>',
        '<a href="/architecture.html.bak">not-a-file</a>',
        '<a href="/erpnext/">other-service</a>',
        f'<loc>{ORIGIN}/a2a-erp/role</loc>',
        f'<loc>{ORIGIN}/crm/</loc>',
        '<a href="https://example.com/architecture.html">external</a>',
    ]
    assert (out / "logo.png").read_bytes() == b"\x89PNG/erp/"  # バイナリは触らない


def test_render_standard_is_identity(site, tmp_path):
    out, _ = _render(site, tmp_path, "", "/erp")
    assert (out / "index.html").read_text(encoding="utf-8") == (site / "index.html").read_text(encoding="utf-8")


def test_render_is_idempotent_on_rerun(site, tmp_path):
    out, first = _render(site, tmp_path, "/a2a", "/a2a-erp")
    _, second = _render(site, tmp_path, "/a2a", "/a2a-erp")  # 既存 out を置き換える
    assert first == second
    assert not (tmp_path / "out.tmp").exists() and not (tmp_path / "out.old").exists()


def test_profile_env_parse():
    env = render_landing.parse_env(ROOT / "ops" / "deploy" / "a2a-live.env")
    assert env["AISB_LANDING_PREFIX"] == "/a2a"
    assert env["AISB_ERP_UI_PATH"] == "/a2a-erp"
    assert json.loads(env["AISB_ERP_EMBED_API_BASE_MAP"])["https://aisync.0101.click"].endswith("/a2a-erp-ai")


# ------------------------------------------------------------- pm2 ------
def _pm2_apps(profile: str | None):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    env = {"PATH": "/usr/bin:/bin"}
    if profile:
        env["AISB_DEPLOY_PROFILE"] = profile
    code = 'console.log(JSON.stringify(require(process.argv[1]).apps))'
    r = subprocess.run([node, "-e", code, str(ROOT / "ecosystem.config.js")], env=env, capture_output=True, text=True)
    if r.returncode != 0:
        return r
    return {a["name"]: a for a in json.loads(r.stdout)}


def test_pm2_standard_layout():
    if (ROOT / "ops" / "deploy" / "ACTIVE").exists():
        pytest.skip("ops/deploy/ACTIVE is set on this machine")
    apps = _pm2_apps(None)
    assert set(apps) == {
        "aisync-demo-erp", "aisync-api-erp", "aisync-demo-crm",
        "aisync-api-crm", "aisync-demo-logistics", "aisync-api-logistics",
    }
    assert apps["aisync-api-erp"]["script"] == "start-erp.sh"
    assert apps["aisync-api-erp"]["env"] == {}


def test_pm2_a2a_live_profile():
    apps = _pm2_apps("a2a-live")
    assert "aisync-demo-erp-a2a" in apps and "aisync-api-erp-a2a" in apps
    api = apps["aisync-api-erp-a2a"]
    assert api["script"] == "start-erp.sh"  # pm2 名を変えてもスクリプトは同じ
    assert api["env"]["AISB_DEPLOY_PROFILE"] == "a2a-live"
    assert api["env"]["AISB_ERP_API_PORT"] == "5041"
    # 全プロセスに同じ差分が渡る(CRM/物流は AISB_ERP_API_PORT から A2A の相手を決める)
    assert apps["aisync-api-crm"]["env"]["AISB_ERP_API_PORT"] == "5041"


def test_pm2_rejects_bad_profile_name():
    r = _pm2_apps("../../etc/passwd")
    assert not isinstance(r, dict) and "invalid deploy profile name" in r.stderr
