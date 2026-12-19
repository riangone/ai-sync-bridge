# A2A (Agent2Agent) 4実験 開発ログ（Zenn スクラップ用ドラフト）

> **読みどころ**: これは完成した仕様解説ではなく、4 つの試作で起きた変更や気づきを時系列で投稿するための下書きです。A2A の標準仕様上の機能と、このプロジェクト独自の実装を区別して読めるよう、確定した構成は [Tech 編](https://aisync.0101.click/zenn-a2a-tech-experiments.html) にまとめています。

> **使い方**: Zenn で新しい Scrap を作成し、タイトルを設定したあと、以下の「投稿 #1 〜 #5」を順番にコメントとして投稿（または開発ログとして追記）してください。

- **Scrap タイトル案**:
  `A2A (Agent2Agent) プロトコルを4つの実験で試した開発ログ（名刺・GW・対戦・業務連邦）`
- **おすすめ Topics**: `a2a`, `aiagent`, `fastapi`, `llm`, `個人開発`

---

## 投稿 #1（導入・全体マップ）

A2A (Agent-to-Agent) プロトコルを「仕様を読むだけ」で終わらせず、実際に 4 つの実験プロジェクトを作って検証した記録をこのスクラップにまとめていきます。

試した 4 つの実験プロジェクト（すべて公開中）：
1. `a2a-business-card`（`/.well-known/agent.json` の最小実験 — [公開中](https://aisync.0101.click/a2a-card/)）
2. `a2a-enterprise-gateway`（部門 RBAC・SLA 契約・強制監査プロキシ — [公開中](https://aisync.0101.click/a2a-gateway/)）
3. `agent-dex`（A2A ベースの LLM 駆動ポケモン風ターン制対戦 — [公開中](https://aisync.0101.click/agent-dex/)）
4. `ai-sync-bridge` A2A 版（ERP / CRM / 物流の 3 システム連邦 — [公開中](https://aisync.0101.click/a2a/)）

まずは各実験で何がうまくいき、どこでハマったかを順にメモしていきます。

---

## 投稿 #2（実験①・②：Agent Card と Enterprise Gateway）

### 実験① `a2a-business-card`
個人名刺を `/.well-known/agent.json` で配信し、公式 `a2a-sdk` の JSON-RPC（`POST /a2a`）で応答する最小構成からスタート。

> 追記（2026-12-08）：公開デモで AI（Claude Code CLI / Antigravity CLI）を無認証で呼べる状態だったため、1 日の上限（各 20 回、日本時間 0:00 リセット）を追加。あわせて CLI をツールなし・空ディレクトリで実行し、回答の話題を名刺と A2A/MCP 周辺に限定した。使い方は [Tech 編](https://aisync.0101.click/zenn-a2a-tech-experiments.html) に記載。
Agent Card で `skills` とエンドポイントを自己記述できるのはシンプルで良い。

### 実験② `a2a-enterprise-gateway`
「じゃあ社内エージェントを A2A で繋ごう」とした瞬間に足りなくなるものを全部 FastAPI プロキシに詰めてみた。
- 部門ベースの RBAC（`check_skill_permission`）
- 入力ペイロードの SHA-256 ハッシュ化と実行前監査ログ
- SLA 契約チェック（`require_contract` / `max_latency_ms`）

> 追記（2026-12-09）：ゲートウェイ単体だと動作が見えにくかったため、ルールエンジン製の下流エージェント 3 体（法務・CRM・コードレビュー、LLM 不使用）を後ろに繋ぎ、[エンドツーエンドの公開デモ](https://aisync.0101.click/a2a-gateway/demo/) を追加。あわせて監査ログの SQLite 永続化、拒否応答への `X-Audit-Ref` 付与、502 エラー詳細の秘匿、および公開呼び出し制限（1 IP 30 回/日・全体 500 回/日・毎分 10 回、日本時間 0:00 リセット）を実装した。

**気づき**: A2A 本体は通信プロトコルなので、企業利用のガードレールはゲートウェイ層で強制しないと運用に乗らない。

---

## 投稿 #3（実験③：`agent-dex` — A2A でターン制対戦を作ってみた）

息抜き兼テストベッドとして、野生ポケモンを discoverable な A2A サーバー（FastAPI）にしたターン制対戦 `agent-dex` を実装。

- `GET /.well-known/agent.json` → `POST /v1/tasks` → `POST /v1/tasks/{id}/messages` の流れでバトルが進行
- 公式 SDK ではなく、A2A の Task / Message モデルに倣った簡易 REST で実装（テンポ優先）
- 技選択に LLM CLI（gemini / claude / codex）をサブプロセス呼び出し
- タイムアウトや不正応答が起きたら `battle_engine.py` のルールベース（期待ダメージ最大）へ自動フォールバック

**ハマった点**:
- 同一 `task_id` への並行メッセージで状態が壊れる → タスクごとの `asyncio.Lock` + `owner_token` を導入
- LLM にゲーム状態まで任せるとすぐ破綻する → **「状態機械は決定論、LLM は行動選択のみ」** に分離して安定化

---

## 投稿 #4（実験④：`ai-sync-bridge` — ERP / CRM / 物流の 3 システム A2A 連邦）

一番重かった実験。DB も権限も監査も一切共有しない 3 つの模擬レガシーシステム（ERP / CRM / 物流）を A2A で連邦接続。

やったこと：
- A2A 1.0 + 0.3 デュアル互換と、CI での公式 `a2a-sdk` 双方向相互運用テスト
- **多段中継（CRM → ERP → 物流）時の権限縮退**：直接つながっていない CRM の依頼を ERP が中継する際、権限を絞って転送
- 書き込み系アクションは HITL（人間承認）＋ Undo 前提
- テナント / Peer 別のレート制限・日次クォータ・ハッシュチェーン監査ログ
- 当初 2,366 行に膨らんだ `a2a.py` を `inbound / outbound / governance / actions / models` の 5 モジュールに分割

---

## 投稿 #5（まとめ＆関連リンク）

4 つの実験を一通りやり切ってすべて公開し、「A2A の本質は AI 同士の雑談ではなく、**信頼境界を跨ぐための標準プロトコル**」だという腹落ちが得られました。

詳細を記事にまとめています：
- **実装編（Tech）**: https://aisync.0101.click/zenn-a2a-tech-experiments.html
- **設計思想編（Idea）**: https://aisync.0101.click/zenn-a2a-idea-retrospective.html

もし「A2A でここが知りたい」「この実験のコードをもっと見たい」があれば、このスクラップにコメントください！
