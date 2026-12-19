---
title: "レガシーERPに1行も手を加えず、FastAPI + ACL + PIIマスク + 閉域LLM対応のRAGサイドバーを後付けした実装記録"
emoji: "🛡️"
type: "tech"
topics: ["llm", "rag", "fastapi", "生成ai", "個人開発"]
published: false
---

## はじめに（30秒でわかる概要）

製造業や基幹業務の現場には、10年〜20年動き続けているレガシーシステム（ERP・販売管理・在庫管理）が数多く残っています。
「AIで検索・要約したいが、既存システムは改修できない。そもそも権限や個人情報（PII）の漏洩が怖くてクラウドLLMに渡せない」——この現場の制約を前提に、**既存システムを1行も改変せず、読み取り専用で後付けする AI 連携基盤 `AI-Sync Bridge`** を個人開発しています。

- **公開デモ（製造業ERP・ロール切替対応）**: https://aisync.0101.click/
- **コンセプト記事（背景・考え方）**: https://zenn.dev/oneriang/articles/ffdcac9d10521b

:::message
デモ画面では最初に「ロール（営業 / 経理 / 管理者など）」を選んで入れます。**ロールによって AI が参照できるデータ範囲がどう変わるか**をそのまま確認できます。
:::

![15秒操作デモ（ロール切替 → 403越権ブロック → PII自動マスク）](https://aisync.0101.click/assets/demo-acl-pii-15s.gif)

---

## 全体アーキテクチャ

既存システム（DB / API / CSV出力）には一切書き込みを行わず、読み取り専用の Connector 経由で差分同期します。検索・回答の直前に **API レベルの ACL** と **ドキュメントレベルの ACL** を通し、LLM への送信前・応答返却前に **PII（個人情報）マスク** を挟む構成です。

```mermaid
flowchart LR
    Legacy["既存レガシーシステム<br/>(DB / API / CSV)"] -->|読み取り専用| Conn["Connector + SyncEngine<br/>(行ハッシュ差分同期)"]
    Conn --> Store["BridgeStore<br/>(文書・ベクトル)"]

    User["利用者<br/>(既存画面 + サイドバー / Chrome拡張)"] -->|ロール / API Key| ACL["ApiAclMiddleware<br/>(全APIエンドポイント権限検証)"]
    ACL --> Ret["Retriever + Document ACL<br/>(権限フィルタ後にBM25+Vector)"]
    Ret --> Store
    Ret --> PII_Out["PII Redactor (送信前)<br/>メール/電話/マイナンバー/クレカ"]
    PII_Out --> LLM["LLM Provider<br/>OpenAI / Gemini /<br/>Local Ollama・vLLM (閉域)"]
    LLM --> PII_In["PII Redactor (応答)<br/>出力ガード"]
    PII_In --> Audit["AuditLog<br/>(ハッシュチェーン監査ログ)"]
    Audit --> User
```

この記事では、PoC から「企業の本番環境・情シス審査に耐える最小構成」へ近づけるために実装した、以下の **3つのセキュリティ・閉域対応** の中身をコードベースで共有します。

1. **FastAPI ミドルウェアによる全エンドポイント ACL 強制**
2. **日本向け PII 自動マスク（LLM 送信前 + 応答返却前の二重防御）**
3. **完全閉域網向けのローカル LLM（Ollama / vLLM）互換プロバイダ**

---

## 1. 全 API エンドポイントへの ACL 強制（FastAPI Middleware）

当初のデモ版では、フロントエンド（サイドバー）側でロールに応じてパネルを出し分けていましたが、本番環境では「UI で隠すだけ」では監査を通りません。

そこで `ai-api-server/app/services/api_acl.py` に `ApiAclMiddleware` を実装し、`/api/*` 配下の全リクエストを API ゲートウェイ層で一律検証するようにしました。

### 認証方式（2モード切替）

- `trusted_header`: 社内の認証プロキシ（Nginx / Envoy / Entra ID 連携等）が付与した `X-AISB-User` / `X-AISB-Roles` ヘッダを信頼するモード
- `api_key`: `X-AISB-Key` または `Authorization: Bearer` で API キーをロールへマッピングするモード

### ルート単位のロール制限例

```python
# ai-api-server/app/services/api_acl.py (抜粋)
DEFAULT_ROUTE_ROLES: dict[str, frozenset[str]] = {
    "/api/profit-report": frozenset({"admin", ADMIN_ROLE, "manager", "finance", "accounting"}),
    "/api/ar-ap":         frozenset({"admin", ADMIN_ROLE, "manager", "finance", "accounting"}),
    "/api/orders":        frozenset({"admin", ADMIN_ROLE, "manager", "sales", "support"}),
    "/api/customers":     frozenset({"admin", ADMIN_ROLE, "manager", "sales", "support"}),
}
```

- 匿名アクセスは `401 Unauthorized`、ロール不足は `403 Forbidden` を返します。
- ヘルスチェック `/api/health`、匿名フィードバック投稿用 `/api/feedback`（集計 `/api/feedback/summary` は `admin` 必須）、および独自にドキュメント単位の細粒度 ACL を持つ `/api/bridge/*` のみバイパスし、それ以外の業務 API はすべてミドルウェアでガードします。

### 環境変数での有効化（後方互換）

公開デモを壊さないようデフォルトは `false` にし、本番・検証環境では環境変数で切り替えます。

```bash
AISB_API_ACL_ENABLED=true
AISB_API_ACL_MODE=api_key
AISB_API_ACL_KEYS="key_sales:tanaka:sales;key_admin:sato:admin"
```

---

## 2. 日本の業務データ向け PII マスク（送信前＋応答前の二層）

「クラウド LLM を使う場合、顧客の電話番号やマイナンバーがプロンプトに混ざって外部送信されるのが一番怖い」という声は現場で非常に強いです。

`ai-api-server/app/services/pii_redactor.py` では、正規表現と検証ロジックを組み合わせて以下の PII を自動マスクします。

| 対象 | マスク後 | 誤検知防止の工夫 |
|---|---|---|
| メールアドレス | `[EMAIL]` | 標準的なメール形式に限定 |
| 日本の電話番号 | `[PHONE]` | 携帯(`070/080/090`)・固定電話・フリーダイヤル(`0120/0800`)を対象とし、金額や伝票番号を除外 |
| マイナンバー (12桁) | `[MYNUMBER]` | 単なる12桁の数字（JANコードや口座番号等）を誤爆しないよう、周辺文脈キーワードがある場合のみマスク |
| クレジットカード番号 | `[CREDIT_CARD]` | 桁数だけでなく **Luhn アルゴリズム** で妥当性チェックを通過したもののみマスク |

### 二重の差し込みポイント

1. **LLM 送信前（Outbound）**: `AISB_PII_REDACT_OUTBOUND=true`（既定 `false`）を有効にすると、`ai_client.py` 内の `OpenAIProvider` / `GeminiProvider` / `LocalOpenAICompatProvider` が LLM へリクエストを投げる直前に `redact_pii()` を実行。
2. **応答返却前（Output Guard）**: `ai_guard.py` の `redact_output()` で最終回答にもマスクを通過させる（`AISB_PII_REDACT_OUTPUT=true`、既定で有効）。

これにより、「万が一 RAG の参照文書に個人情報が混入していても、LLM に送られる前に `[PHONE]` や `[MYNUMBER]` に置換される」状態を強制できます。

---

## 3. 完全閉域網向け：ローカル LLM（Ollama / vLLM）互換インターフェース

日本のエンタープライズや官公庁・製造業の現場では、「そもそもインターネットへ一切出せない（閉域網・オンプレミス）」という要件が珍しくありません。

そこで `ai_client.py` に OpenAI 互換 API を叩く `LocalOpenAICompatProvider` を追加しました。Ollama や vLLM、LM Studio などを社内 GPU サーバーで立てれば、環境変数を変えるだけで完全閉域構成へ移行できます。

```bash
# local-llm のほか ollama / vllm / openai-compatible も指定可能
AISB_AI_PROVIDER=local-llm
AISB_LOCAL_LLM_BASE_URL=http://127.0.0.1:11434/v1
AISB_LOCAL_LLM_MODEL=qwen2.5:14b
# 閉域内でも安全のため送信前PIIマスクを有効化可能
AISB_PII_REDACT_OUTBOUND=true
```

*(※現在公開中のデモサーバーは安価な VPS 上のため、本番デモでは外部 API / Mock を使用していますが、プロバイダ層は閉域 LLM へそのまま差し替え可能な設計にしています)*

---

## 今いちばん悩んでいる設計課題：「権限の二重管理問題」

実装を進めていて、最大の現実的ボトルネックだと感じているのが **「既存システム側と AI-Sync Bridge 側の権限同期ズレ」** です。

例えば、既存 ERP 側で人事異動によりロールが変更された直後に、Bridge 側の ACL 設定が古いまま残っていると、一時的に閲覧権限がズレてしまいます。

現在、以下の 3 パターンを検討しています。

| 案 | 仕組み | メリット | デメリット |
|---|---|---|---|
| **A. DB View / 権限テーブル委任** | 既存 DB の権限テーブルを定期同期し、Bridge 側の ACL へ自動反映 | 既存システムの改修ゼロ。同期ズレは数分〜数時間以内に収まる | リアルタイムではない。既存 DB の権限構造が複雑だと解析コストが高い |
| **B. 認証プロキシ統合 (Trusted Header)** | 社内 SSO / リバースプロキシが付与する最新ロールをそのまま信頼 | 二重管理が発生しない。即時反映 | 既存システム自体が古い独自認証の場合、プロキシを挟めないことがある |
| **C. 問い合わせ時ライブ照会** | RAG 検索のたびに既存システムの権限 API へ問い合わせる | 常に最新かつ正確 | レガシー側に負荷がかかる。API がないシステムには使えない |

---

## 現場のエンジニア・情シスの方に質問です

もし皆さんの現場のレガシーシステムに、こうした「読み取り専用の AI サイドバー」を後付けするとしたら、**情シスやセキュリティ監査の承認が最も通りやすいのはどれでしょうか？**

1. **A案（既存 DB の権限テーブル同期）** で十分（リアルタイム性は不要）
2. **B案（SSO / 認証プロキシ経由のロール連携）** でないと通らない
3. **そもそも閉域 LLM + PII マスクがあれば、部署単位の粗い ACL でも PoC は通る**

コメント欄で「1 / 2 / 3」の番号だけでも教えていただけると、次の実装方針の大きな参考になります！

- 公開デモ: https://aisync.0101.click/
- 開発ログ（Zenn Scrap）: https://zenn.dev/oneriang/scraps/6a5bcf884a07dd
