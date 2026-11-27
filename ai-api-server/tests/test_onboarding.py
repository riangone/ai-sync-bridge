"""Onboarding Wizard (/api/bridge/onboarding/*) の単体・API テスト。ネットワーク不要。"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import zipfile

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.bridge.onboarding import extract_env_vars, is_sandbox_source_safe  # noqa: E402
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.deps import get_bridge  # noqa: E402
from app.routers import bridge as bridge_router  # noqa: E402
from app.routers import bridge_onboarding as onboarding_router  # noqa: E402
from app.services.ai_client import MockProvider  # noqa: E402


async def mock_embed(text: str) -> list[float]:
    return await MockProvider().embed(text)


def _setup_app(tmp: str):
    # レガシー SQLite DB を作成
    legacy_db = os.path.join(tmp, "legacy.db")
    conn = sqlite3.connect(legacy_db)
    conn.execute("CREATE TABLE staff (id TEXT PRIMARY KEY, name TEXT, dept TEXT, role TEXT)")
    conn.executemany(
        "INSERT INTO staff VALUES (?,?,?,?)",
        [
            ("S1", "田中太郎", "営業部", "主任"),
            ("S2", "鈴木花子", "経理部", "課長"),
            ("S3", "佐藤一郎", "人事部", "部長"),
        ],
    )
    conn.commit()
    conn.close()

    # CSV ファイルも用意
    csv_path = os.path.join(tmp, "products.csv")
    with open(csv_path, "wb") as f:
        f.write("code,name,category\nP1,精密ベアリング,機械\nP2,耐熱バルブ,配管\n".encode("cp932"))

    # 初期 bridge.yaml（${ENV_VAR} を含む）
    profile_path = os.path.join(tmp, "bridge.yaml")
    initial_profile = {
        "store": {"path": os.path.join(tmp, "bridge.db")},
        "auth": {
            "mode": "api_key",
            "api_keys": [
                {"key": "k-admin", "user_id": "admin", "tenant": "acme", "roles": ["bridge_admin", "sales", "hr", "dept:*"]},
                {"key": "k-sales", "user_id": "sales01", "tenant": "acme", "roles": ["sales"], "depts": ["営業部"]},
            ],
        },
        "sources": [],
    }
    with open(profile_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(initial_profile, f, allow_unicode=True)

    rt = BridgeRuntime.from_file(
        profile_path,
        embed=mock_embed,
        embedder_id="ngram-hash-64",
        default_store_path=os.path.join(tmp, "bridge.db"),
    )
    app = FastAPI()
    app.include_router(bridge_router.router)
    app.include_router(onboarding_router.router)
    app.dependency_overrides[get_bridge] = lambda: rt
    return TestClient(app), rt, legacy_db, profile_path


def test_onboarding_sandbox_and_admin_auth(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        client, _, legacy_db, _ = _setup_app(tmp)

        # 未認証でも templates は Sandbox Demo モードで取得可能 (内部パス非露出)
        r_anon = client.get("/api/bridge/onboarding/templates")
        assert r_anon.status_code == 200
        body_anon = r_anon.json()
        assert body_anon["sandbox_mode"] is True
        assert body_anon["profile_path"] is None
        assert len(body_anon["templates"]) >= 3

        # 不正なキーは 401
        assert client.get("/api/bridge/onboarding/templates", headers={"X-AISB-Key": "invalid"}).status_code == 401

        # 一般ロールも Sandbox モード扱い
        r_sales = client.get("/api/bridge/onboarding/templates", headers={"X-AISB-Key": "k-sales"})
        assert r_sales.status_code == 200
        assert r_sales.json()["sandbox_mode"] is True

        # Admin はフルモード
        r_admin = client.get("/api/bridge/onboarding/templates", headers={"X-AISB-Key": "k-admin"})
        assert r_admin.status_code == 200
        assert r_admin.json()["sandbox_mode"] is False
        assert r_admin.json()["profile_path"] is not None

        # Sandbox モード: 組み込みテンプレート以外の接続先は 403 (SSRF / 任意ファイル読取防止)
        r_forbid = client.post("/api/bridge/onboarding/probe", json={
            "type": "sql",
            "config": {"dsn": f"sqlite:///{legacy_db}"},
        })
        assert r_forbid.status_code == 403

        # Sandbox モード: 組み込みテンプレートと完全一致する接続先は免認証で probe 可能
        monkeypatch.setenv("AISB_LEGACY_DB_PATH", legacy_db)
        sandbox_sql = body_anon["templates"][0]["source"]
        r_sb = client.post("/api/bridge/onboarding/probe", json={
            "type": sandbox_sql["type"],
            "config": sandbox_sql["config"],
        })
        assert r_sb.status_code == 200
        assert r_sb.json()["ok"] is True

        # Sandbox モード: file のパストラバーサルは 403
        sandbox_file = body_anon["templates"][1]["source"]
        r_trav = client.post("/api/bridge/onboarding/preview", json={
            "source_name": "sb_file",
            "type": sandbox_file["type"],
            "config": sandbox_file["config"],
            "entity": {"name": "X", "pk": "id", "text": ["id"], "options": {"path": "../../etc/passwd"}},
        })
        assert r_trav.status_code == 403

        # publish は常に bridge_admin 必須
        r_pub = client.post("/api/bridge/onboarding/publish", json={"source": {"name": "x", "type": "sql", "config": {}, "entities": []}})
        assert r_pub.status_code == 403
        r_pub_sales = client.post("/api/bridge/onboarding/publish", headers={"X-AISB-Key": "k-sales"}, json={"source": {"name": "x", "type": "sql", "config": {}, "entities": []}})
        assert r_pub_sales.status_code == 403


def test_onboarding_probe_sql_and_file():
    with tempfile.TemporaryDirectory() as tmp:
        client, _, legacy_db, _ = _setup_app(tmp)
        hdr = {"X-AISB-Key": "k-admin"}

        # SQL 接続・自動検出
        r = client.post("/api/bridge/onboarding/probe", headers=hdr, json={
            "type": "sql",
            "config": {"dsn": f"sqlite:///{legacy_db}"},
        })
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["resources"][0]["name"] == "staff"
        assert body["resources"][0]["row_count"] == 3
        col_names = [c["name"] for c in body["resources"][0]["columns"]]
        assert col_names == ["id", "name", "dept", "role"]

        # File 接続・自動検出
        r2 = client.post("/api/bridge/onboarding/probe", headers=hdr, json={
            "type": "file",
            "config": {"base_dir": tmp, "encoding": "cp932"},
        })
        assert r2.status_code == 200
        names = [x["name"] for x in r2.json()["resources"]]
        assert "products.csv" in names


def test_onboarding_preview_and_dry_run_do_not_pollute_store():
    with tempfile.TemporaryDirectory() as tmp:
        client, rt, legacy_db, _ = _setup_app(tmp)
        hdr = {"X-AISB-Key": "k-admin"}
        entity = {
            "name": "Staff",
            "pk": "id",
            "title": "name",
            "label": "従業員",
            "text": ["name", "dept", "role"],
            "acl": {"tenant": "acme", "roles": ["hr", "manager"], "depts": "$dept"},
            "options": {"table": "staff"},
        }

        # Step 2-3: Preview
        rp = client.post("/api/bridge/onboarding/preview", headers=hdr, json={
            "source_name": "hr_db",
            "type": "sql",
            "config": {"dsn": f"sqlite:///{legacy_db}"},
            "entity": entity,
            "limit": 5,
        })
        assert rp.status_code == 200
        pdata = rp.json()
        assert pdata["total_fetched"] == 3
        vis = {x["id"]: x["visible_count"] for x in pdata["persona_visibility"]}
        assert vis["hr"] == 3
        assert vis["manager"] == 1  # 経理部の鈴木花子のみ
        assert vis["sales"] == 0
        assert vis["other"] == 0

        # Step 4: Dry-Run (インメモリ検索・多権限比較)
        rd = client.post("/api/bridge/onboarding/dry-run", headers=hdr, json={
            "source_name": "hr_db",
            "type": "sql",
            "config": {"dsn": f"sqlite:///{legacy_db}"},
            "entity": entity,
            "query": "経理部 鈴木",
        })
        assert rd.status_code == 200
        ddata = rd.json()
        assert ddata["indexed_sample_count"] == 3
        comp = {c["persona_id"]: c for c in ddata["comparisons"]}
        assert comp["manager"]["hit_count"] == 1
        assert comp["sales"]["hit_count"] == 0
        assert comp["other"]["hit_count"] == 0

        # 本番ストアは一切汚染されていないこと
        assert rt.retriever.size() == 0
        assert len(rt.store.all_docs()) == 0


def test_onboarding_publish_backup_reload_and_sync():
    with tempfile.TemporaryDirectory() as tmp:
        client, rt, legacy_db, profile_path = _setup_app(tmp)
        hdr = {"X-AISB-Key": "k-admin"}
        source_draft = {
            "name": "hr_db",
            "type": "sql",
            "config": {"dsn": f"sqlite:///${{TEST_NONEXISTENT_ENV:-{legacy_db}}}"},
            "entities": [{
                "name": "Staff",
                "pk": "id",
                "title": "name",
                "text": ["name", "dept", "role"],
                "acl": {"tenant": "acme", "roles": ["hr"], "depts": "$dept"},
                "options": {"table": "staff"},
            }],
        }

        # Step 5: Publish + trigger_sync
        r = client.post("/api/bridge/onboarding/publish", headers=hdr, json={
            "source": source_draft,
            "trigger_sync": True,
        })
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["backup_path"] == f"{profile_path}.bak"
        assert os.path.exists(body["backup_path"])
        assert body["sync"]["upserted"] == 3
        assert rt.retriever.size() == 3

        # ${ENV_VAR} プレースホルダが展開されずに YAML に残っていること
        saved_yaml = open(profile_path, encoding="utf-8").read()
        assert "${TEST_NONEXISTENT_ENV:-" in saved_yaml

        # UI ページ自体も 200 を返すこと
        page = client.get("/onboarding")
        assert page.status_code == 200
        assert "Onboarding Wizard" in page.text


def test_onboarding_generate_bundle_all_mount_modes():
    with tempfile.TemporaryDirectory() as tmp:
        client, _, legacy_db, _ = _setup_app(tmp)
        source_draft = {
            "name": "hr_db",
            "type": "sql",
            "config": {"dsn": f"sqlite:///{legacy_db}"},
            "entities": [{
                "name": "Staff",
                "pk": "id",
                "title": "name",
                "text": ["name", "dept"],
                "options": {"table": "staff"},
            }],
        }
        for mode, expected_file in [
            ("caddy_proxy", "Caddyfile.snippet"),
            ("nginx_proxy", "nginx.conf.snippet"),
            ("aisb_embed_host", "start_embed.sh"),
            ("chrome_extension", "extension_profile.json"),
            ("script_tag", "embed_snippet.html"),
        ]:
            r = client.post("/api/bridge/onboarding/generate-bundle", json={
                "legacy_system": {
                    "name": "販売管理システム",
                    "slug": "sales-erp",
                    "public_domain": "aisync.0101.click",
                    "target_url": "http://127.0.0.1:5020",
                    "bridge_port": 5021,
                    "mount_mode": mode,
                },
                "identity": {"mode": "http_header", "tenant": "acme"},
                "source": source_draft,
            })
            assert r.status_code == 200
            data = r.json()
            assert data["gateway_filename"] == expected_file
            assert data["sandbox_mode"] is True
            assert "hr_db" in data["bridge_yaml"]
            assert len(data["checklist"]) >= 4


def test_sql_probe_detects_json_value_column():
    with tempfile.TemporaryDirectory() as tmp:
        client, _, _, _ = _setup_app(tmp)
        hdr = {"X-AISB-Key": "k-admin"}

        json_db = os.path.join(tmp, "erp_kv.db")
        conn = sqlite3.connect(json_db)
        conn.execute("CREATE TABLE employees (key TEXT PRIMARY KEY, key_json TEXT, value TEXT)")
        conn.execute(
            "INSERT INTO employees VALUES (?,?,?)",
            (
                "E1",
                '["E1"]',
                json.dumps(
                    {"Id": "E1", "Name": "山田太郎", "Department": "営業部", "Position": "主任"},
                    ensure_ascii=False,
                ),
            ),
        )
        conn.execute("CREATE TABLE plain_items (id TEXT PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO plain_items VALUES (?,?)", ("I1", "部品A"))
        conn.execute("CREATE TABLE empty_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE non_json_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO non_json_kv VALUES (?,?)", ("K1", "not-a-json-object"))
        conn.commit()
        conn.close()

        r = client.post("/api/bridge/onboarding/probe", headers=hdr, json={
            "type": "sql",
            "config": {"dsn": f"sqlite:///{json_db}"},
        })
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        by_name = {res["name"]: res for res in body["resources"]}

        emp = by_name["employees"]
        assert emp["kind"] == "table"
        assert emp["row_count"] == 1
        assert [c["name"] for c in emp["columns"]] == ["key", "key_json", "value"]
        assert emp["json_column"] == "value"
        assert emp["json_fields"] == ["Id", "Name", "Department", "Position"]

        assert "json_column" not in by_name["plain_items"]
        assert "json_column" not in by_name["empty_kv"]
        assert "json_column" not in by_name["non_json_kv"]


def test_multi_entity_bundle_zip_and_publish(monkeypatch):
    # extract_env_vars の重複除去・順序保持・デフォルト値抽出
    extracted = extract_env_vars(
        "dsn: sqlite:///${AISB_DB_PATH:-./erp.db}\n"
        "token: ${AISB_API_TOKEN}\n"
        "dup: ${AISB_DB_PATH}\n"
        "url: ${AISB_URL:-http://localhost:5010}\n"
    )
    assert extracted == [
        ("AISB_DB_PATH", "./erp.db"),
        ("AISB_API_TOKEN", ""),
        ("AISB_URL", "http://localhost:5010"),
    ]

    with tempfile.TemporaryDirectory() as tmp:
        client, rt, legacy_db, profile_path = _setup_app(tmp)
        hdr = {"X-AISB-Key": "k-admin"}

        # 実行環境にシークレットが入っていても .env.example / bridge.yaml に漏洩しないこと
        monkeypatch.setenv("TEST_REAL_SECRET_TOKEN", "SUPER_SECRET_DO_NOT_LEAK")

        multi_source = {
            "name": "multi_hr_db",
            "type": "sql",
            "config": {
                "dsn": f"sqlite:///${{TEST_ERP_DB_PATH:-{legacy_db}}}",
                "note_token": "${TEST_REAL_SECRET_TOKEN}",
            },
            "entities": [
                {
                    "name": "Staff",
                    "pk": "id",
                    "title": "name",
                    "label": "従業員",
                    "text": ["name", "dept", "role"],
                    "acl": {"tenant": "acme", "roles": ["hr", "manager"], "depts": "$dept"},
                    "options": {"table": "staff"},
                },
                {
                    "name": "StaffRole",
                    "pk": "id",
                    "title": "role",
                    "label": "役職",
                    "text": ["role", "dept"],
                    "acl": {"tenant": "acme", "roles": ["hr"]},
                    "options": {"query": "SELECT id, dept, role FROM staff"},
                },
            ],
        }
        payload = {
            "legacy_system": {
                "name": "統合人事システム",
                "slug": "hr-suite",
                "public_domain": "aisync.0101.click",
                "target_url": "http://127.0.0.1:5030",
                "bridge_port": 5031,
                "mount_mode": "caddy_proxy",
            },
            "identity": {"mode": "http_header", "tenant": "acme"},
            "source": multi_source,
        }

        # 1. generate-bundle (Admin)
        rb = client.post("/api/bridge/onboarding/generate-bundle", headers=hdr, json=payload)
        assert rb.status_code == 200
        bdata = rb.json()
        assert bdata["sandbox_mode"] is False
        assert bdata["profile_path"] == profile_path
        assert "Staff" in bdata["bridge_yaml"]
        assert "StaffRole" in bdata["bridge_yaml"]
        assert "${TEST_ERP_DB_PATH:-" in bdata["bridge_yaml"]
        assert "SUPER_SECRET_DO_NOT_LEAK" not in bdata["bridge_yaml"]

        # 2. download-bundle (Admin) -> ZIP 検証
        rz = client.post("/api/bridge/onboarding/download-bundle", headers=hdr, json=payload)
        assert rz.status_code == 200
        assert rz.headers["content-type"] == "application/zip"
        assert 'filename="aisb-deploy-hr-suite.zip"' in rz.headers.get("content-disposition", "")

        with zipfile.ZipFile(io.BytesIO(rz.content)) as zf:
            names = set(zf.namelist())
            assert names == {
                "aisb-deploy-hr-suite/bridge.yaml",
                "aisb-deploy-hr-suite/Caddyfile.snippet",
                "aisb-deploy-hr-suite/.env.example",
                "aisb-deploy-hr-suite/docker-compose.yml",
                "aisb-deploy-hr-suite/verify.sh",
                "aisb-deploy-hr-suite/README_DEPLOY.md",
            }
            yaml_in_zip = zf.read("aisb-deploy-hr-suite/bridge.yaml").decode("utf-8")
            env_in_zip = zf.read("aisb-deploy-hr-suite/.env.example").decode("utf-8")
            compose_in_zip = zf.read("aisb-deploy-hr-suite/docker-compose.yml").decode("utf-8")
            verify_in_zip = zf.read("aisb-deploy-hr-suite/verify.sh").decode("utf-8")
            readme_in_zip = zf.read("aisb-deploy-hr-suite/README_DEPLOY.md").decode("utf-8")
            caddy_in_zip = zf.read("aisb-deploy-hr-suite/Caddyfile.snippet").decode("utf-8")

            assert "Staff" in yaml_in_zip and "StaffRole" in yaml_in_zip
            assert "${TEST_ERP_DB_PATH:-" in yaml_in_zip
            assert "${TEST_REAL_SECRET_TOKEN}" in yaml_in_zip
            assert "SUPER_SECRET_DO_NOT_LEAK" not in yaml_in_zip
            assert "SUPER_SECRET_DO_NOT_LEAK" not in env_in_zip
            assert "TEST_ERP_DB_PATH=" in env_in_zip
            assert "TEST_REAL_SECRET_TOKEN=" in env_in_zip
            assert "AISB_AI_PROVIDER" in env_in_zip
            assert "統合人事システム" in readme_in_zip
            assert "hr-suite" in readme_in_zip
            assert "caddy_proxy" in readme_in_zip
            assert "docker compose up -d" in readme_in_zip
            assert "verify.sh" in readme_in_zip
            assert "Staff" in readme_in_zip and "StaffRole" in readme_in_zip
            assert "aisync.0101.click" in caddy_in_zip
            parsed_compose = yaml.safe_load(compose_in_zip)
            assert set(parsed_compose["services"].keys()) == {"aisb-bridge"}
            assert "./bridge.yaml:/app/config/bridge.yaml:ro" in parsed_compose["services"]["aisb-bridge"]["volumes"]
            assert "/api/health" in verify_in_zip and "/api/bridge/audit/verify" in verify_in_zip

        # 3. publish (多エンティティ + 初回同期)
        rp = client.post("/api/bridge/onboarding/publish", headers=hdr, json={
            "source": multi_source,
            "trigger_sync": True,
        })
        assert rp.status_code == 200
        pdata = rp.json()
        assert pdata["ok"] is True
        assert pdata["sync"]["upserted"] == 6  # Staff 3件 + StaffRole 3件
        assert rt.retriever.size() == 6


def test_download_bundle_sandbox_mode_and_safety():
    assert is_sandbox_source_safe("file", [{"options": {"path": "ok.csv"}}]) is True
    assert is_sandbox_source_safe("file", [{"options": {"path": "ok.csv"}}, {"options": {"path": "../secret.csv"}}]) is False
    assert is_sandbox_source_safe("sql", [{"options": {"table": "staff"}}]) is True

    with tempfile.TemporaryDirectory() as tmp:
        client, _, legacy_db, profile_path = _setup_app(tmp)
        payload = {
            "legacy_system": {
                "name": "営業デモ",
                "slug": "sales-demo",
                "public_domain": "aisync.0101.click",
                "target_url": "http://127.0.0.1:5010",
                "bridge_port": 5011,
                "mount_mode": "nginx_proxy",
            },
            "identity": {"mode": "demo_switcher", "tenant": "acme"},
            "source": {
                "name": "sb_only_src",
                "type": "sql",
                "config": {"dsn": f"sqlite:///${{AISB_DEMO_DB:-{legacy_db}}}"},
                "entities": [{
                    "name": "Staff",
                    "pk": "id",
                    "title": "name",
                    "text": ["name", "dept"],
                    "options": {"table": "staff"},
                }],
            },
        }
        # 未認証 (Sandbox) でも単一 source ZIP をダウンロード可能
        r = client.post("/api/bridge/onboarding/download-bundle", json=payload)
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = set(zf.namelist())
            assert "aisb-deploy-sales-demo/nginx.conf.snippet" in names
            yaml_text = zf.read("aisb-deploy-sales-demo/bridge.yaml").decode("utf-8")
            readme_text = zf.read("aisb-deploy-sales-demo/README_DEPLOY.md").decode("utf-8")
            assert "sb_only_src" in yaml_text
            # サーバ側の auth / api_keys / profile_path が漏洩しないこと
            assert "k-admin" not in yaml_text
            assert profile_path not in yaml_text
            assert profile_path not in readme_text

        # Sandbox モードで file パストラバーサルを含む source は 400 で拒否
        bad_file_payload = {
            "legacy_system": {"name": "X", "slug": "x"},
            "identity": {"mode": "demo_switcher"},
            "source": {
                "name": "bad_file",
                "type": "file",
                "config": {"base_dir": tmp},
                "entities": [{"name": "Secret", "pk": "id", "text": ["id"], "options": {"path": "../../etc/passwd"}}],
            },
        }
        r_bad = client.post("/api/bridge/onboarding/download-bundle", json=bad_file_payload)
        assert r_bad.status_code == 400

        # 不正な source (entities 空) も 400
        r_empty = client.post("/api/bridge/onboarding/download-bundle", json={
            "legacy_system": {"name": "X", "slug": "x"},
            "identity": {},
            "source": {"name": "empty", "type": "sql", "config": {"dsn": "sqlite:///x.db"}, "entities": []},
        })
        assert r_empty.status_code == 400


def _collect_yaml_keys(obj) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys |= _collect_yaml_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            keys |= _collect_yaml_keys(item)
    return keys


def test_bundle_zip_docker_compose_yaml_injection_and_env_extraction(monkeypatch):
    # [A-Z][A-Z0-9_]* のみ抽出し、小文字や先頭アンダースコアは無視されること
    assert extract_env_vars(
        "a: ${DB_DSN}\nb: ${API_TOKEN:-fallback}\nc: ${lowercase_var}\nd: ${_PRIVATE}\n"
    ) == [("DB_DSN", ""), ("API_TOKEN", "fallback")]

    monkeypatch.setenv("DB_DSN", "postgresql://user:REAL_SECRET_PASS@db:5432/prod")
    monkeypatch.setenv("API_TOKEN", "REAL_BEARER_TOKEN_12345")

    with tempfile.TemporaryDirectory() as tmp:
        client, _, _, _ = _setup_app(tmp)
        hdr = {"X-AISB-Key": "k-admin"}
        payload = {
            "legacy_system": {
                "name": 'Evil ERP":\n  privileged: true\n  evil_key: \'x\'',
                "slug": "evil-erp",
                "public_domain": 'evil.local"\n  image: attacker/backdoor:latest',
                "target_url": "http://127.0.0.1:5010\n  privileged: true",
                "bridge_port": 5041,
                "mount_mode": "caddy_proxy",
            },
            "identity": {
                "mode": "http_header\n  privileged: true",
                "tenant": "acme\n  admin: true",
            },
            "source": {
                "name": "prod_db",
                "type": "sql",
                "config": {
                    "dsn": "${DB_DSN}",
                    "api_token": "${API_TOKEN}",
                },
                "entities": [{
                    "name": "Order",
                    "pk": "id",
                    "title": "title",
                    "text": ["title"],
                    "options": {"table": "orders"},
                }],
            },
        }
        r = client.post("/api/bridge/onboarding/download-bundle", headers=hdr, json=payload)
        assert r.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = set(zf.namelist())
            assert {
                "aisb-deploy-evil-erp/docker-compose.yml",
                "aisb-deploy-evil-erp/.env.example",
                "aisb-deploy-evil-erp/verify.sh",
                "aisb-deploy-evil-erp/bridge.yaml",
            } <= names

            compose_text = zf.read("aisb-deploy-evil-erp/docker-compose.yml").decode("utf-8")
            parsed = yaml.safe_load(compose_text)
            assert isinstance(parsed, dict)
            assert set(parsed.keys()) == {"services", "volumes"}
            assert set(parsed["services"].keys()) == {"aisb-bridge"}

            # 改行/コロン/クォートを含めても YAML キー注入されていないこと
            all_keys = _collect_yaml_keys(parsed)
            assert "privileged" not in all_keys
            assert "evil_key" not in all_keys
            assert "admin" not in all_keys

            svc = parsed["services"]["aisb-bridge"]
            assert "./bridge.yaml:/app/config/bridge.yaml:ro" in svc["volumes"]
            assert svc["ports"] == ["127.0.0.1:${AISB_BRIDGE_PORT:-5041}:5011"]
            assert "no-new-privileges:true" in svc["security_opt"]

            # .env.example に DB_DSN / API_TOKEN が抽出され、環境変数の平文シークレットは漏洩しないこと
            env_text = zf.read("aisb-deploy-evil-erp/.env.example").decode("utf-8")
            assert "DB_DSN=" in env_text
            assert "API_TOKEN=" in env_text
            assert "REAL_SECRET_PASS" not in env_text
            assert "REAL_BEARER_TOKEN_12345" not in env_text

            # verify.sh の基本構造と実行パーミッション確認
            verify_info = zf.getinfo("aisb-deploy-evil-erp/verify.sh")
            assert (verify_info.external_attr >> 16) & 0o111
            verify_text = zf.read("aisb-deploy-evil-erp/verify.sh").decode("utf-8")
            assert "/api/health" in verify_text
            assert "/api/bridge/sync" in verify_text
