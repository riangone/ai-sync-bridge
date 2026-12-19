# AI-Sync Bridge

既存システムを改修せず、読み取り専用の接続でデータを取り込み、**LLM 呼び出し前の default-deny ACL** と **ハッシュチェーン監査ログ** で安全に AI 回答を提供する、**閉域対応 AI 接入基盤（FDE PoC アクセラレータ）** です。

汎用の AI RAG / サイドバー SaaS ではなく、**「既存システムを触れない・閉域要件がある・越権や情報漏洩を許せない」現場向け**の基盤（および将来の「跨システム権限境界ゲートウェイ」の土台）として位置付けています。

現在の段階はデモ・PoC です。本番導入の前に「[実装状況](#実装状況)」を確認してください。

- 公開デモ: https://aisync.0101.click/
- 概要仕様書: [`presentation/bridge-spec.html`](presentation/bridge-spec.html)(A4 印刷可)
- 説明用スライド: [`presentation/legacy-rag-spec.html`](presentation/legacy-rag-spec.html)
- ロードマップ: [`docs/roadmap.md`](docs/roadmap.md)
- 初期の設計仕様(現行実装とは不一致): [`docs/original-design-spec.md`](docs/original-design-spec.md)

## ブランチ構成と収束方針

このリポジトリは複数の検証ブランチ（および git worktree）が併存しています。**現在のブランチ `pre-a2a` は A2A を含まない最小構成ベースライン**です。

| ブランチ | worktree / 状態 | 主な内容 |
|---|---|---|
| `pre-a2a` (現在) | `/home/ubuntu/ws/ai-sync-bridge` | 非 A2A ベースライン。`main` 未マージの独自実装（`api_acl.py` / `pii_redactor.py` / `LocalOpenAICompatProvider` / `/api/feedback`）を保持 |
| `agent-gateway-api` | `/home/ubuntu/ws/ai-sync-bridge-a2a` | 最先端の統合候補。A2A 1.0、`/mcp`、OIDC/JWKS、pgvector、`/metrics`、テナント配額、`deploy/`、CI、`agent_gateway.py` を収録 |
| `a2a-live` / `origin/main` | `main` は 3 コミット遅れ | A2A 公開デモとランディング資料（`agent-gateway-api` の 1 コミット前） |
| `feat/poc-readiness` | `/home/ubuntu/ws/ai-sync-bridge-poc` | PoC 運用強化（`/metrics`、バックアップ、監査検証スケジュール、レート制限） |
| `feat/p0-p2-demo-hardening` | 参照用（`main` にマージ済み） | 評価ゲート、用語集、定型クエリ、SQL 削除検出、stdio MCP、CI |
| `feat/a2a-crm-federation` | 参照用（`main` にマージ済み） | ERP / CRM / 物流の 3 システム連邦、オフライン導入キット |
| `tag: demo-frozen` | 凍結 | 旧業種デモ（dealer / realestate / koseki / nenkin） |

収束時は **`agent-gateway-api` を主線候補とし、`pre-a2a` 固有の `api_acl.py` / `/api/feedback`（および重複しない `pii_redactor.py` の差分）を選別移植する**方針です。手順の詳細は [`docs/roadmap.md`](docs/roadmap.md) を参照してください。

## 構成

| パス | 内容 |
|---|---|
| `ai-api-server/` | FastAPI の API サーバー |
| `ai-api-server/app/bridge/` | Connector、差分同期、ACL、検索、権限内 RAG、監査ログ |
| `packages/aisb-core/` | サイドパネルの共通コードと、組込み用ミドルウェア |
| `chrome-extension/` | Chrome 拡張版のサイドパネル |
| `demo-legacy-system/` | 模擬の業務システム。公開デモは製造業 ERP の1本のみ |
| `demo-legacy-system-{dealer,realestate,koseki,nenkin}/` | 撤退した業種デモ。pm2・Caddy・landing から外し、git タグ `demo-frozen` で凍結している(開発はしない) |
| `landing/` | デモの入口ページとアーキテクチャ資料 |
| `presentation/` | 仕様書と提案資料 |
| `ops/` | OpenCode サーバーのサンドボックス設定 |

## ブリッジの流れ

```
既存の API / DB / 出力ファイル
  → Connector(読み取りのみ)
  → SyncEngine(行ハッシュで差分判定、変更行だけ再埋め込み)
  → BridgeStore(文書・ベクトル・カーソルを永続化)
  → Retriever + ACL(権限フィルタの後に BM25 + ベクトル)
  → GroundedAnswerer(権限内の文書だけを LLM に渡す)
  → AuditLog(同期・検索・回答をハッシュチェーンで記録)
```

取り込み対象・権限・接続方法は導入先ごとの YAML に書きます。例は [`demo-legacy-system/aisb_profile/bridge.yaml`](demo-legacy-system/aisb_profile/bridge.yaml) です。ブリッジを設定しているデモは ERP だけです。

## 起動

Python 3.12 の環境で確認しています。各ディレクトリに仮想環境を作り、依存関係を入れます。

```bash
cd ai-api-server && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cd ../demo-legacy-system && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

ERP デモだけを動かす場合:

```bash
(cd demo-legacy-system && .venv/bin/python -m uvicorn main:app --port 5010) &
(cd ai-api-server && ./start-erp.sh) &
```

公開経路(リバースプロキシ経由)の ERP デモは、最初にロールを選んで入ります。パスワードはなく、認証ではありません。画面と JSON API の権限は `demo-legacy-system/demo_roles.py` が `aisb_profile/bridge.yaml` の定義に従って判定します。権限制御に未対応の AI パネルは管理者ロールにだけ表示します(表示の制御のみで、API 側は制限していません)。ロール選択と権限制御があるのは ERP デモだけです。

デモは pm2 で起動します(`ecosystem.config.js` に載っているのは ERP のみ)。データを毎日初期状態へ戻す `ops/reset-demo-data.sh` も ERP だけを対象にしています。

```bash
pm2 start ecosystem.config.js
```

LLM の接続先は `ai-api-server/ai-provider.sh` の `AISB_AI_PROVIDER` で選びます(`mock` / `opencode` / `opencode-cli` / `antigravity` / `openai` / `gemini` / `local-llm` / `ollama` / `vllm` / `openai-compatible`)。未設定なら `mock` です。`start-*.sh` は既定で `antigravity` を使うため、CLI がない環境では `AISB_AI_PROVIDER=mock` または `local-llm` を指定してください。

## テスト・評価ゲート・実測

```bash
cd ai-api-server
.venv/bin/python tests/test_bridge.py
.venv/bin/python tests/test_ai_guard.py
.venv/bin/python tests/test_operator_auth.py
.venv/bin/python tests/test_public_surface.py
# pytest 形式のテスト(api_acl / pii_redactor / local-llm / feedback)
PYTHONPATH=.:$(ls -d .venv/lib/python*/site-packages | head -1) pytest tests/test_api_acl_and_pii.py tests/test_feedback.py -v
# 検索品質の評価ゲート(擬似埋め込みでの再現率確認・ACL漏洩0件確認)
.venv/bin/python scripts/eval_bridge.py --profile ../demo-legacy-system/aisb_profile/bridge.yaml --min-recall 0.0
.venv/bin/python scripts/bench_bridge.py --docs 10000
cd ../demo-legacy-system
.venv/bin/python tests/test_demo_roles.py
```

## 実装状況

以下は `pre-a2a` ブランチ時点の状態です。

| 項目 | 状態 |
|---|---|
| 差分同期、ACL、ハイブリッド検索、権限内 RAG、監査チェーン | 実装・試験済み |
| 検索品質の評価ゲート(`evals/retrieval_gate.json`) | 実装済み。`ngram-hash-64` で `recall@5=0.362 / MRR=0.317 / 棄却=1.00 / 漏洩=0件`(実埋め込みでの再計測は未実施) |
| 全 API への RBAC / ACL(`app/services/api_acl.py`) | 実装・単体テスト済み。既定 `AISB_API_ACL_ENABLED=false`(デモ互換)、`true` で全 `/api/*` を強制(`/api/bridge/*` は独自 ACL、`/api/health` と POST `/api/feedback` は免除) |
| 個人情報の基礎マスキング(`app/services/pii_redactor.py`) | 実装・単体テスト済み(メール・日本電話番号・キーワード近傍マイナンバー・Luhn クレジットカード)。出力側は既定 ON、LLM 送信前は `AISB_PII_REDACT_OUTBOUND=true` で全実 LLM プロバイダに適用 |
| 完全閉域での AI 回答(`LocalOpenAICompatProvider`) | 実装・単体テスト済み(`local-llm` / `ollama` / `vllm` / `openai-compatible`)。実 Ollama / vLLM との疎通検証は未実施 |
| 出力ガード(`app/services/ai_guard.py`) | 実装・試験済み(ツール default-deny、パス・IP・秘密鍵・API キー・JWT/Bearer の伏せ字化) |
| 実 LLM での AI 回答 | antigravity で ERP デモの1問を確認した範囲。精度評価は未実施 |
| OpenAI / Gemini の実接続 | 未検証(両プロバイダとも埋め込み失敗時は fail loud に統一) |
| ODBC 接続(SQL Server / Oracle / Access) | コードのみ。試験は SQLite のみ |
| sqlite-vec | この aarch64 サーバーでは読み込めない |
| SSO / OIDC、権限の自動同期 | `pre-a2a` では未実装(`agent-gateway-api` ブランチには `oidc.py` あり) |
| A2A / MCP / 運用メトリクス / テナント配額 | `pre-a2a` には未収録(`agent-gateway-api` ブランチ側で実装) |
| 業務パネルの実データ接続 | デモモード専用のものが多い |
| ワークフローの定期実行、プッシュ通知の送信 | 未実装 |

実測値は `presentation/bridge-spec.html` の第7章にあります。現状で応答できる目安は 1 万件程度までです。
