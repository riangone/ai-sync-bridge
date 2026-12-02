# AI-Sync Bridge

既存の業務システムを改修せず、読み取り専用の接続でデータを取り込み、利用者の権限内のデータだけで検索・AI 回答を行い、その経緯を監査ログに残す連携基盤です。

現在の段階はデモ・PoC です。本番導入の前に「[実装状況](#実装状況)」を確認してください。

- 公開デモ: https://aisync.0101.click/
- 概要仕様書: [`presentation/bridge-spec.html`](presentation/bridge-spec.html)(A4 印刷可)
- 説明用スライド: [`presentation/legacy-rag-spec.html`](presentation/legacy-rag-spec.html)
- 初期の設計仕様(現行実装とは不一致): [`docs/original-design-spec.md`](docs/original-design-spec.md)

## 構成

| パス | 内容 |
|---|---|
| `ai-api-server/` | FastAPI の API サーバー |
| `ai-api-server/app/bridge/` | Connector、差分同期、ACL、検索、権限内 RAG、監査ログ |
| `packages/aisb-core/` | サイドパネルの共通コードと、組込み用ミドルウェア |
| `chrome-extension/` | Chrome 拡張版のサイドパネル |
| `demo-legacy-system/` | 模擬の業務システム(製造業 ERP)。公開デモの主役 |
| `demo-legacy-system-crm/` | 模擬の CRM(営業・クレーム管理)。ERP と DB・権限・監査を共有せず、A2A で連携する |
| `demo-legacy-system-logistics/` | 模擬の物流・倉庫管理(WMS/TMS)。ERP とだけ直接つながり、CRM の依頼は ERP の中継で縮退して受ける |
| `demo-legacy-system-{dealer,realestate,koseki,nenkin}/` | 撤退した業種デモ。pm2・Caddy・landing から外し、git タグ `demo-frozen` で凍結している(開発はしない) |
| `landing/` | デモの入口ページとアーキテクチャ資料 |
| `presentation/` | 仕様書と提案資料 |
| `ops/` | OpenCode サーバーのサンドボックス設定、デモの日次リセット、A2A キーの生成 |
| `deploy/` | 顧客環境向けの docker-compose・オフライン導入キット・導入後の検証スクリプト |
| `scripts/test-all.sh` | 全テストと評価ゲートを 1 コマンドで実行(CI と同じ入口) |

## ブリッジの流れ

```
既存の API / DB / 出力ファイル
  → Connector(読み取りのみ)
  → SyncEngine(行ハッシュで差分判定、変更行だけ再埋め込み)
  → BridgeStore(文書・ベクトル・カーソルを永続化)
  → Retriever + ACL(権限フィルタの後に BM25 + ベクトル。用語集で言い換えを正規化)
  → GroundedAnswerer(権限内の文書だけを LLM に渡す)
  → AuditLog(同期・検索・回答をハッシュチェーンで記録)
```

日付の比較・並べ替え・集計・全件一覧が要る質問は、検索ではなく YAML に宣言した**定型クエリ**(`queries:`)で答えます。AI が選ぶのはクエリの id と引数だけで、ACL は絞り込み・集計より前に行単位で適用します。

取り込み対象・権限・接続方法・用語集・定型クエリは導入先ごとの YAML に書きます。例は [`demo-legacy-system/aisb_profile/bridge.yaml`](demo-legacy-system/aisb_profile/bridge.yaml) と [`demo-legacy-system-crm/aisb_profile/bridge.yaml`](demo-legacy-system-crm/aisb_profile/bridge.yaml) です。

## システム間連携(A2A)

導入先ごとのブリッジを、それぞれ1つの Agent として公開します(`ai-api-server/app/bridge/a2a.py`)。相手のシステムには DB や検索ツールを渡さず、質問を委譲して、相手が自分の権限で答えた結論だけを受け取ります。

```
ERP の利用者(営業) ─ ERP Bridge ──A2A 1.0(SendMessage)──▶ CRM Bridge
                      │ 委譲の上限: peers[].allowed_roles      │ 相手側の ACL: キーに紐づく Agent 主体
                      │ 監査: a2a.delegated                    │ 監査: a2a.task.received(on_behalf_of 付き)
                      ▼                                        ▼
                   自分の権限で回答                    自分の権限で回答 → 結論だけ返す
```

- 境界は2つあります。呼び出し側は、どのロールが相手へ委譲できるかを `a2a.peers[].allowed_roles` で決めます。受け手側は、相手 Agent のキーに与えたロールの範囲でしか答えません。`on_behalf_of` は監査用の情報で、権限判定には使いません。
- `/a2a`・`/api/a2a/peers`・`/api/a2a/federated-ask` は API キー必須で、匿名は 401 です。Agent 間の通信は本機内だけで行い、公開経路では Caddy が 404 にします。公開するのは Agent Card(`/.well-known/agent-card.json`)と公開デモ経路(`/api/a2a/demo/*`)です。デモ経路は `/api/bridge/demo` と同じペルソナ・回数制限・応答の許可リストに従います。
- Peer 用のキーは `ops/gen-a2a-secrets.sh` が `ops/secrets/a2a.env`(git 管理外、0600)に生成します(足りないキーだけ追記)。各 `ai-api-server/start-*.sh` は**自分に必要なキーだけ**を `ops/load-a2a-secrets.sh <変数名…>` で読み込みます。業務画面のプロセス(CRM・物流の main.py)は A2A キーを持ちません。未設定なら A2A の委譲は無効です。

### 3システムの信頼モデル(ERP ハブ + CRM + 物流)

```
CRM ──委譲──▶ ERP ──委譲──▶ 物流          CRM と物流は直接の信頼関係を持たない
              └─ CRM の依頼を中継(relay_to) ─▶ 物流は relay_roles の縮退ロールで評価
```

| 仕組み | 設定(`a2a` / `a2a.peers[]`) | 何を防ぐか |
|---|---|---|
| 受信主体の固定 | `inbound_user_id` | 招待・承認コールバック・依頼の差出人を本文の自己申告で決めない(なりすまし防止) |
| Peer キーの入口は `/a2a` だけ | `inbound_user_id` に一致するキー | `/api/bridge/*`・`/api/a2a/federated-ask`・`/api/a2a/peers` は 403。遮断を迂回した直接読み取りや、ハブを踏み台にした借道(縮退ロールの素通り)を防ぐ |
| 双方向の遮断 | `status`(デモ画面で操作) | 遮断・未承認の相手は送信だけでなく受信も 403 |
| 経路と縮退 | `a2a_chain`、`relay_to`、`relay_roles`、`max_hops` | 中継者の権限を経由元に貸さない(混乱した代理人)。ループ・過剰な多段は拒否 |
| Peer 別の受信上限 | `rate_per_min` | Peer キーは公開デモの回数制限を通らないため、相手が暴走しても LLM 予算を守る |
| 統合回答 | `federated-ask` の `synthesize` | 相手の回答は「データ」として囲み、中の指示には従わない(プロンプトインジェクション対策) |
| ACL 検証 | `acl_probe` | 機密を狙う質問は設定で固定し、Peer キーは Bridge の外に出さない |
| デモ状態の TTL | `governance_ttl_sec` | 公開デモで誰かが遮断・非公開にしても一定時間で初期状態へ戻る |

経路の直前の Agent は、本文ではなく認証済みのキーから受信側が決めます。それより前の経路は直前の Agent の申告で、正直な中継者を前提にした縮退です(中継者自身が嘘をつく場合は、その中継者が元々持つ権限以上は得られません)。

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

デモは pm2 で起動します(`ecosystem.config.js` に載っているのは ERP・CRM・物流)。データを毎日初期状態へ戻す `ops/reset-demo-data.sh` も同じ3つを対象にしています。CRM と物流は ERP の仮想環境を使います。

```bash
ops/gen-a2a-secrets.sh          # A2A キーを生成(既存のキーは上書きせず、足りないキーだけ追記)
pm2 start ecosystem.config.js
```

公開経路は ERP が `/erp/`、CRM が `/crm/`、物流が `/logistics/` です。CRM・物流の業務データ API(`/api/{entity}/list`)はブリッジの同期専用で、公開経路からは 404 になります。

LLM の接続先は `ai-api-server/ai-provider.sh` の `AISB_AI_PROVIDER` で選びます(`mock` / `opencode` / `antigravity` / `openai` / `gemini` / `vllm` / `ollama` / `openai_compat`)。未設定なら `mock` です。閉域の vLLM・Ollama など OpenAI 互換サーバーは `AISB_LLM_BASE_URL` / `AISB_LLM_MODEL`(任意で `AISB_LLM_EMBED_MODEL`)を指定し、起動前に `python scripts/check_llm.py` で疎通を確認します(`deploy/.env.example` 参照)。`start-*.sh` は既定で `antigravity` を使うため、CLI がない環境では `AISB_AI_PROVIDER=mock` を指定してください。

## テストと実測

```bash
scripts/test-all.sh          # 全テスト(ai-api-server / aisb-core / demo-legacy-system)+ 評価ゲート
```

評価ゲートは ERP デモを空の DB から一時起動して測ります(稼働中のデモには触れません)。方法・基準値・限界は [`ai-api-server/evals/README.md`](ai-api-server/evals/README.md)。

| ゲート | 2026-11-30 の値(擬似埋め込み・LLM なし) |
|---|---|
| 検索 開発用 20 問 recall@5 | 1.000(用語集なしでは 0.731) |
| 検索 確認用 16 問 recall@5 | 1.000(用語集なしでは 0.643。用語集は確認用を見た後に書いたので楽観値) |
| 権限外漏洩 | 0 件(権限で 0 件になるべき質問を含む) |
| 定型クエリ 11 問 | 11/11(キーワード選択。楽観値) |

速度は `cd ai-api-server && .venv/bin/python scripts/bench_bridge.py --docs 10000`。

## FDE(現地導入)向けの道具

| 道具 | 用途 |
|---|---|
| オンボーディング画面(`/api/bridge/onboarding/*`) | データソースの検出 → 項目の対応付け → 権限ごとの試行 → 導入パッケージ(ZIP)生成 |
| `scripts/gen_data_dictionary.py` | 各エンティティを読み取り専用で走査し、データ辞書(列の統計・コード値・旧ソースでの出現箇所)と用語集の下書きを作る。`--llm` でコード値の別名候補を LLM に出させる(コード値だけを送る) |
| `scripts/check_llm.py` | 閉域 LLM(vLLM / Ollama 等)の疎通・埋め込み次元の確認 |
| `scripts/eval_bridge.py` / `eval_queries.py` | 導入先の質問で検索・定型クエリの精度と漏洩を測る |
| `python -m app.mcp_server` | MCP サーバー(stdio)。Claude Desktop・IDE から、利用者本人のキーで検索・回答・定型クエリを使う(読み取りのみ。ACL・監査はサーバー側) |
| `deploy/` | オフライン導入キット・docker-compose・`verify-deployment.sh` |

## 実装状況

| 項目 | 状態 |
|---|---|
| 差分同期、ACL、ハイブリッド検索、権限内 RAG、監査チェーン | 実装・試験済み |
| 用語集(言い換えの正規化)・エンティティ推定 | 実装・試験済み。部分文字列一致なので活用違いは別名として書く |
| 定型クエリ(パラメータ付き・集計・ACL 前置) | 実装・試験済み。毎回コネクタで全件読み(SQL への条件の押し込みは未対応)。LLM による選択は偽 LLM でのみ試験 |
| SQL ウォーターマーク同期での物理削除の検出 | 実装・試験済み(主キーの突き合わせ)。以前は初回以外の削除が索引に残っていた |
| データ辞書・用語集の下書き生成 | 実装・試験済み(デモデータと架空の旧ソースで確認)。実顧客のソースでは未検証 |
| MCP サーバー | 実装・試験済み(stdio、読み取り 4 道具)。実クライアント(Claude Desktop 等)での接続は未確認 |
| A2A 1.0(Agent Card `/.well-known/agent-card.json`、SendMessage・GetTask・CancelTask・ListTasks、`A2A-Version` による版交渉と 0.3 互換、委譲の上限、双方向の権限分離、受信主体の固定、双方向遮断、多段中継と縮退、統合回答) | 実装・試験済み。ERP・CRM・物流の3者(ERP ハブ)。SendStreamingMessage(SSE)対応。タスク・連携状態(遮断・招待)は SQLite に永続化。Peer キーは共有秘密(受信側も平文で保持)。公式 a2a-sdk(Python 1.3.1)と双方向の相互接続を CI で検証(SDK クライアント → Bridge: SendMessage・SendStreamingMessage・GetTask・ListTasks・CancelTask・認証拒否 / Bridge → SDK サーバ: 同期・ストリーミング委譲と 401 の扱い。`ops/a2a-interop/run.sh --fixture`) |
| 実 LLM での AI 回答 | antigravity で ERP デモの1問を確認した範囲。回答の精度評価は未実施(検索・定型クエリは上記ゲートで評価済み) |
| OpenAI / Gemini の実接続 | 未検証 |
| ODBC 接続(SQL Server / Oracle / Access) | コードのみ。試験は SQLite のみ |
| sqlite-vec | この aarch64 サーバーでは読み込めない |
| 完全閉域での AI 回答 | OpenAI 互換プロバイダ(vLLM / Ollama 等)を実装・偽サーバーで試験済み。実際の vLLM / Ollama での確認は未実施(この VPS では実行できない) |
| SSO、権限の自動同期 | 未実装 |
| 個人情報の自動マスキング | 未実装 |
| ブリッジ以外の API への ACL | 未対応 |
| 業務パネルの実データ接続 | デモモード専用のものが多い |
| ワークフローの定期実行、プッシュ通知の送信 | 未実装 |

実測値は `presentation/bridge-spec.html` の第7章にあります。現状で応答できる目安は 1 万件程度までです。
