# AI-Sync Bridge ロードマップ

> 更新日: 2026-12-19
> 対象方針: **「既存システム無改修・閉域対応の AI 接続基盤（FDE PoC アクセラレータ）」→「跨システム権限境界ゲートウェイ」**

---

## 1. 明確な位置付けと非ゴール（スコープ制限）

### やること
- **不変条件を製品価値の中核にする**
  1. 読み取り専用接続（SQL / HTTP 一覧 / cp932 固定長・CSV/TSV）
  2. LLM 呼び出し前の **default-deny ACL**（テナント越境不可・部門制限・監査ログ）
  3. 改ざん検知可能な **ハッシュチェーン監査ログ**
  4. 閉域・オンプレで完結できる **ローカル LLM / 基礎 PII 脱敏 / 出力ガード**
  5. 複数システム間を繋ぐ際の **権限縮退（Attenuation）・決定論的状態遷移・Draft + HITL**

### やらないこと（凍結・撤退）
- 汎用 AI RAG / サイドバー SaaS としての横展開
- 旧 4 業種デモ（dealer / realestate / koseki / nenkin：`demo-frozen` タグで凍結維持）
- 実験用アプリ（AgentDex / ペット系デモ等）をコア基盤のリリースブロッカーにすること（必要なら別リポジトリまたは `examples/` へ分離）

---

## 2. ブランチ収束手順（安全・非破壊）

現状の 3 worktree を破壊せず、1 本の主線に収束する。

| ブランチ | 役割 | 残すべき差分 |
|---|---|---|
| `agent-gateway-api` (`/home/ubuntu/ws/ai-sync-bridge-a2a`) | **主線統合ベース候補** | A2A 1.0、`/mcp`、OIDC/JWKS、pgvector、`/metrics`、テナント配額、`deploy/`、CI、`agent_gateway.py` |
| `pre-a2a` (`/home/ubuntu/ws/ai-sync-bridge`) | 非 A2A ベースライン（本作業場所） | `api_acl.py`（全 `/api/*` RBAC）、`/api/feedback`（SMTP 通知）、`OpenCodeCliProvider` 重複整理、今回のコア修正・テスト・本ロードマップ |
| `feat/poc-readiness` (`/home/ubuntu/ws/ai-sync-bridge-poc`) | 参照用 | `agent-gateway-api` に内包済みか `git log agent-gateway-api..feat/poc-readiness` で確認後にアーカイブ |
| `main` / `a2a-live` | 公開デモ追跡用 | 統合完了後に fast-forward / PR で一本化 |

### 収束チェックリスト
1. `pre-a2a` の未コミット作業を分離:
   - `ops/demo-simulator/` および `demo-legacy-system/{main.py,templates/base.html,templates/simulator_log.html}` を別ブランチへ退避するか、`demo_roles.py` に `/simulator-log` の分類を追加して `test_demo_roles.py` を復旧させる。
   - `docs/zenn-*` / `landing/zenn-*` / `ops/build_zenn_html.py` は記事資産として別途コミットまたはコンテンツ専用ディレクトリへ整理する。
2. `agent-gateway-api` 側へ `pre-a2a` 固有コミットを選別移植（`cherry-pick` は衝突しやすいためパッチ確認ベース）:
   - `app/services/api_acl.py`（`/api/mcp`, `/a2a`, `/api/agent-gateway` を免除または統合ポリシー化）
   - `app/routers/feedback.py` + `tests/test_feedback.py`（需要検証フックとして維持する場合）
   - `ai_client.py` の `OpenCodeCliProvider` 重複有無・`OpenAIProvider.embed` の fail-loud・`_maybe_redact_outbound`・`file.py` のパストラバーサル防止・`runtime.py` の `get_doc` 化・`ai_guard.py` の JWT/Bearer 伏せ字化
3. `scripts/test-all.sh` と `.github/workflows/ci.yml` を単一の必須チェックに統一し、以下を全実行:
   - `ai-api-server/tests/*`（unittest 風スクリプト + pytest の両方）
   - `demo-legacy-system/tests/test_demo_roles.py`
   - `packages/aisb-core/tests/*`
   - `scripts/eval_bridge.py`（漏洩 0 件をハードゲート化）
4. `pre-a2a` / `feat/poc-readiness` を読み取り専用の参照タグ（例: `archive/pre-a2a-202612`）に切り、日常開発を `main` + 短期 feature ブランチに戻す。

---

## 3. フェーズ別ロードマップ

### Phase 0: 主線収束と止血（1〜2 週間）
- **タスク**
  1. 上記ブランチ収束チェックリストを完了し、`demo-legacy-system/tests/test_demo_roles.py` を green に戻す。
  2. `ai-api-server/.venv` に `pytest` を正式依存（`requirements-dev.txt`）として分離追加し、テスト実行方法を 1 コマンド化。
  3. 実 **Ollama / vLLM** サーバー（例: `qwen2.5:7b` + `bge-m3`）で `LocalOpenAICompatProvider` の `complete` / `embed` / `health_check` を端到端で実測し、結果を記録。
  4. `AISB_API_ACL_ENABLED=true` 時の本番向け起動テンプレート（Caddy 側での `X-AISB-*` 剥離設定を含む）を `ops/` に追加。
- **完了ゲート（Exit Criteria）**
  - 単一 CI で全テスト + `eval_bridge.py`（漏洩 0 件）が green。
  - 閉域（外部ネットワーク遮断）で `local-llm` による検索・回答・監査検証が 1 回通っていること。

### Phase 1: 単システム閉域 PoC 商用準備（2〜4 週間）
- **タスク**
  1. **検索品質の底上げ**: `evals/retrieval_gate.json` を 20 問 → 40+ 問（dev / holdout 分割）に拡張。実埋め込み（`bge-m3` / `gemini-embedding-2`）＋用語集・定型クエリを適用し、`evals/README.md` に再現値を記録。
  2. **認証・権限の自動化**: OIDC/JWKS（`agent-gateway-api` の `oidc.py`）＋ IdP からのロール/部門同期スクリプト雛形。
  3. **PII 保護の強化**: 基礎正規表現（`pii_redactor.py`）から、可逆トークン化（LLM 応答復元）および監査ログ保存時の脱敏オプションへ統一。
  4. **データ規模・DB 検証**: 1 万件超の導入先向けに `exact_threshold` / pgvector（`agent-gateway-api`）の性能比較を実施。ODBC（SQL Server / Oracle 相当）の接続確認手順書を整備。
  5. **FDE 導入キット整備**: 初回ヒアリング票・`bridge.yaml` 検証コマンド・導入後チェックリスト（ACL 漏洩テスト / 監査チェーン検証 / バックアップ復元検証）。
- **完了ゲート（Exit Criteria）**
  - holdout 評価セットで `recall@5 >= 0.75`（実埋め込み使用時）、**ACL 漏洩 = 0 件**。
  - 仮想顧客データ（1 万〜5 万件）でオフライン手順書のみを使って新規環境に立ち上げ可能。

### Phase 2: 跨システム権限境界ゲートウェイ（1〜2 か月）
- **タスク**
  1. `agent-gateway-api` の `POST /api/agent-gateway/v1/inspect` を独立利用可能な境界プロキシ仕様として整理（OpenAPI / クライアント SDK 例 / 監査レシート形式）。
  2. **多段中継の権限縮退（Attenuation）**: 呼出元 → 中継 → 呼出先で権限集合の積集合しか渡さない不変条件を E2E テストで固定。
  3. **Draft + HITL ワークフロー**: 書き込み系操作は常に草稿作成 → 人間承認 → 実行の確定状態遷移（LLM 非依存）に限定。
  4. **運用観測・課金境界**: `/metrics`（Prometheus）・per-tenant / per-peer クォータ・日次監査チェーン検証アラートを運用テンプレート化。
  5. **パイロット検証**: 1〜2 社の実現場（または 2 システム以上を跨ぐリアルな PoC 案件）で「情シス審査を通るか」を検証し、フィードバックで仕様を削ぎ落とす。
- **完了ゲート（Exit Criteria）**
  - 2 システム横断 PoC で「原権限超過 0 件」「全ホップ監査追跡可能」「HITL 承認なしの更新 0 件」を実証。

---

## 4. 直近 3 アクション（次にすぐ着手すべき順）
1. `demo-legacy-system` の未コミット変更（`/simulator-log`）を整理し、`test_demo_roles.py` を復旧させる。
2. `agent-gateway-api` と `pre-a2a` の差分棚卸し（`api_acl.py` / `pii_redactor.py` / `ai_client.py` / `/api/feedback`）を 1 本の統合 PR にまとめる。
3. 実ローカル LLM（Ollama + `bge-m3`）で `eval_bridge.py` と `bridge/ask` を実測し、現状の擬似埋め込み値（`recall@5=0.362`）を更新する。
