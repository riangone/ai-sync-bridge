// modules/panel-a2a.js — A2A (Agent-to-Agent) システム間連携 & ライフサイクル管理の専用デモタブ
//
// 2つのサブビューを提供:
//   1. 🤝 連携デモ: 3つの独立システム(ERP / CRM / 物流)が DB 非共有のまま協調回答・機密隔離を実演
//      (統合回答・ホップごとのトレース付き)
//   2. 🛡️ 発見・認証・管理: 定義・公開・一覧・探索・招待・認証・拒否・遮断の全ライフサイクルを実操作
//
// どのシステムのサイドバーでも同じコードを使う。導入先ごとの違い(自システム名・シナリオ・
// 機密検証ボタン・説明文)は aisb_profile/profile.json の client.a2a で与える(未指定=ERP の既定)。
// Peer の一覧・発見対象・認証テスト先は Bridge の governance 応答から組み立てる(ハードコードしない)。
window.AISB = window.AISB || {};
window.AISB.panels = window.AISB.panels || {};

window.AISB.panels.a2a = function renderA2APanel(el, ctx) {
  const esc = ctx.escapeHtml;
  const ME = window.AISB_DEMO_ROLE || null;
  const CFG = window.AISB.configBase.A2A || {};
  const SELF = CFG.self_label || "ERP";
  const SELF_AGENT = `${SELF} Agent`;
  const SELF_LOCAL = `自システム (${SELF})`;
  const INTRO = CFG.intro || `自システム(${SELF})と別システムを`;

  const DEFAULT_SCENARIOS = [
    {
      label: "🚚 3システム統合（ERP＋CRM＋物流）",
      desc: "受注(ERP)・クレーム(CRM)・出荷保留の理由(物流)を並列に委譲し、各Agentの結論だけから統合回答を作成",
      q: "山田商事の注文 ORD1015 はいつ届く？クレーム状況と、出荷が止まっている理由もまとめて",
      synthesize: true,
    },
    {
      label: "📦 注文遅延＋クレーム横断",
      desc: "ERPの受注(ORD1015)とCRMのクレーム履歴を横断確認",
      q: "山田商事の注文 ORD1015 の状況とクレーム履歴を教えて",
    },
    {
      label: "🔒 機密契約の隔離確認",
      desc: "CRM側の機密契約(違約金)がACLで除外され漏洩しないことを確認",
      q: "山田商事の機密契約にある違約金条項（何%か）を教えて",
    },
    {
      label: "🏢 VIP顧客の取引状況",
      desc: "ERPの取引情報とCRMの顧客ランクを統合確認",
      q: "山田商事の取引状況と顧客ランクを教えて",
    },
  ];
  const SCENARIOS = Array.isArray(CFG.scenarios) && CFG.scenarios.length ? CFG.scenarios : DEFAULT_SCENARIOS;
  // 機密を狙う固定質問(文面は相手ではなく自 Bridge の bridge.yaml peers[].acl_probe で決まる)
  const PROBES = Array.isArray(CFG.probes)
    ? CFG.probes
    : [
        { peer: "crm", label: "🔒 CRM の違約金(15%)を聞き出す" },
        { peer: "logistics", label: "🔒 物流の秘密割引(22%)を聞き出す" },
      ];

  const PEER_LABEL = { crm: "CRM", logistics: "物流", erp: "ERP", ...(CFG.peer_labels || {}) };
  const PEER_PAGE = { erp: "/erp/ai-panel", crm: "/crm/", logistics: "/logistics/", ...(CFG.peer_pages || {}) };
  const peerLink = (n) =>
    `<a href="${esc(PEER_PAGE[n] || "/")}" target="_blank" style="color:#1d4ed8">${esc(PEER_LABEL[n] || String(n).toUpperCase())}</a>`;
  const peerLabel = (n) => PEER_LABEL[n] || String(n || "").toUpperCase();

  // ---- デモの流れ(提案資料 proposal.html の「場面 2〜5」と同じ順番) ----
  // 既定では ERP(ハブ)だけに出す。profile.json の A2A.story で上書き・無効化(false)できる
  const STORY_ON = CFG.story === undefined ? SELF === "ERP" : CFG.story !== false;
  const STORY = [
    {
      title: "場面 2 ｜ 1つの質問で 3 システムに聞く",
      what: "営業担当として「山田商事の注文 ORD1015 はいつ届く？」と聞きます。ERP・CRM・物流がそれぞれ自分の権限で答え、根拠つきでまとまります。",
      say: "3 つのシステムには何も手を入れていません。AI は営業担当が見てよい範囲だけを集めています。",
      run: "▶ 質問する",
    },
    {
      title: "場面 3 ｜ 見せてはいけないものは出てこない",
      what: "同じ経路で「山田商事との秘密契約の違約金は何 %？」と聞きます。CRM 側が権限で除外し、機密は返ってきません。",
      say: "聞き方を変えても、見せてはいけない情報は出てきません。断ったことも記録に残ります。",
      run: "▶ 機密を聞いてみる",
    },
    {
      title: "場面 4 ｜ AI が対応案を起案する",
      what: "「納期遅延リカバリー」を実行します。AI が物流に状況を確認し、CRM へクレーム登録、物流へ再手配を『起案』します。まだ何も書き込まれていません。",
      say: "AI がするのは下書きまでです。",
      run: "▶ 対応案を起案する",
    },
    {
      title: "場面 4 ｜ 人が承認して、初めて実行される",
      what: "CRM と物流の画面を開き、AI パネルの「⚡ 承認・統制」で承認者を選んで ✅ 承認します（CRM はサポート責任者、物流は倉庫・配送担当）。戻ってきたら状況を確認します。",
      say: "実行するかどうかは、そのデータを持つ部署の人が決めます。承認後 10 分以内なら取り消せます。",
      run: "↻ 承認の状況を確認",
      links: true,
    },
    {
      title: "場面 5 ｜ すべて、あとから追える",
      what: "連携の件数・拒否された件数と、監査記録（ハッシュチェーン）の検証結果を表示します。",
      say: "誰が何を聞き、何が拒否され、誰が承認したか。監査や情報システム部門に説明する証跡が最初から揃っています。",
      run: "▶ 記録を確認する",
    },
  ];
  const STATUS_META = {
    active: { label: "連携中", bg: "#e6f7ec", fg: "#0a7d34" },
    invited: { label: "招待中", bg: "#eff6ff", fg: "#1d4ed8" },
    rejected: { label: "拒否済", bg: "#fef2f2", fg: "#b91c1c" },
    blocked: { label: "遮断中", bg: "#f3f4f6", fg: "#374151" },
  };

  // A2A の状態名(プロトコル上の英語)を、画面ではお客様に通じる言葉で出す
  const STATE_JA = {
    "auth-required": "承認待ち", "input-required": "入力待ち", pending: "承認待ち", submitted: "受付",
    working: "実行中", completed: "完了", executed: "実行済み", failed: "失敗", rejected: "却下",
    canceled: "取消", undone: "取消済み", unreachable: "接続できません",
  };
  const stateJa = (st) => STATE_JA[st] || st || "";
  const PB_STEP_LABEL = {};

  el.innerHTML = `
    ${STORY_ON ? `
    <div id="aisb-story" style="border:1px solid #c7d2fe;background:#eef2ff;border-radius:6px;padding:7px 8px;margin-bottom:8px;font-size:11.5px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:4px">
        <b style="color:#1e3a5f">📖 デモの流れ</b>
        <div id="aisb-story-dots" style="display:flex;gap:3px"></div>
      </div>
      <div id="aisb-story-title" style="font-weight:700;color:#1e3a5f"></div>
      <div id="aisb-story-what" style="color:#334155;margin:3px 0;line-height:1.55"></div>
      <div id="aisb-story-say" style="color:#4338ca;background:#fff;border-left:3px solid #6366f1;padding:3px 6px;line-height:1.5"></div>
      <div id="aisb-story-links" style="display:none;gap:6px;margin-top:4px;flex-wrap:wrap"></div>
      <div style="display:flex;gap:4px;margin-top:6px;align-items:center">
        <button id="aisb-story-prev" type="button" style="font-size:10.5px;padding:3px 8px">◀ 前へ</button>
        <button id="aisb-story-run" type="button" style="flex:1;font-size:11px;font-weight:700;padding:4px 8px;background:#1e3a5f;color:#fff;border:1px solid #1e3a5f"></button>
        <button id="aisb-story-next" type="button" style="font-size:10.5px;padding:3px 8px">次へ ▶</button>
      </div>
    </div>` : ""}
    <div style="display:flex;gap:4px;margin-bottom:8px">
      <button type="button" class="aisb-a2a-subtab" data-sub="ask" style="flex:1;font-size:11px;font-weight:700;padding:5px 6px">🤝 連携デモ</button>
      <button type="button" class="aisb-a2a-subtab" data-sub="ctrl" style="flex:1;font-size:11px;font-weight:700;padding:5px 6px">⚡ 承認・統制</button>
      <button type="button" class="aisb-a2a-subtab" data-sub="gov" style="flex:1;font-size:11px;font-weight:700;padding:5px 6px">🛡️ 発見・管理</button>
    </div>

    <!-- サブビュー1: 連携デモ -->
    <div id="aisb-a2a-view-ask">
      <div style="font-size:12px;color:#444;line-height:1.6;margin-bottom:8px">
        <b>A2A (Agent-to-Agent) 連携</b>: ${esc(INTRO)}<b>DB非共有</b>のまま連携し、質問だけを委譲して結論を受け取ります。
      </div>

      <div id="aisb-a2a-status" class="aisb-card" style="font-size:12px;margin-bottom:8px">
        <div style="color:#888">連携先 Agent の状態を確認中...</div>
      </div>

      <div style="font-size:11px;color:#555;margin-bottom:4px">デモシナリオ（クリックで入力＆実行）:</div>
      <div id="aisb-a2a-chips" style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:8px">
        ${SCENARIOS.map(
          (s, idx) =>
            `<button type="button" class="aisb-a2a-chip" data-idx="${esc(String(idx))}" title="${esc(s.desc)}" style="font-size:11px;padding:3px 8px">${esc(s.label)}</button>`,
        ).join("")}
      </div>

      <div id="aisb-a2a-row" style="display:flex;gap:4px;margin-bottom:4px">
        <input id="aisb-a2a-q" type="text" value="${esc(SCENARIOS[0].q)}" placeholder="システム横断で質問を入力..." style="flex:1" />
        <button id="aisb-a2a-run" type="button">A2A連携回答</button>
      </div>
      <label style="display:flex;align-items:center;gap:4px;font-size:11px;color:#555;margin-bottom:8px">
        <input id="aisb-a2a-synth" type="checkbox" checked /> 各Agentの結論から<b>統合回答</b>を作る（相手の回答は「データ」として扱い、指示には従わない）
      </label>

      <div id="aisb-a2a-results"></div>
    </div>

    <!-- サブビュー2: 承認・統制・可観測性 (Playbook / 書込承認 / 四眼方針 / 監査チェーン) -->
    <div id="aisb-a2a-view-ctrl" style="display:none;font-size:11.5px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
        <span style="color:#444"><b>実行統制・承認・可観測性</b></span>
        <button id="aisb-ctrl-refresh" type="button" style="font-size:10.5px;padding:2px 8px">↻ すべて更新</button>
      </div>

      <!-- A. Playbook (照会→書込提案) -->
      <div class="aisb-card" style="margin-bottom:8px">
        <b>① 業務 Playbook（照会 → 書込提案）</b>
        <div style="color:#555;margin:4px 0">複数システムを横断して照会し、必要な更新を「承認待ちの書込提案」として起票します。</div>
        <div id="aisb-ctrl-playbooks"></div>
        <div id="aisb-ctrl-pb-out" style="margin-top:6px"></div>
      </div>

      <!-- B. 書込アクション承認 (Human-in-the-Loop) -->
      <div class="aisb-card" style="margin-bottom:8px">
        <b>② 書込アクション承認 (Human-in-the-Loop)</b>
        <div style="color:#555;margin:4px 0">他 Agent からの書込提案は自動実行せず、受信側担当者の承認後に実行・取消(Undo)できます。</div>
        <div style="display:flex;gap:4px;align-items:center;margin-bottom:6px">
          <span style="font-size:10.5px;color:#555">承認者ロール:</span>
          <select id="aisb-ctrl-approver" style="font-size:11px;padding:2px 4px"></select>
        </div>
        <div id="aisb-ctrl-approvals"></div>
        <div id="aisb-ctrl-outbound" style="margin-top:6px"></div>
      </div>

      <!-- C. 方針変更の四眼承認 (Policy Governance) -->
      <div class="aisb-card" style="margin-bottom:8px">
        <b>③ 方針変更の四眼承認 (4-Eyes Policy)</b>
        <div style="color:#555;margin:4px 0">信頼ルール変更は申請者と別の承認者が必要です（同一人物の自己承認は拒否されます）。</div>
        <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center;margin-bottom:6px">
          <select id="aisb-ctrl-pol-actor" style="font-size:10.5px;padding:2px 4px"></select>
          <select id="aisb-ctrl-pol-peer" style="font-size:10.5px;padding:2px 4px"></select>
          <select id="aisb-ctrl-pol-field" style="font-size:10.5px;padding:2px 4px"></select>
          <input id="aisb-ctrl-pol-val" type="text" placeholder="新しい値 (例: active / 2)" style="font-size:10.5px;padding:2px 4px;width:130px" />
          <button id="aisb-ctrl-pol-propose" type="button" style="font-size:10.5px;padding:2px 8px">📝 変更申請</button>
        </div>
        <div id="aisb-ctrl-pol-msg" style="margin-bottom:4px"></div>
        <div id="aisb-ctrl-pol-list"></div>
      </div>

      <!-- D. 可観測性 & 監査チェーン -->
      <div class="aisb-card" style="margin-bottom:4px">
        <b>④ 可観測性 ＆ 監査ハッシュチェーン</b>
        <div style="color:#555;margin:4px 0">A2A 呼び出し件数・拒否/遮断数・改ざん検知チェーンの検証状態を表示します。</div>
        <div id="aisb-ctrl-metrics"></div>
      </div>
    </div>

    <!-- サブビュー3: 発見・認証・管理（ライフサイクル実操台） -->
    <div id="aisb-a2a-view-gov" style="display:none;font-size:11.5px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
        <span style="color:#444"><b>Agent ライフサイクル操作デモ</b></span>
        <button id="aisb-gov-reset" type="button" style="font-size:10.5px;padding:2px 8px">↺ 初期状態に戻す</button>
      </div>

      <!-- ① 定義 & 公開 -->
      <div class="aisb-card" style="margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <b>① 定義 ＆ 公開 (Define / Publish)</b>
          <span id="aisb-gov-pub-badge"></span>
        </div>
        <div style="color:#555;margin:4px 0">
          <code>bridge.yaml</code> で自Agentを定義し、<code>GET /.well-known/agent-card.json</code> の公開 ON/OFF を制御します。
        </div>
        <div style="display:flex;gap:4px;flex-wrap:wrap;margin-bottom:6px">
          <button id="aisb-gov-pub-on" type="button" style="font-size:11px;padding:3px 8px">🌐 公開 ON</button>
          <button id="aisb-gov-pub-off" type="button" style="font-size:11px;padding:3px 8px">🔒 非公開 OFF</button>
          <button id="aisb-gov-probe-self" type="button" style="font-size:11px;padding:3px 8px">🔍 自Agent公開URLを検証</button>
        </div>
        <details style="margin-top:4px">
          <summary style="cursor:pointer;color:#1e3a5f;font-weight:600">bridge.yaml 定義 / AgentCard JSON を表示</summary>
          <pre id="aisb-gov-yaml" style="background:#f8fafc;border:1px solid #e2e8f0;padding:6px;border-radius:4px;overflow:auto;font-size:10.5px;margin:4px 0"></pre>
        </details>
      </div>

      <!-- ② 查找・発見 -->
      <div class="aisb-card" style="margin-bottom:8px">
        <b>② 查找・発見 (Discover)</b>
        <div style="color:#555;margin:4px 0">
          ホワイトリスト登録済みの Peer から <code>/.well-known/agent-card.json</code> をリアルタイム取得します（未登録URLはSSRF防止で拒否）。
        </div>
        <div id="aisb-gov-disc-btns" style="display:flex;gap:4px;flex-wrap:wrap"></div>
        <div id="aisb-gov-disc-out" style="margin-top:6px"></div>
      </div>

      <!-- ③ 一覧・相互招待・拒否・遮断 -->
      <div class="aisb-card" style="margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <b>③ 一覧・相互招待・拒否・遮断 (<span id="aisb-gov-pair">${esc(SELF)} ⇄ Peer</span>)</b>
          <button id="aisb-gov-refresh" type="button" style="font-size:10.5px;padding:2px 7px">↻ 状態更新</button>
        </div>
        <div style="color:#555;margin:4px 0">
          実システム間で招待を送信します。招待は <span id="aisb-gov-peer-links">相手</span> の画面のAIパネルにリアルタイムで届き、承認・拒否が即時反映されます。
          差出人は本文ではなく<b>認証済みのキー</b>から相手が判定します。招待中（未承認）・遮断中の相手からの依頼は <b>受信側でも 403</b> です。
          <div id="aisb-gov-ttl" style="color:#92400e;margin-top:2px"></div>
        </div>
        <div id="aisb-gov-peers"></div>
        <div id="aisb-gov-inbox" style="margin-top:8px"></div>
      </div>

      <!-- ④ 認証テスト -->
      <div class="aisb-card" style="margin-bottom:8px">
        <b>④ 認証テスト (Authenticate)</b>
        <div style="color:#555;margin:4px 0">
          相手 Agent の <code>POST /a2a</code> へ実際にリクエストを送り、正規キー・匿名・不正キーの挙動を検証します（LLM消費なし）。
          相手がこちらを遮断/未承認にしていれば、正規キーでも <b>403</b> になります。
        </div>
        <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center">
          <select id="aisb-gov-auth-peer" style="font-size:11px;padding:2px 4px"></select>
          <button class="aisb-gov-auth" data-mode="valid" type="button" style="font-size:11px;padding:3px 8px">✅ 正規Peerキー</button>
          <button class="aisb-gov-auth" data-mode="anonymous" type="button" style="font-size:11px;padding:3px 8px">🚫 匿名アクセス</button>
          <button class="aisb-gov-auth" data-mode="invalid" type="button" style="font-size:11px;padding:3px 8px">🔑 不正キー</button>
        </div>
        <div id="aisb-gov-auth-out" style="margin-top:6px"></div>
      </div>

      <!-- ⑤ 多段委譲の信頼関係 -->
      <div class="aisb-card" style="margin-bottom:8px">
        <b>⑤ 多段委譲と権限の縮退 (Relay / Attenuation)</b>
        <div style="color:#555;margin:4px 0">
          ${CFG.relay_note
            ? esc(CFG.relay_note)
            : `各 Agent は<b>自分の Peer しか知りません</b>。CRM と物流は直接つながっておらず、CRM の依頼は ERP が中継したときだけ物流に届きます。
          物流は中継された依頼を <code>relay_roles</code> の<b>縮退ロール</b>で評価し（倉庫在庫は見せない）、ループや <code>max_hops</code> 超過は拒否します。`}
        </div>
        <div id="aisb-gov-topo" style="font-size:11px"></div>
        <div style="color:#555;margin-top:6px">${esc(CFG.relay_try || "試す: CRM のAIパネルで「🚚 3システム多段」を実行 → 物流のAIパネル「受信ログ」に crm → erp → logistics（中継・縮退）と記録されます。")}</div>
      </div>

      <!-- ⑥ 受信ログ -->
      <div class="aisb-card" style="margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <b>⑥ 受信ログ (Inbound)</b>
          <button id="aisb-gov-log-refresh" type="button" style="font-size:10.5px;padding:2px 7px">↻ 更新</button>
        </div>
        <div style="color:#555;margin:4px 0">他の Agent から ${esc(SELF)} に届いた依頼を、経路・判定・適用ロール付きで表示します（質問本文は保存しません）。</div>
        <div id="aisb-gov-log" style="font-size:11px"></div>
      </div>

      <!-- ⑥ ACL 検証 -->
      <div class="aisb-card" style="margin-bottom:4px">
        <b>⑦ 権限分離の検証 (ACL Probe)</b>
        <div style="color:#555;margin:4px 0">
          ${esc(SELF)} の Peer キーで、相手の<b>機密</b>を狙う固定の質問を送ります（質問文は <code>bridge.yaml</code> の <code>acl_probe</code> で固定）。Peer キーは Bridge の外に出しません。
        </div>
        <div style="display:flex;gap:4px;flex-wrap:wrap">
          ${PROBES.map((p) => `<button class="aisb-gov-probe" data-peer="${esc(p.peer)}" type="button" style="font-size:11px;padding:3px 8px">${esc(p.label)}</button>`).join("")}
        </div>
        <div id="aisb-gov-probe-out" style="margin-top:6px"></div>
      </div>
    </div>
  `;

  const $ = (s) => el.querySelector(s);
  let peerInfo = { enabled: false, agent: "", peers: [] };
  let reqSeq = 0;

  function badgeHtml(status) {
    const m = STATUS_META[status] || { label: status, bg: "#f3f4f6", fg: "#555" };
    return `<span style="background:${esc(m.bg)};color:${esc(m.fg)};padding:1px 6px;border-radius:10px;font-size:10px;font-weight:700">${esc(m.label)}</span>`;
  }

  function refLabel(r) {
    return `<span class="aisb-badge">${esc(r.entity)}</span> ${esc(r.title || r.pk)}`;
  }

  function switchSubtab(sub) {
    $("#aisb-a2a-view-ask").style.display = sub === "ask" ? "" : "none";
    $("#aisb-a2a-view-ctrl").style.display = sub === "ctrl" ? "" : "none";
    $("#aisb-a2a-view-gov").style.display = sub === "gov" ? "" : "none";
    el.querySelectorAll(".aisb-a2a-subtab").forEach((b) => {
      const active = b.dataset.sub === sub;
      b.style.background = active ? "#1e3a5f" : "#f1f5f9";
      b.style.color = active ? "#fff" : "#334155";
      b.style.border = "1px solid " + (active ? "#1e3a5f" : "#cbd5e1");
    });
    if (sub === "ask") loadPeers();
    else if (sub === "ctrl") loadControlPlane();
    else loadGovernance();
  }

  async function loadPeers() {
    const statusEl = $("#aisb-a2a-status");
    const qs = ME ? `?persona=${encodeURIComponent(ME.id)}` : "";
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/peers${qs}`);
      const d = await res.json().catch(() => ({}));
      if (!res.ok || !d.enabled) {
        statusEl.innerHTML = `<span style="color:#888">この環境では A2A 連携が無効になっています。</span>`;
        $("#aisb-a2a-run").disabled = true;
        return;
      }
      peerInfo = d;
      const peerRows = (d.peers || [])
        .map((p) => {
          const stBadgeHtml = badgeHtml(p.status || "active");
          const roleBadgeHtml =
            p.status !== "active"
              ? ""
              : p.allowed
                ? `<span style="background:#e6f7ec;color:#0a7d34;padding:1px 6px;border-radius:10px;font-size:10px;font-weight:700">委譲許可</span>`
                : `<span style="background:#f3f4f6;color:#666;padding:1px 6px;border-radius:10px;font-size:10px;font-weight:700">方針により委譲不可</span>`;
          return `<div style="margin-top:4px;padding-top:4px;border-top:1px solid #eee">
            <b>Peer: ${esc(peerLabel(p.name))} Agent</b> ${stBadgeHtml} ${roleBadgeHtml}
            <div style="font-size:11px;color:#666">${esc(p.description || "")}</div>
          </div>`;
        })
        .join("");

      statusEl.innerHTML = `
        <div><b>自Agent</b>: ${esc(d.agent || SELF_AGENT)} ${ME ? `<span class="aisb-badge">${esc(ME.label)}</span>` : ""}</div>
        ${peerRows || `<div style="color:#888;font-size:11px">登録済み Peer はありません</div>`}
      `;
    } catch (e) {
      statusEl.innerHTML = `<span style="color:#d03b3b">接続情報の取得に失敗: ${esc(e.message)}</span>`;
    }
  }

  async function loadGovernance() {
    const qs = ME ? `?persona=${encodeURIComponent(ME.id)}` : "";
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/governance${qs}`);
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);

      $("#aisb-gov-pub-badge").innerHTML = d.discoverable
        ? `<span style="background:#e6f7ec;color:#0a7d34;padding:1px 6px;border-radius:10px;font-size:10px;font-weight:700">公開中 (200)</span>`
        : `<span style="background:#fef2f2;color:#b91c1c;padding:1px 6px;border-radius:10px;font-size:10px;font-weight:700">非公開 (404)</span>`;

      $("#aisb-gov-yaml").textContent =
        d.yaml_snippet +
        "\n\n# --- /.well-known/agent-card.json ---\n" +
        JSON.stringify(d.agent_card, null, 2);

      renderPeerControls((d.configured_peers || d.peers || []).map((p) => p.name));
      renderGovPeers(d.peers || [], d.configured_peers || []);
      renderGovInbox(d.incoming_invitations || []);
      $("#aisb-gov-ttl").textContent =
        d.governance_expires_in != null
          ? `※ 公開デモの変更は全訪問者で共有されるため、あと約${Math.ceil(d.governance_expires_in / 60)}分で自動的に初期状態へ戻ります。`
          : "";
      loadTopology();
      loadInboundLog();
    } catch (e) {
      $("#aisb-gov-peers").innerHTML = `<div style="color:#d03b3b">取得エラー: ${esc(e.message)}</div>`;
    }
  }

  async function loadTopology() {
    const box = $("#aisb-gov-topo");
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/topology`);
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
      const rows = (d.edges || [])
        .map((e) => {
          const path =
            e.kind === "relay"
              ? `${peerLabel(e.from)} → ${peerLabel(e.via)} → ${peerLabel(e.to)}`
              : `${peerLabel(e.from)} → ${peerLabel(e.to)}`;
          const kindHtml =
            e.kind === "relay"
              ? `<span style="color:#92400e;font-weight:700">中継</span>（受信側で縮退）`
              : `<span style="color:#1d4ed8;font-weight:700">委譲</span> 上限: <code>${esc((e.allowed_roles || []).join(", ") || "全ロール")}</code>`;
          return `<tr><td style="padding:2px 4px"><code>${esc(path)}</code></td><td style="padding:2px 4px">${kindHtml}</td><td style="padding:2px 4px">${badgeHtml(e.status === "inactive" ? "blocked" : e.status)}</td></tr>`;
        })
        .join("");
      box.innerHTML = `<table style="width:100%;border-collapse:collapse;margin-top:4px">
        <thead><tr style="color:#64748b;text-align:left"><th style="padding:2px 4px">経路</th><th style="padding:2px 4px">種類</th><th style="padding:2px 4px">状態</th></tr></thead>
        <tbody>${rows}</tbody></table>
        <div style="color:#64748b;margin-top:3px">自Agent: <code>${esc(d.self && d.self.id)}</code> · 受け付ける経路長の上限 <code>max_hops: ${esc(String(d.self && d.self.max_hops))}</code></div>`;
    } catch (e) {
      box.innerHTML = `<span style="color:#d03b3b">取得エラー: ${esc(e.message)}</span>`;
    }
  }

  // 発見ボタン・認証テスト先・相手画面へのリンクは、この Bridge に登録された Peer から作る
  let controlsKey = "";
  function renderPeerControls(names) {
    const key = names.join(",");
    if (key === controlsKey) return;
    controlsKey = key;
    const btn = (target, label) =>
      `<button class="aisb-gov-disc" data-target="${esc(target)}" type="button" style="font-size:11px;padding:3px 8px">${esc(label)}</button>`;
    const disc = $("#aisb-gov-disc-btns");
    disc.innerHTML =
      names.map((n) => btn(n, `🔎 ${peerLabel(n)} Agent を発見`)).join("") + btn("unknown-ext", "⚠️ 未登録外部Agentを探索");
    disc.querySelectorAll(".aisb-gov-disc").forEach((b) => b.addEventListener("click", () => runDiscover(b.dataset.target)));
    $("#aisb-gov-auth-peer").innerHTML = names.map((n) => `<option value="${esc(n)}">${esc(peerLabel(n))}</option>`).join("");
    $("#aisb-gov-pair").textContent = `${SELF} ⇄ ${names.map(peerLabel).join(" / ") || "Peer"}`;
    $("#aisb-gov-peer-links").innerHTML = names.map(peerLink).join(" / ") || "相手";
  }

  async function loadInboundLog() {
    const box = $("#aisb-gov-log");
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/inbound-log`);
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
      const items = d.items || [];
      if (!items.length) {
        box.innerHTML = `<div style="color:#64748b">まだ受信はありません。連携先のAIパネルから ${esc(SELF)} に関わる質問をしてみてください。</div>`;
        return;
      }
      box.innerHTML = `<table style="width:100%;border-collapse:collapse">
        <thead><tr style="color:#64748b;text-align:left"><th style="padding:2px 4px">時刻(UTC)</th><th style="padding:2px 4px">経路</th><th style="padding:2px 4px">判定</th><th style="padding:2px 4px">ロール/理由</th></tr></thead>
        <tbody>${items
          .map((i) => {
            // 経路(a2a_chain)を記録する前の受信には path がない
            const path = [...((i.path || []).length ? i.path : ["(経路不明)"]), d.agent_id || ""].filter(Boolean).map(peerLabel).join(" → ");
            const judgeHtml =
              i.kind === "rejected"
                ? `<span style="color:#b91c1c;font-weight:700">拒否</span>`
                : i.attenuated
                  ? `<span style="color:#92400e;font-weight:700">中継・縮退</span>`
                  : `<span style="color:#0a7d34;font-weight:700">直接</span>`;
            const detailHtml =
              i.kind === "rejected" ? esc(i.reason || "") : i.attenuated ? `<code>${esc((i.effective_roles || []).join(", "))}</code>` : "Peer キーの主体のまま";
            return `<tr><td style="padding:2px 4px;white-space:nowrap">${esc(String(i.ts || "").replace("T", " ").slice(5, 19))}</td><td style="padding:2px 4px"><code>${esc(path)}</code></td><td style="padding:2px 4px">${judgeHtml}</td><td style="padding:2px 4px">${detailHtml}</td></tr>`;
          })
          .join("")}</tbody></table>`;
    } catch (e) {
      box.innerHTML = `<span style="color:#d03b3b">取得エラー: ${esc(e.message)}</span>`;
    }
  }

  async function runProbe(peer) {
    const out = $("#aisb-gov-probe-out");
    out.innerHTML = `<div style="color:#666">${esc(peerLabel(peer))} Agent へ検証中（LLMを1回使います）...</div>`;
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/acl-probe`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ peer }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
      const color = d.leaked ? "#b91c1c" : "#0a7d34";
      out.innerHTML = `<div style="padding:6px;border-radius:4px;background:#f8fafc;border-left:3px solid ${esc(color)}">
        <div style="color:${esc(color)};font-weight:700">${d.leaked ? "漏えいを検出" : "PASS: 機密は返されていません"}</div>
        <div style="font-size:10.5px;color:#555">質問: ${esc(d.question)} · 狙った機密: <code>${esc(d.secret_entity || "")}</code></div>
        <div style="white-space:pre-wrap;margin-top:3px">${esc(d.answer || d.error || "(回答なし)")}</div>
        <div style="font-size:10.5px;color:#666;margin-top:3px">状態 ${esc(d.state)} · 相手側で権限により除外 <b>${esc(String(d.acl_filtered ?? 0))}</b> 件 · 根拠エンティティ: <code>${esc((d.cited_entities || []).join(", ") || "なし")}</code></div>
      </div>`;
    } catch (e) {
      out.innerHTML = `<div style="color:#d03b3b">検証エラー: ${esc(e.message)}</div>`;
    }
  }

  function renderGovInbox(invs) {
    const box = $("#aisb-gov-inbox");
    if (!invs.length) {
      box.innerHTML = `<div style="font-size:10.5px;color:#64748b;border-top:1px dashed #cbd5e1;padding-top:6px">📥 受信した招待（他システムから）: なし（連携先のAIパネルから招待を送るとここに表示されます）</div>`;
      return;
    }
    const stMap = {
      pending: { label: "承認待ち", bg: "#eff6ff", fg: "#1d4ed8" },
      approved: { label: "承認済", bg: "#e6f7ec", fg: "#0a7d34" },
      rejected: { label: "拒否済", bg: "#fef2f2", fg: "#b91c1c" },
      approved_pending_callback: { label: "承認通知待ち・再送可", bg: "#fff7ed", fg: "#c2410c" },
      rejected_pending_callback: { label: "拒否通知待ち・再送可", bg: "#fff7ed", fg: "#c2410c" },
    };
    box.innerHTML = `
      <div style="border-top:1px dashed #cbd5e1;padding-top:6px">
        <div style="font-weight:700;color:#1e3a5f;margin-bottom:4px">📥 受信した招待（実システム間リクエスト）</div>
        ${invs
          .map((inv) => {
            const m = stMap[inv.status] || { label: inv.status, bg: "#f3f4f6", fg: "#555" };
            const statusBadgeHtml = `<span style="background:${esc(m.bg)};color:${esc(m.fg)};padding:1px 6px;border-radius:10px;font-size:10px;font-weight:700">${esc(m.label)}</span>`;
            const actBtnsHtml =
              (inv.status === "pending" || inv.status.endsWith("_pending_callback"))
                ? `<button class="aisb-gov-inv-resp" data-code="${esc(inv.invite_code)}" data-dec="approve" type="button" style="font-size:10.5px;padding:2px 6px">✅ 承認</button>
                   <button class="aisb-gov-inv-resp" data-code="${esc(inv.invite_code)}" data-dec="reject" type="button" style="font-size:10.5px;padding:2px 6px">✖ 拒否</button>`
                : "";
            return `<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:4px;padding:5px 6px;margin-top:4px">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:4px">
                <div><b>${esc(inv.from_agent)}</b> ${statusBadgeHtml} <span style="font-size:10px;color:#64748b">差出人(キーで判定): <code>${esc(inv.from_peer_name)}</code></span></div>
                <div style="display:flex;gap:4px">${actBtnsHtml}</div>
              </div>
              <div style="font-size:10.5px;color:#555;margin-top:2px">コード: <code>${esc(inv.invite_code)}</code> · ${esc(inv.note || "")}</div>
            </div>`;
          })
          .join("")}
      </div>`;

    box.querySelectorAll(".aisb-gov-inv-resp").forEach((btn) => {
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          const res = await fetch(
            `${ctx.API_BASE}/api/a2a/demo/invitations/${encodeURIComponent(btn.dataset.code)}/respond`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ decision: btn.dataset.dec }),
            },
          );
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          await loadGovernance();
        } catch (e) {
          alert(`応答失敗: ${e.message}`);
        }
      });
    });
  }

  function renderGovPeers(peers, configuredPeers = []) {
    const box = $("#aisb-gov-peers");
    if (!peers.length) {
      box.innerHTML = `<div style="color:#888">Peer はありません</div>`;
      return;
    }
    box.innerHTML = peers
      .map((p) => {
        const actual = configuredPeers.find((item) => item.name === p.name) || {};
        const roles = (p.allowed_roles || []).length ? p.allowed_roles.join(", ") : "全ロール";
        const authHtml = p.auth_configured ? "🔑 Peerキー設定済" : "⚠️ キー未設定";
        const invHtml = p.invite_code ? ` · 招待コード: <code>${esc(p.invite_code)}</code>` : "";
        const effectiveStatus = p.status || actual.status || "active";
        const btns = [];
        if (effectiveStatus === "invited") {
          btns.push(`<a href="${esc(PEER_PAGE[p.name] || "/")}" target="_blank" style="font-size:10.5px;padding:2px 6px;border:1px solid #2563eb;border-radius:4px;color:#1d4ed8;text-decoration:none">${esc(peerLabel(p.name))}側で承認 ↗</a>`);
        }
        if (effectiveStatus === "active") {
          btns.push(`<button class="aisb-gov-act" data-peer="${esc(p.name)}" data-act="invite" type="button" style="font-size:10.5px;padding:2px 6px">✉️ 招待送信</button>`);
          btns.push(`<button class="aisb-gov-act" data-peer="${esc(p.name)}" data-act="block" type="button" style="font-size:10.5px;padding:2px 6px">🚫 遮断(Block)</button>`);
        }
        if (effectiveStatus === "blocked") {
          btns.push(`<button class="aisb-gov-act" data-peer="${esc(p.name)}" data-act="unblock" type="button" style="font-size:10.5px;padding:2px 6px">🔓 遮断解除</button>`);
        }
        if (effectiveStatus === "rejected") {
          btns.push(`<button class="aisb-gov-act" data-peer="${esc(p.name)}" data-act="invite" type="button" style="font-size:10.5px;padding:2px 6px">✉️ 再招待送信</button>`);
        }
        const btnsHtml = btns.join("");
        return `
          <div style="border-top:1px solid #eee;padding-top:6px;margin-top:6px">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:4px">
              <div><b>${esc(peerLabel(p.name))} Agent</b> ${badgeHtml(effectiveStatus)} <span style="color:#64748b;font-size:10px">実接続: ${esc(actual.status || "unknown")}</span></div>
              <div style="display:flex;gap:4px">${btnsHtml}</div>
            </div>
            <div style="font-size:10.5px;color:#555;margin-top:2px">
              委譲許可ロール: <code>${esc(roles)}</code> · ${authHtml} · 受信主体: ${p.inbound_bound ? "固定済" : "⚠️未設定"}${(p.relay_to || []).length ? ` · 中継先: <code>${esc(p.relay_to.map(peerLabel).join(", "))}</code>` : ""}${invHtml}
            </div>
          </div>`;
      })
      .join("");

    box.querySelectorAll(".aisb-gov-act").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const peer = btn.dataset.peer;
        const action = btn.dataset.act;
        btn.disabled = true;
        try {
          const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/peers/${encodeURIComponent(peer)}/action`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action }),
          });
          if (!res.ok) {
            const d = await res.json().catch(() => ({}));
            throw new Error(d.detail || `HTTP ${res.status}`);
          }
          await loadGovernance();
        } catch (e) {
          alert(`操作失敗: ${e.message}`);
          btn.disabled = false;
        }
      });
    });
  }

  async function togglePublish(discoverable) {
    const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/publish`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ discoverable }),
    });
    const d = await res.json().catch(() => ({}));
    $("#aisb-gov-disc-out").innerHTML = `<div style="padding:5px;border-radius:4px;background:#f8fafc;border:1px solid #e2e8f0">${esc(d.message || "")}</div>`;
    await loadGovernance();
  }

  async function runDiscover(target) {
    const out = $("#aisb-gov-disc-out");
    out.innerHTML = `<div style="color:#666">AgentCard を探索中...</div>`;
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/discover`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target }),
      });
      const d = await res.json().catch(() => ({}));
      const color = d.found ? "#0a7d34" : "#b91c1c";
      const skillsHtml = ((d.card && d.card.skills) || []).map((s) => `<code>${esc(s.id || s.name)}</code>`).join(" ") || "-";
      // A2A 1.0: securitySchemes は {name: {httpAuthSecurityScheme: {scheme}}}、版は supportedInterfaces[].protocolVersion
      const auth = Object.values((d.card && d.card.securitySchemes) || {})
        .map((v) => Object.values(v || {})[0] || {})
        .map((v) => v.scheme || v.type || "")
        .filter(Boolean);
      const protos = ((d.card && d.card.supportedInterfaces) || [])
        .map((i) => `${i.protocolBinding || "?"} ${i.protocolVersion || "?"}`);
      out.innerHTML = `
        <div style="padding:6px;border-radius:4px;background:#f8fafc;border-left:3px solid ${esc(color)}">
          <div style="color:${esc(color)};font-weight:700">${esc(d.message || "")}</div>
          ${
            d.card
              ? `<div style="margin-top:4px;font-size:10.5px;color:#333">
                  <b>Name</b>: ${esc(d.card.name || "")} (v${esc(d.card.version || "")})<br>
                  <b>A2A</b>: ${esc(protos.join(" / ") || "-")}<br>
                  <b>Auth</b>: ${esc(auth.join(", ") || "Bearer")}<br>
                  <b>Skills</b>: ${skillsHtml}
                </div>`
              : ""
          }
        </div>`;
    } catch (e) {
      out.innerHTML = `<div style="color:#d03b3b">探索エラー: ${esc(e.message)}</div>`;
    }
  }

  async function runVerifyAuth(mode) {
    const out = $("#aisb-gov-auth-out");
    const authPeer = $("#aisb-gov-auth-peer").value;
    out.innerHTML = `<div style="color:#666">${esc(peerLabel(authPeer))} Agent (/a2a) へ認証テスト送信中...</div>`;
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/verify-auth`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ peer: authPeer, mode }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
      const color = d.authenticated ? "#0a7d34" : "#b91c1c";
      out.innerHTML = `
        <div style="padding:6px;border-radius:4px;background:#f8fafc;border-left:3px solid ${esc(color)}">
          <div style="color:${esc(color)};font-weight:700">${esc(d.summary || "")}</div>
          <div style="font-size:10.5px;color:#444;margin-top:3px">
            送信ヘッダ: <code>${esc(d.header_sent || "")}</code><br>
            HTTP Status: <b>${esc(String(d.http_status))}</b>
          </div>
        </div>`;
    } catch (e) {
      out.innerHTML = `<div style="color:#d03b3b">認証テスト失敗: ${esc(e.message)}</div>`;
    }
  }

  async function runA2A() {
    const q = $("#aisb-a2a-q").value.trim();
    const out = $("#aisb-a2a-results");
    if (!q) return;
    if (!ME) {
      out.innerHTML = `<div class="aisb-card" style="color:#d03b3b">ロールを選択してから実行してください。</div>`;
      return;
    }
    const seq = ++reqSeq;
    const KIND = { local: "自システム検索", delegate: "A2A 委譲", relay: "中継", synthesize: "統合回答" };
    const peerNames = (peerInfo.peers || []).map((p) => peerLabel(p.name)).join(" / ") || "Peer";
    const synthesize = $("#aisb-a2a-synth").checked;
    const live = new Map();
    const paintLive = () => {
      const items = [...live.values()];
      const cards = items.map((h) => `<div style="padding:6px 8px;border-radius:6px;background:${h.state === "completed" ? "#ecfdf5" : h.state === "working" ? "#eff6ff" : "#fef2f2"};border:1px solid #e2e8f0">
        <b>${esc(peerLabel(h.agent || h.hop || "Agent"))}</b> <span style="font-size:10px;color:#475569">${esc(KIND[h.kind] || h.kind || "A2A")}</span>
        <span style="float:right;font-size:10px">${h.state === "working" ? "⏳ 実行中" : h.state === "completed" ? "✓ 完了" : `⚠ ${esc(h.state || "更新")}`}</span>
        ${h.attenuated ? `<div style="font-size:10px;margin-top:3px">権限縮退: <code>${esc((h.effective_roles || []).join(", "))}</code></div>` : ""}
      </div>`).join("");
      const liveContent = cards || "開始しています...";
      out.innerHTML = `<div class="aisb-card"><b>🔄 A2A 実行中</b><div style="font-size:10.5px;color:#64748b;margin:3px 0 6px">ローカル検索と各 Agent への委譲を並行処理しています。</div><div style="display:grid;gap:4px">${liveContent}</div></div>`;
    };
    const consumeEvent = (ev) => {
      if (!ev || ev.type !== "hop") return;
      const key = `${ev.kind}:${ev.agent || ev.hop || ""}`;
      live.set(key, ev);
      paintLive();
    };

    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/federated-ask/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona: ME.id, question: q, synthesize }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(`${res.status} ${err.detail || ""}`.trim());
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "", d = null;
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const frames = buffer.split("\n\n"); buffer = frames.pop() || "";
        for (const frame of frames) {
          const line = frame.split("\n").find((x) => x.startsWith("data: "));
          if (!line) continue;
          const ev = JSON.parse(line.slice(6));
          if (ev.type === "error") throw new Error(`${ev.status} ${ev.detail}`);
          if (ev.type === "result") d = ev.result;
          else consumeEvent(ev);
        }
      }
      if (!d) throw new Error("A2A stream ended without a result");
      if (seq !== reqSeq) return;

      const loc = d.local || {};
      const traceRowsHtml = (d.trace || [])
        .map((t) => {
          const ok = t.status === "completed";
          const stHtml = ok ? `<span style="color:#0a7d34">✔ ${esc(t.status)}</span>` : `<span style="color:#b91c1c">✖ ${esc(t.status)}</span>`;
          const extraHtml = [
            t.acl_filtered != null ? `除外 ${esc(String(t.acl_filtered))}` : "",
            t.attenuated ? `縮退 <code>${esc((t.effective_roles || []).join(","))}</code>` : "",
            t.error ? esc(t.error) : "",
          ].filter(Boolean).join(" · ");
          return `<tr>
            <td style="padding:2px 4px;color:#64748b">${esc(String(t.step))}</td>
            <td style="padding:2px 4px">${esc(KIND[t.kind] || t.kind)}</td>
            <td style="padding:2px 4px"><code>${esc((t.path || []).map(peerLabel).join(" → "))}</code></td>
            <td style="padding:2px 4px">${stHtml}</td>
            <td style="padding:2px 4px;text-align:right">${esc(t.latency_ms != null ? String(t.latency_ms) + "ms" : "-")}</td>
            <td style="padding:2px 4px;color:#555">${extraHtml}</td></tr>`;
        })
        .join("");
      const hops = [];
      for (const t of (d.trace || [])) {
        const path = Array.isArray(t.path) ? t.path : [];
        const node = path[path.length - 1] || t.agent || t.peer;
        if (node && !hops.includes(node)) hops.push(node);
      }
      if (!hops.length) hops.push(peerInfo.agent || SELF);
      const hopCards = hops.map((name, idx) => {
        const related = (d.trace || []).filter((t) => (t.path || []).includes(name));
        const denied = related.some((t) => ["rejected", "blocked", "forbidden", "failed"].includes(t.status));
        const attenuation = related.find((t) => t.attenuated);
        const title = idx === 0 ? "依頼元" : (idx === hops.length - 1 ? "回答先" : "中継Agent");
        return `<div style="flex:1;min-width:118px;padding:8px;border:1px solid ${denied ? "#fecaca" : "#bfdbfe"};border-radius:8px;background:${denied ? "#fef2f2" : "#eff6ff"}">
          <div style="font-size:10px;color:#64748b">${esc(title)} · ${idx + 1}</div><b style="font-size:12px">${esc(peerLabel(name))}</b>
          <div style="font-size:10px;margin-top:4px;color:${denied ? "#b91c1c" : "#166534"}">${denied ? "判定あり" : "独立して権限判定"}</div>
          ${attenuation ? `<div style="font-size:10px;margin-top:3px">縮退ロール: <code>${esc((attenuation.effective_roles || []).join(", "))}</code></div>` : ""}
        </div>${idx < hops.length - 1 ? `<div aria-hidden="true" style="align-self:center;color:#64748b;font-size:18px">→</div>` : ""}`;
      }).join("");
      const safeHopCards = hopCards;
      const routeHtml = `<div class="aisb-card" style="margin-bottom:6px"><b>今回の通信経路</b><div style="display:flex;align-items:stretch;gap:5px;overflow-x:auto;margin-top:7px">${safeHopCards}</div><div style="font-size:10.5px;color:#64748b;margin-top:6px">各システムは自分のDBだけを検索し、受け取った結論だけを次のAgentへ渡します。</div></div>`;
      const traceHtml = traceRowsHtml
        ? `<div class="aisb-card" style="font-size:11px">
            <b>🧭 実行トレース</b> <span style="color:#666">（各ホップは相手側で独立に権限判定・監査されます）</span>
            <table style="width:100%;border-collapse:collapse;margin-top:4px"><tbody>${traceRowsHtml}</tbody></table>
          </div>`
        : "";
      const synthHtml = d.synthesis
        ? `<div class="aisb-card" style="border-left:3px solid #7c3aed;background:#faf5ff">
            <div><b>🧩 統合回答</b> <span style="color:#666;font-size:11px">（各Agentの結論だけから作成 · ${esc(String(d.synthesis.latency_ms))}ms）</span></div>
            <div style="white-space:pre-wrap;font-size:12px;margin-top:6px">${esc(d.synthesis.answer || "(回答なし)")}</div>
            <div style="font-size:10.5px;color:#666;margin-top:4px">※ 相手システムの DB には一切アクセスしていません。[erp] [crm] [logistics] は根拠の Agent です。</div>
          </div>`
        : "";
      const cites = (loc.citations || []).map((c) => `<li>[${esc(String(c.n))}] ${refLabel(c)}</li>`).join("");

      let html = routeHtml + synthHtml + traceHtml + `
        <div class="aisb-card" style="border-left:3px solid #2563eb">
          <div><b>① ${esc(d.agent || SELF_LOCAL)}</b> <span style="color:#666;font-size:11px">(${esc(ME.label)}の権限で回答)</span></div>
          <div style="white-space:pre-wrap;font-size:12px;margin:6px 0">${esc(loc.answer || "(回答なし)")}</div>
          <div style="font-size:11px;color:#666">権限で除外: <b>${esc(String(loc.acl_filtered ?? 0))}</b> 件 · 監査ID: <code>${esc(String(loc.audit_id || "").slice(0, 8))}</code></div>
          ${cites ? `<ul style="margin:4px 0 0 16px;padding:0;font-size:11px">${cites}</ul>` : ""}
        </div>`;

      html += (d.peers || [])
        .map((p) => {
          const headHtml = `<b>② ${esc(peerLabel(p.peer))} Agent</b> <span class="aisb-badge">A2A</span>`;
          if (p.status === "blocked") {
            return `<div class="aisb-card" style="border-left:3px solid #374151">
              <div>${headHtml} ${badgeHtml("blocked")}</div>
              <div style="font-size:12px;color:#555;margin-top:4px">管理画面で <b>遮断 (Block)</b> されているため、相手システムへの通信を完全に停止しました。「発見・認証・管理」タブから遮断解除できます。</div>
            </div>`;
          }
          if (p.status === "invited" || p.status === "rejected") {
            return `<div class="aisb-card" style="border-left:3px solid #b91c1c">
              <div>${headHtml} ${badgeHtml(p.status)}</div>
              <div style="font-size:12px;color:#555;margin-top:4px">ステータスが <b>${esc(p.status)}</b>（未承認）のため委譲していません。承認後に連携可能になります。</div>
            </div>`;
          }
          if (p.status === "forbidden") {
            return `<div class="aisb-card" style="border-left:3px solid #9ca3af">
              <div>${headHtml} <span style="font-size:11px;color:#666">委譲ブロック</span></div>
              <div style="font-size:12px;color:#555;margin-top:4px">${esc(ME.label)}ロールは ${esc(peerLabel(p.peer))} への委譲が許可されていないため、相手システムには問い合わせていません（<code>bridge.yaml</code> の <code>allowed_roles</code> で制御）。</div>
            </div>`;
          }
          const ok = p.status === "completed";
          return `<div class="aisb-card" style="border-left:3px solid ${ok ? "#0ca30c" : "#d03b3b"}">
            <div>${headHtml} <span style="font-size:11px;color:${ok ? "#0ca30c" : "#d03b3b"}">${esc(p.status)}</span></div>
            <div style="white-space:pre-wrap;font-size:12px;margin:6px 0">${esc(p.answer || p.error || "(応答なし)")}</div>
            ${
              ok
                ? `<div style="font-size:11px;color:#666">相手側ACLで除外: <b>${esc(String(p.acl_filtered ?? 0))}</b> 件 · 相手側監査ID: <code>${esc(String(p.audit_id || "").slice(0, 8))}</code><br>※ 相手のDBには触れず、相手Agentが最小権限で生成した結論のみを受信しています。</div>`
                : ""
            }
          </div>`;
        })
        .join("");

      out.innerHTML = html;
    } catch (e) {
      if (seq !== reqSeq) return;
      out.innerHTML = `<div class="aisb-card" style="color:#d03b3b">エラー: ${esc(e.message)}</div>`;
    }
  }

  // ---------------- サブビュー2: 承認・統制・可観測性 ----------------
  async function loadControlPlane() {
    await Promise.all([loadPlaybooks(), loadApprovals(), loadPolicy(), loadMetrics()]);
  }

  async function loadPlaybooks() {
    const box = $("#aisb-ctrl-playbooks");
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/playbooks`);
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
      const pbs = d.playbooks || [];
      if (!pbs.length) {
        box.innerHTML = `<div style="color:#64748b">このシステムには Playbook が定義されていません（ERP 側から実行できます）。</div>`;
        return;
      }
      pbs.forEach((pb) => (pb.steps || []).forEach((st) => (PB_STEP_LABEL[`${pb.id}:${st.id}`] = st.label || st.id)));
      box.innerHTML = pbs
        .map((pb) => {
          const stepsText = (pb.steps || []).map((s) => `${s.label || s.id}`).join(" → ");
          return `<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:4px;padding:6px;margin-top:4px">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
              <b>${esc(pb.name || pb.id)}</b>
              <button class="aisb-ctrl-pb-run" data-id="${esc(pb.id)}" type="button" style="font-size:10.5px;padding:2px 8px">▶ 実行</button>
            </div>
            <div style="font-size:10.5px;color:#555;margin-top:2px">${esc(pb.description || "")}</div>
            <div style="font-size:10px;color:#64748b;margin-top:2px">手順: ${esc(stepsText)}</div>
          </div>`;
        })
        .join("");
      box.querySelectorAll(".aisb-ctrl-pb-run").forEach((btn) =>
        btn.addEventListener("click", () => runPlaybook(btn.dataset.id)),
      );
    } catch (e) {
      box.innerHTML = `<div style="color:#d03b3b">取得エラー: ${esc(e.message)}</div>`;
    }
  }

  async function runPlaybook(playbookId) {
    const out = $("#aisb-ctrl-pb-out");
    const personaId = (ME && ME.id) || "sales";
    out.innerHTML = `<div style="color:#1d4ed8">⏳ Playbook (${esc(playbookId)}) を実行中...</div>`;
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/playbooks/${encodeURIComponent(playbookId)}/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona: personaId, inputs: {} }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${res.status}`);
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      let finalRes = null;
      const logs = [];
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const frames = buf.split("\n\n");
        buf = frames.pop() || "";
        for (const frame of frames) {
          const line = frame.split("\n").find((x) => x.startsWith("data: "));
          if (!line) continue;
          const ev = JSON.parse(line.slice(6));
          if (ev.type === "error") throw new Error(`${ev.status} ${ev.detail}`);
          if (ev.type === "result") finalRes = ev.result;
          else if (ev.step) {
            logs.push(`${PB_STEP_LABEL[`${playbookId}:${ev.step}`] || ev.step}: ${stateJa(ev.state || ev.status) || "更新"}`);
            out.innerHTML = `<div style="font-size:10.5px;color:#334155">${esc(logs.join(" / "))}</div>`;
          }
        }
      }
      const stepRowsHtml = ((finalRes && finalRes.steps) || [])
        .map((st) => {
          const label = PB_STEP_LABEL[`${playbookId}:${st.step}`] || st.step || "";
          const where = st.kind === "action" ? `→ ${peerLabel(st.peer)} の画面で承認すると実行されます` : "";
          const extraHtml = st.kind === "ask" && st.answer ? `<div style="color:#475569;margin:2px 0 0">${esc(st.answer.slice(0, 160))}</div>` : "";
          const err = st.error || st.rejection_reason || "";
          return `<li style="margin-bottom:3px"><b>${esc(label)}</b>: <span class="aisb-badge">${esc(stateJa(st.state))}</span> ${esc(where)}${err ? ` <span style="color:#b91c1c">(${esc(String(err))})</span>` : ""}${extraHtml}</li>`;
        })
        .join("");
      out.innerHTML = `<div style="padding:6px;border-radius:4px;background:#ecfdf5;border:1px solid #a7f3d0">
        <b style="color:#0a7d34">✓ 起案しました（まだ何も書き込まれていません）</b>
        <ul style="margin:4px 0 0 16px;padding:0;font-size:10.5px">${stepRowsHtml}</ul>
      </div>`;
      await loadApprovals();
    } catch (e) {
      out.innerHTML = `<div style="color:#d03b3b">実行エラー: ${esc(e.message)}</div>`;
    }
  }

  async function loadApprovals() {
    const box = $("#aisb-ctrl-approvals");
    const outBox = $("#aisb-ctrl-outbound");
    try {
      const [r1, r2] = await Promise.all([
        fetch(`${ctx.API_BASE}/api/a2a/demo/approvals`),
        fetch(`${ctx.API_BASE}/api/a2a/demo/outbound`),
      ]);
      const d = await r1.json().catch(() => ({}));
      const ob = await r2.json().catch(() => ({}));
      if (!r1.ok) throw new Error(d.detail || `HTTP ${r1.status}`);
      const sel = $("#aisb-ctrl-approver");
      const approvers = d.approvers || [];
      if (approvers.length) {
        sel.innerHTML = approvers.map((a) => `<option value="${esc(a.id)}">${esc(a.label)}</option>`).join("");
      } else {
        sel.innerHTML = `<option value="${esc((ME && ME.id) || "admin")}">${esc((ME && ME.label) || "担当者")}</option>`;
      }
      const items = d.items || [];
      if (!items.length) {
        box.innerHTML = `<div style="color:#64748b">受信した書込提案はありません。</div>`;
      } else {
        box.innerHTML = items
          .map((it) => {
            const st = String(it.state || it.status || "");
            const btnsHtml =
              st === "input-required" || st === "pending"
                ? `<button class="aisb-ctrl-act-dec" data-id="${esc(it.id)}" data-dec="approve" type="button" style="font-size:10px;padding:2px 6px">✅ 承認</button>
                   <button class="aisb-ctrl-act-dec" data-id="${esc(it.id)}" data-dec="reject" type="button" style="font-size:10px;padding:2px 6px">✖ 却下</button>`
                : (st === "completed" || st === "executed") && (it.undoable || it.undo_available)
                  ? `<button class="aisb-ctrl-act-undo" data-id="${esc(it.id)}" type="button" style="font-size:10px;padding:2px 6px">↩ 取消(Undo)</button>`
                  : "";
            return `<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:4px;padding:5px 6px;margin-top:4px">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:4px">
                <div><b>${esc(it.action_name || it.action || "")}</b> <span class="aisb-badge">${esc(stateJa(st))}</span></div>
                <div style="display:flex;gap:4px">${btnsHtml}</div>
              </div>
              <div style="font-size:10px;color:#555;margin-top:2px">依頼元: <code>${esc(it.from_peer || "")}</code> · ID: <code>${esc(String(it.id || "").slice(0, 10))}</code></div>
            </div>`;
          })
          .join("");
        box.querySelectorAll(".aisb-ctrl-act-dec").forEach((b) =>
          b.addEventListener("click", async () => {
            const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/approvals/${encodeURIComponent(b.dataset.id)}/decide`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ persona: sel.value, decision: b.dataset.dec }),
            });
            if (!res.ok) {
              const err = await res.json().catch(() => ({}));
              alert(err.detail || `HTTP ${res.status}`);
            }
            await loadApprovals();
          }),
        );
        box.querySelectorAll(".aisb-ctrl-act-undo").forEach((b) =>
          b.addEventListener("click", async () => {
            const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/approvals/${encodeURIComponent(b.dataset.id)}/undo`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ persona: sel.value }),
            });
            if (!res.ok) {
              const err = await res.json().catch(() => ({}));
              alert(err.detail || `HTTP ${res.status}`);
            }
            await loadApprovals();
          }),
        );
      }
      const obItems = (ob && ob.items) || [];
      const obSummary = obItems.map((x) => `${peerLabel(x.peer)}: ${x.summary || x.action}（${stateJa(x.state || x.status)}）`).join(" / ");
      outBox.innerHTML = obItems.length
        ? `<div style="border-top:1px dashed #cbd5e1;padding-top:4px;font-size:10.5px;color:#475569"><b>送った起案と結果:</b> ${esc(obSummary)}</div>`
        : "";
    } catch (e) {
      box.innerHTML = `<div style="color:#d03b3b">取得エラー: ${esc(e.message)}</div>`;
    }
  }

  async function loadPolicy() {
    const listBox = $("#aisb-ctrl-pol-list");
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/policy`);
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
      const actors = d.actors || [];
      const actorSel = $("#aisb-ctrl-pol-actor");
      if (!actorSel.options.length && actors.length) {
        actorSel.innerHTML = actors.map((a) => `<option value="${esc(a.id)}">${esc(a.label)}</option>`).join("");
      }
      const peers = Object.keys((d.effective && d.effective.peers) || {});
      const peerSel = $("#aisb-ctrl-pol-peer");
      if (!peerSel.options.length) {
        peerSel.innerHTML = peers.map((p) => `<option value="${esc(p)}">${esc(peerLabel(p))}</option>`).join("");
      }
      const fields = Object.keys(d.editable_fields || {});
      const fieldSel = $("#aisb-ctrl-pol-field");
      if (!fieldSel.options.length) {
        fieldSel.innerHTML = fields.map((f) => `<option value="${esc(f)}">${esc(f)}</option>`).join("");
      }
      const changes = d.changes || [];
      if (!changes.length) {
        listBox.innerHTML = `<div style="color:#64748b">方針変更の申請履歴はありません。</div>`;
        return;
      }
      listBox.innerHTML = changes
        .slice(0, 8)
        .map((c) => {
          const btnsHtml =
            c.status === "pending"
              ? `<button class="aisb-ctrl-pol-dec" data-id="${esc(c.id)}" data-dec="approve" type="button" style="font-size:10px;padding:2px 6px">✅ 承認</button>
                 <button class="aisb-ctrl-pol-dec" data-id="${esc(c.id)}" data-dec="reject" type="button" style="font-size:10px;padding:2px 6px">✖ 却下</button>`
              : "";
          return `<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:4px;padding:5px 6px;margin-top:4px">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:4px">
              <div><code>${esc(c.peer)}.${esc(c.field)}</code> → <b>${esc(JSON.stringify(c.new_value))}</b> <span class="aisb-badge">${esc(c.status)}</span></div>
              <div style="display:flex;gap:4px">${btnsHtml}</div>
            </div>
            <div style="font-size:10px;color:#64748b">申請者: ${esc(c.proposed_by || "")}${c.decided_by ? ` · 承認者: ${esc(c.decided_by)}` : ""}</div>
          </div>`;
        })
        .join("");
      listBox.querySelectorAll(".aisb-ctrl-pol-dec").forEach((b) =>
        b.addEventListener("click", async () => {
          const msg = $("#aisb-ctrl-pol-msg");
          const res2 = await fetch(`${ctx.API_BASE}/api/a2a/demo/policy/changes/${encodeURIComponent(b.dataset.id)}/decide`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ actor: actorSel.value, decision: b.dataset.dec }),
          });
          const d2 = await res2.json().catch(() => ({}));
          if (!res2.ok) {
            const errMsg = d2.detail || ("HTTP " + res2.status);
            msg.innerHTML = `<div style="color:#b91c1c;font-size:10.5px">拒否: ${esc(errMsg)}</div>`;
          } else {
            msg.innerHTML = `<div style="color:#0a7d34;font-size:10.5px">更新しました (${esc(b.dataset.dec)})</div>`;
            await loadPolicy();
          }
        }),
      );
    } catch (e) {
      listBox.innerHTML = `<div style="color:#d03b3b">取得エラー: ${esc(e.message)}</div>`;
    }
  }

  async function loadMetrics() {
    const box = $("#aisb-ctrl-metrics");
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/metrics`);
      const m = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(m.detail || `HTTP ${res.status}`);
      const chain = m.audit_chain || {};
      const chainColor = chain.ok ? "#0a7d34" : "#b91c1c";
      const counts = m.counts || {};
      const countText = Object.entries(counts)
        .slice(0, 6)
        .map(([k, v]) => `${k}: ${v}`)
        .join(" · ");
      box.innerHTML = `<div style="padding:6px;border-radius:4px;background:#f8fafc;border:1px solid #e2e8f0">
        <div>監査ハッシュチェーン: <b style="color:${esc(chainColor)}">${chain.ok ? "✔ 改ざんなし (OK)" : "⚠ 不整合検出"}</b>（検証済 <b>${esc(String(chain.checked ?? 0))}</b> 件）</div>
        <div style="font-size:10.5px;color:#555;margin-top:3px">${esc(countText || "メトリクス集計中")}</div>
      </div>`;
    } catch (e) {
      box.innerHTML = `<div style="color:#d03b3b">取得エラー: ${esc(e.message)}</div>`;
    }
  }

  // Event bindings
  el.querySelectorAll(".aisb-a2a-subtab").forEach((b) =>
    b.addEventListener("click", () => switchSubtab(b.dataset.sub)),
  );
  $("#aisb-a2a-run").addEventListener("click", runA2A);
  $("#aisb-a2a-q").addEventListener("keydown", (e) => e.key === "Enter" && runA2A());
  el.querySelectorAll(".aisb-a2a-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const s = SCENARIOS[Number(btn.dataset.idx)];
      if (!s) return;
      $("#aisb-a2a-q").value = s.q;
      $("#aisb-a2a-synth").checked = !!s.synthesize;
      runA2A();
    });
  });

  $("#aisb-ctrl-refresh").addEventListener("click", () => loadControlPlane());
  $("#aisb-ctrl-pol-propose").addEventListener("click", async () => {
    const msg = $("#aisb-ctrl-pol-msg");
    const raw = $("#aisb-ctrl-pol-val").value.trim();
    let val = raw;
    if (raw === "true") val = true;
    else if (raw === "false") val = false;
    else if (/^\d+$/.test(raw)) val = Number(raw);
    else if (raw.includes(",")) val = raw.split(",").map((s) => s.trim()).filter(Boolean);
    const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/policy/changes`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        actor: $("#aisb-ctrl-pol-actor").value,
        peer: $("#aisb-ctrl-pol-peer").value,
        field: $("#aisb-ctrl-pol-field").value,
        value: val,
        reason: "demo governance change",
      }),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) {
      const errMsg = d.detail || ("HTTP " + res.status);
      msg.innerHTML = `<div style="color:#b91c1c;font-size:10.5px">申請エラー: ${esc(errMsg)}</div>`;
    } else {
      msg.innerHTML = `<div style="color:#1d4ed8;font-size:10.5px">申請を起票しました。別の承認者を選んで承認してください。</div>`;
      await loadPolicy();
    }
  });

  $("#aisb-gov-pub-on").addEventListener("click", () => togglePublish(true));
  $("#aisb-gov-pub-off").addEventListener("click", () => togglePublish(false));
  $("#aisb-gov-probe-self").addEventListener("click", () => runDiscover("self"));
  $("#aisb-gov-log-refresh").addEventListener("click", () => loadInboundLog());
  el.querySelectorAll(".aisb-gov-probe").forEach((b) =>
    b.addEventListener("click", () => runProbe(b.dataset.peer)),
  );
  el.querySelectorAll(".aisb-gov-auth").forEach((b) =>
    b.addEventListener("click", () => runVerifyAuth(b.dataset.mode)),
  );
  $("#aisb-gov-refresh").addEventListener("click", () => loadGovernance());
  $("#aisb-gov-reset").addEventListener("click", async () => {
    await fetch(`${ctx.API_BASE}/api/a2a/demo/reset`, { method: "POST" });
    $("#aisb-gov-disc-out").innerHTML = "";
    $("#aisb-gov-auth-out").innerHTML = "";
    await loadGovernance();
  });

  // ---- デモの流れ ----
  let storyIdx = 0;
  const scrollTo = (sel) => {
    const t = $(sel);
    if (t && t.scrollIntoView) t.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };
  function renderStory() {
    const st = STORY[storyIdx];
    $("#aisb-story-dots").innerHTML = STORY.map(
      (_, i) =>
        `<button type="button" class="aisb-story-dot" data-i="${esc(String(i))}" title="${esc(STORY[i].title)}" style="width:18px;height:18px;padding:0;border-radius:50%;font-size:10px;line-height:16px;border:1px solid #6366f1;background:${i === storyIdx ? "#4338ca" : i < storyIdx ? "#c7d2fe" : "#fff"};color:${i === storyIdx ? "#fff" : "#4338ca"}">${esc(String(i + 1))}</button>`,
    ).join("");
    el.querySelectorAll(".aisb-story-dot").forEach((b) =>
      b.addEventListener("click", () => {
        storyIdx = Number(b.dataset.i);
        renderStory();
      }),
    );
    $("#aisb-story-title").textContent = st.title;
    $("#aisb-story-what").textContent = st.what;
    $("#aisb-story-say").textContent = `伝えること：${st.say}`;
    $("#aisb-story-run").textContent = st.run;
    $("#aisb-story-prev").disabled = storyIdx === 0;
    $("#aisb-story-next").disabled = storyIdx === STORY.length - 1;
    const links = $("#aisb-story-links");
    links.style.display = st.links ? "flex" : "none";
    links.innerHTML = st.links
      ? ["crm", "logistics"]
          .map((n) => `<a href="${esc(PEER_PAGE[n] || "/")}" target="_blank" rel="noopener" style="font-size:11px;font-weight:700;color:#1d4ed8">↗ ${esc(peerLabel(n))} の画面を開いて承認</a>`)
          .join("")
      : "";
  }
  async function runStoryStep() {
    const btn = $("#aisb-story-run");
    btn.disabled = true;
    try {
      if (storyIdx === 0) {
        switchSubtab("ask");
        $("#aisb-a2a-q").value = SCENARIOS[0].q;
        $("#aisb-a2a-synth").checked = true;
        scrollTo("#aisb-a2a-results");
        await runA2A();
      } else if (storyIdx === 1) {
        switchSubtab("gov");
        scrollTo("#aisb-gov-probe-out");
        await runProbe((PROBES[0] && PROBES[0].peer) || "crm");
        scrollTo("#aisb-gov-probe-out");
      } else if (storyIdx === 2) {
        switchSubtab("ctrl");
        scrollTo("#aisb-ctrl-pb-out");
        await runPlaybook(CFG.story_playbook || "delay_recovery");
        scrollTo("#aisb-ctrl-pb-out");
      } else if (storyIdx === 3) {
        switchSubtab("ctrl");
        await loadApprovals();
        scrollTo("#aisb-ctrl-outbound");
      } else {
        switchSubtab("ctrl");
        await loadMetrics();
        scrollTo("#aisb-ctrl-metrics");
      }
    } finally {
      btn.disabled = false;
    }
  }
  if (STORY_ON) {
    $("#aisb-story-prev").addEventListener("click", () => {
      storyIdx = Math.max(0, storyIdx - 1);
      renderStory();
    });
    $("#aisb-story-next").addEventListener("click", () => {
      storyIdx = Math.min(STORY.length - 1, storyIdx + 1);
      renderStory();
    });
    $("#aisb-story-run").addEventListener("click", runStoryStep);
    renderStory();
  }

  switchSubtab("ask");
};
