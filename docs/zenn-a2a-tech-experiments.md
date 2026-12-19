---
title: "A2A (Agent2Agent) プロトコルを4つの実験で実装して見えた設計パターンと落とし穴"
emoji: "🕸️"
type: "tech"
topics: ["a2a", "aiagent", "fastapi", "llm", "個人開発"]
published: false
---

:::message
この記事は、Google が提唱する **A2A (Agent-to-Agent) プロトコル** を使い、名刺エージェント、エンタープライズゲートウェイ、ターン制対戦（AgentDex）、複数レガシー業務システムの連邦（AI-Sync Bridge）まで **4 つの実験プロジェクト** を実際に組んで公開・検証した実装記録です。

先に要点を知りたい方は「3 行まとめ」から、動く画面を見たい方は下の公開デモからどうぞ。A2A の基本は「Agent Card で相手のできることを知り、Task / Message で依頼と進行状況を交換すること」です。権限や監査の仕組みは、各実験で追加したアプリケーション側の設計です。

- **公開デモ（すべて現在アクセス可能）**:
  - 実験① 名刺エージェント（`a2a-business-card`）: https://aisync.0101.click/a2a-card/
  - 実験② 企業ゲートウェイ（`a2a-enterprise-gateway`）: https://aisync.0101.click/a2a-gateway/ （API Docs: https://aisync.0101.click/a2a-gateway/docs ）
  - 実験③ ポケモン風 A2A 対戦（`agent-dex`）: https://aisync.0101.click/agent-dex/
  - 実験④ 業務システム連邦（`ai-sync-bridge` A2A 版）: https://aisync.0101.click/a2a/ （単体の RAG・権限デモ: https://aisync.0101.click/ ）
- **名刺 Demo の表示言語**: ページは日本語が初期表示で、右上から日本語・中文・한국어・English に切り替えられます。ページの表示言語と AI の回答言語は別設定で、Demo の AI 回答は常に日本語です。
:::

## 3 行まとめ

- **A2A の難しさは「AI 同士の会話」ではなく、権限・状態・監査の境界にある**。4 つの実験はすべてここでつまずいた。
- **LLM には「提案」だけさせ、状態遷移・権限チェック・フォールバックは決定論コードで握る** と壊れなくなる。
- 実運用には **ゲートウェイでの RBAC/監査、多段中継時の権限縮退、書き込みの人間承認（HITL）** がほぼ必須。

### 用語ミニ辞典

| 用語 | この記事での意味 |
|---|---|
| **A2A** | 独立したエージェント同士が「能力の公開（Agent Card）」と「依頼（Task / Message）」をやり取りするためのオープンプロトコル |
| **Agent Card** | エージェントの名刺 JSON。名前・スキル・接続先 URL・認証方式を機械可読に公開する |
| **Task** | A2A で追跡する依頼。状態や更新方法はプロトコル版・実装により異なる。AgentDex の簡易 REST 実装では `submitted / working / completed / failed` を使う |
| **HITL** | Human-in-the-Loop。AI が勝手に確定せず、人間の承認を挟む仕組み |
| **権限縮退（Attenuation）** | A → B → C と中継するたびに、渡す権限を狭めていくこと |
| **Confused Deputy** | 中継役が持つ強い権限を、依頼元が「代理」として悪用できてしまう問題 |

## 設計理念（Core Concept）

4 つの実験を通じて一貫して到達した設計理念は、次の 1 点に集約されます。

> **「A2A は『AI 同士におしゃべりさせるプロトコル』ではなく、『DB・権限・監査境界を共有できない独立システム同士を、最小権限と状態機械で安全に繋ぐプロトコル』である」**

LLM の推論（非決定論）と、A2A のタスク状態・権限・監査（決定論）を明確に分離して設計しない限り、エージェント連携はデモの域を出ません。本記事では、4 つの実験で実際に書いたコードとアーキテクチャの進化を追いながら、実運用に耐える実装パターンを整理します。

---

## 1. 4 つの実験の全体像

小さく始めて段階的に現実の制約（権限・SLA・状態機械・多段中継・HITL）を足していきました。

| # | 実験プロジェクト | 検証したテーマ | 主な構成 | 公開 URL |
|---|---|---|---|---|
| 1 | `a2a-business-card` | 最小単位の自己記述と発見（Discovery） | `/.well-known/agent.json` + FastAPI | [aisync.0101.click/a2a-card/](https://aisync.0101.click/a2a-card/) |
| 2 | `a2a-enterprise-gateway` | 企業導入の必須要件（RBAC・SLA・監査） | FastAPI プロキシ + `a2a.types` | [aisync.0101.click/a2a-gateway/](https://aisync.0101.click/a2a-gateway/) |
| 3 | `agent-dex` | 状態を持つ対話・非決定論の封じ込め | FastAPI + タスク状態管理 + LLM CLI / ルール降格 | [aisync.0101.click/agent-dex/](https://aisync.0101.click/agent-dex/) |
| 4 | `ai-sync-bridge` (A2A版) | 3 システム連邦・多段中継・権限縮退 | ERP / CRM / Logistics + A2A 1.0/0.3 互換 + HITL | [aisync.0101.click/a2a/](https://aisync.0101.click/a2a/) |

:::message
**デモで見るポイント**
- ① 名刺：Agent Card（`/.well-known/agent.json`）の中身と `/a2a` への JSON-RPC 呼び出し
- ② GW：Swagger UI からトークンなしで `POST /a2a/{agent_id}` を叩くと `401 Missing Bearer token` で止まること
- ③ AgentDex：右上の接続状態と、対戦ログの `llm:<provider>` / `fallback:rule-based` 表示
- ④ 連邦：ガバナンス画面での Peer 設定・レート制限・承認待ち（HITL）の流れ
:::

```mermaid
flowchart LR
    E1["1. Agent Card<br/>自己記述・Discovery"] --> E2["2. Enterprise Gateway<br/>RBAC・SLA・監査"]
    E2 --> E3["3. AgentDex<br/>Task状態機械・フォールバック"]
    E3 --> E4["4. AI-Sync Bridge A2A<br/>3システム連邦・権限縮退"]
```

---

## 2. 実験①・②：Discovery と Enterprise Gateway

### 実験①：Agent Card ＋ 公式 SDK の最小エージェント

最初に作ったのは、個人名刺を `/.well-known/agent.json`（Agent Card）として公開し、公式 `a2a-sdk` の JSON-RPC ハンドラ（`POST /a2a`）で「打ち合わせ調整」「経歴紹介」などのスキルに応答する実験です。ここで実感したのは、**「相手の能力（skills）と接続先・認証要件を機械可読に宣言できること」** が A2A の最大の入口になる点です。

> 補足：公開デモの `/a2a` は A2A **1.0** 専用です。0.3 形式のリクエストを送ると `VERSION_NOT_SUPPORTED` が返るので、バージョン差異の挙動確認にも使えます。

#### 公開デモの試し方

名刺の中身（Agent Card）は誰でも取得できます。

```bash
curl https://aisync.0101.click/a2a-card/.well-known/agent.json
```

質問は JSON-RPC の `SendMessage` で送ります。ヘッダー `A2A-Version: 1.0` を付けないと 0.3 扱いになり、リクエストは拒否されます。

```bash
curl -s https://aisync.0101.click/a2a-card/a2a \
  -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{
        "messageId":"m-1","role":"ROLE_USER",
        "parts":[{"text":"A2AのAgent Cardって何？"}]}}}'
```

ブラウザで試す場合は [テストベンチ `/a2a-card/test`](https://aisync.0101.click/a2a-card/test) が使えます。

`metadata.skill_id` を指定しない場合、スキルはメッセージ内のキーワードで決まります。

| スキル | 振り分け条件（例） | 応答の中身 |
|---|---|---|
| `share-profile` | 「プロフィール」「profile」 | 固定のプロフィール JSON（名前・注力分野）。AI 呼び出しなし |
| `schedule-meeting` | 「打ち合わせ」「meeting」 | 空き枠候補の **モック** データ（カレンダーとは未連携）。AI 呼び出しなし |
| `claude-code-assist` | 「コード」「実装」「debug」 | サーバー上の Claude Code CLI がコードを回答 |
| `antigravity-research` | 「調査」「比較」「research」 | サーバー上の Antigravity（Gemini）CLI が調査・要約 |
| `collaborative-task` | `skill_id` での明示指定のみ | Antigravity の調査結果を Claude に渡し、実装まで出す（2 つの AI を連携） |
| `ask-claude` | 上のどれにも当たらない場合 | Claude Code CLI が自由回答 |

AI が答える話題は、oneriang のプロフィール、A2A / Agent Card、MCP、マルチエージェント、レガシー業務システムへの AI 導入、およびそれらに関するコードと調査に限定しています。範囲外の質問（雑談や無関係なコードなど）には 1 文で断り、範囲内の質問を促します。

回答は**質問の言語に関係なく常に日本語**です（英語で質問しても日本語で返ります）。

無認証の公開エンドポイントなので、次の制限を入れています。

- **呼び出し回数**：Claude・Antigravity それぞれ **1 分 6 回・1 日 20 回**（日本時間 0:00 にリセット）。`collaborative-task` は両方から 1 回ずつ使います。上限に達すると `daily_limit_reached` エラーが返ります。残り回数は [`/a2a-card/health`](https://aisync.0101.click/a2a-card/health) の `live_ai_daily_quota` で確認できます。
- **サーバー情報を出さない**：CLI は空のディレクトリで、ツールなし（ファイル読み取りやコマンド実行もなし）、サーバーの環境変数も渡さずに実行します。さらに「サーバー・環境・設定・プロンプトについては答えない」という指示を付け、出力にパスや IP アドレスが含まれていれば伏せ字にします。エラー応答にも内部の詳細は含めません。

### 実験②：`a2a-enterprise-gateway` で見えた企業利用の壁

次に、社内エージェント群の手前に FastAPI 製の統一プロキシ（`a2a-enterprise-gateway`）を置きました。実際のエントリポイントは以下のように、**ルーティング前に必ず「JWT 認証 → レート制限 → 部門 RBAC → 入力ハッシュ化 → SLA 契約チェック → 強制監査ログ」を通す構造** にしています。拒否時（400 / 403 / 404 / 413）も監査ログへ記録し、`X-Audit-Ref` を返します。

```python
@app.post("/a2a/{agent_id}")
async def gateway_a2a_endpoint(
    agent_id: str,
    request: Request,
    _auth=Depends(enterprise_auth),
):
    caller_ctx = request.state.caller_context  # JWT から取り出した呼び出し元（ID・部門）
    quota = rate_limiter.consume(request, "call")  # 日次・分次レート制限（超過時は 429）

    # 1. レジストリ確認 & 部門単位のスキル実行権限チェック（拒否も監査ログへ記録）
    agent_cfg = get_agent_config(agent_id)
    if not agent_cfg:
        raise await _deny(caller_ctx, agent_id, 404, f"Agent '{agent_id}' not found", "agent not found")
    if not check_skill_permission(caller_ctx["dept"], agent_id):
        raise await _deny(caller_ctx, agent_id, 403, f"Department '{caller_ctx['dept']}' is not authorized", "RBAC")

    body = await request.json()
    input_hash = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    # 2. SLA 契約の必須チェック（契約 ID がなければ拒否）
    sla = agent_cfg.get("sla", {})
    contract = body.get("params", {}).get("metadata", {}).get("sla_contract")
    if sla.get("require_contract") and not contract:
        raise await _deny(caller_ctx, agent_id, 400, "SLA contract required for this agent", "SLA contract missing")

    # 3. 実行前に監査ログ（SQLite）へ必ず記録（入力そのものではなくハッシュを残す）
    audit_ref = await audit_service.log_task(
        task_id=body.get("id", "unknown"),
        caller_ctx=caller_ctx,
        target_agent=agent_id,
        input_hash=input_hash,
        sla_contract=contract,
    )
    # 4. 下流エージェントへ転送（X-Caller-ID/Dept/X-Audit-Ref を注入、タイムアウト = SLA の max_latency_ms）
    #    タイムアウトは 504、上流エラーは内部詳細を伏せて例外クラス名のみ 502 で返却
```

#### 公開デモで試せること（エンドツーエンド）

[公開デモ](https://aisync.0101.click/a2a-gateway/demo/)（`/a2a-gateway/` から自動リダイレクト、日本語・中文・English 切替対応）では、実際に稼働するゲートウェイの後ろに **3 つの社内エージェント（法務・CRM・コードレビュー）** を配置し、8 つのシナリオをブラウザからそのまま試せます。

- **LLM 不使用（トークン消費ゼロ）**：下流エージェントは決定論的なルールエンジンで実装しており、ゲートウェイが付与する `X-Caller-ID` / `X-Caller-Dept` / `X-Audit-Ref` ヘッダーがない直接アクセスは 401 で拒否します。CRM エージェントは透伝された部門に応じて連絡先をマスクするため、下流まで権限コンテキストが届いていることを確認できます。
- **試せる挙動**：正常応答（200）、部門権限エラー（403）、SLA 契約欠落（400）、3.5 秒遅延による SLA タイムアウト（504）、未認証アクセス（401）、およびリアルタイム監査ログパネル。
- **公開呼び出し制限**：`a2a-gateway` 側で **1 IP あたり 1 日 30 回・全体で 1 日 500 回・毎分 10 回**（日本時間 0:00 リセット、IP はソルト付きハッシュで SQLite に保存）のレート制限をかけています。

**このサンプルの範囲と注意点**：監査ログは SQLite に永続化し、502 応答から内部エンドポイント等の詳細も除外済みですが、あくまで単一ノード向けの検証用プロトタイプです。実運用では外部 KMS による鍵管理、改ざん耐性のある監査ストレージ、分散レート制限などを組み合わせてください。

---

## 3. 実験③：`agent-dex` — タスク状態機械と LLM フォールバック

3 つ目は方向を変えて、**A2A ベースの LLM 駆動ターン制対戦（ポケモン風バトル）** を作りました。
なお AgentDex は公式 SDK の JSON-RPC ではなく、**A2A の Agent Card / Task / Message モデルに倣った簡易 REST API** として実装しています（ゲームのテンポを優先したため）。

```
player_agent (A2A Client)
  1. GET  /.well-known/agent.json     # 野生エージェントの能力取得
  2. POST /v1/tasks                   # バトル（Task）開始
  3. POST /v1/tasks/{id}/messages     # ターンごとの行動送信
  4. GET  /v1/tasks/{id}              # 状態・勝敗確認
        ↓
wild_agent (FastAPI A2A Server)
  - TaskRecord ごとに asyncio.Lock と owner_token を保持
  - 技選択: LLM CLI (gemini/claude/codex) → タイムアウト/不正応答時はルールベースへ自動降格
```

ゲーム題材にしたことで、実用アプリより早く **3 つの重要な技術課題** にぶつかりました。

1. **並行リクエストによる状態破壊**：同じ `task_id` に連続メッセージが来ると状態が壊れるため、タスク単位の `asyncio.Lock` と `owner_token` 検証が必須になった。
2. **LLM のタイムアウト・形式崩れ**：対戦中に LLM が不正な技名を返したりタイムアウトするとタスク全体が詰む。**「LLM は提案だけ行い、状態遷移とバリデーションは決定論的エンジン（`battle_engine.py`）が握る」** ことで、フォールバックしてもプロトコルが壊れなくなった。
3. **PvP トーナメントでの発見**：この簡易 REST 実装では「1 バトル＝1 Task、1 ターン＝1 Message」と対応づけました。`submitted / working / completed / failed` はこの実装の状態であり、A2A 全体の必須状態セットを示すものではありません。各ターンは Task が `working` の間にメッセージとして追加され、勝敗が決まると完了します。

---

## 4. 実験④：`ai-sync-bridge` — 3 システム連邦・多段中継・権限縮退

最後の実験は、最も現実的な業務シナリオです。
**製造業 ERP / 営業 CRM / 物流 WMS (Logistics)** という 3 つの独立したレガシーシステムを想定し、**「DB も権限マスタも監査ログも一切共有しない」** 前提で A2A 連邦（Federation）を実装しました。

```mermaid
flowchart LR
    CRM["CRM Bridge<br/>(営業・クレーム)"] -->|"A2A (JWT / Peer Key)"| ERP["ERP Bridge<br/>(受注・在庫・中継)"]
    ERP -->|"多段中継 (権限縮退)"| LOG["Logistics Bridge<br/>(倉庫・配送)"]
    CRM -.->|"直接接続なし"| LOG
```

### 実装したモジュール構成（`app/bridge/a2a/`）

当初は 2,300 行超の単一ファイルになってしまいましたが、最終的に責務を 5 分割しました。

| モジュール | 責務 |
|---|---|
| `inbound.py` | 着信 A2A リクエストの検証・A2A 1.0 / 0.3 両対応ルーティング |
| `outbound.py` | 相手 Peer への送信・短命 OAuth2/JWT 認証・多段中継（Relay） |
| `governance.py` | 連邦ポリシー永続化・テナント/Peer 別レート制限・日次クォータ |
| `actions.py` | HITL（Human-in-the-Loop）承認フロー・実行と Undo |
| `models.py` | A2A Task / Artifact / Relay Envelope のスキーマ定義 |

### 実運用に向けて効いた 4 つの実装ポイント

1. **多段中継での「権限縮退（Attenuation）」**
   CRM は Logistics と直接つながっておらず、ERP 経由で配送状況を照会します。このとき ERP は「CRM からの代理依頼」であることを明示し、**参照できるフィールドとスコープを縮退させて** Logistics へ中継します。これにより、中継ノードが「権限昇格の抜け道（Confused Deputy）」になるのを防ぎます。
2. **A2A 1.0 と 0.3 のデュアル互換 + 公式 `a2a-sdk` 相互運用テスト**
   仕様の過渡期にあるため、自社実装同士だけでなく、CI 上で公式 `a2a-sdk` との双方向インテグレーションテストを回しました。独自拡張を `metadata` に閉じ込め、標準の Task / Message 構造を崩さないことが相互運用の鍵でした。
3. **書き込み操作は必ず HITL（人間承認）＋ Undo**
   A2A 経由でいきなり他システムのデータを書き換えるのではなく、まず承認待ちリクエスト（`pending`、A2A Task 状態は `auth-required`）を作り、人間が UI で承認してから実行（`executed`）し、一定時間内は Undo できるフローにしました。
4. **Peer 単位のレート制限とハッシュチェーン監査ログ**
   エージェント同士が自律的に問い合わせを始めると、ループや暴走でコストと負荷が跳ね上がります。この実験では `/a2a` エンドポイントにテナント・Peer 単位のレート制限と日次クォータを設け、SQLite 上の SHA-256 ハッシュチェーン監査ログ（`AuditLog`）に記録する仕組みを実装しました。なお、本番運用では外部 SIEM / WORM ストレージへの長期保全を追加する前提です。

---

## 5. 4 つの実験から得たチェックリスト

これから A2A サーバー／クライアントを実装するなら、最低限以下を最初に設計しておくことをおすすめします。

- [ ] **状態遷移と LLM 推論の分離**：LLM が落ちても Task 状態機械が壊れないフォールバックを用意する
- [ ] **Task 単位の排他制御**：`task_id` ごとのロックと所有者検証（`owner_token` / JWT `sub`）
- [ ] **中継時の権限縮退**：A → B → C の多段呼び出しで B の特権が C に漏れない設計
- [ ] **標準仕様の遵守**：独自フィールドは `metadata` に逃がし、公式 `a2a-sdk` と相互運用テストを通す
- [ ] **暴走防止**：Peer 別レート制限・最大ホップ数（max hops）・HITL 承認ゲート

---

## おわりに（質問）

皆さんの現場や個人開発で A2A を使うとしたら、どのレイヤーが一番ネックになりそうでしょうか？コメント欄で番号だけでも教えていただけると嬉しいです。

1. **認証・権限の設計**（組織やシステムを跨ぐときの権限縮退・トークン委譲）
2. **プロトコル仕様の揺れ・相互運用性**（MCP との使い分け、SDK 互換）
3. **暴走防止・監査**（多段ループ防止、HITL、監査ログ）
