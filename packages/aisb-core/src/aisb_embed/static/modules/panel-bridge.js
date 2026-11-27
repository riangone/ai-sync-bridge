// modules/panel-bridge.js — 権限付き検索・差分同期・監査ログ(/api/bridge のデモUI)
//
// 見せたいこと(業種非依存):
//   1. 同じ質問でも、呼び出し主体(テナント/ロール/部署)ごとに返る文書が違う(ACL)
//   2. 差分同期: 2回目以降は変更分だけを再ベクトル化する(unchanged が大半になる)
//   3. 全検索・全同期がハッシュチェーン付き監査ログに残り、改ざん検証できる
//   4. AI回答(RAG)も同じ権限の範囲内でしか答えない(/api/bridge/ask)。根拠文書と監査IDを表示
//   5. A2A 連携(/api/a2a/demo/*): 別システムの Agent へ同じ質問を委譲し、相手の権限で答えた結論だけを
//      並べる。委譲できるかは導入先の方針(peers[].allowed_roles)で決まり、ロールごとに結果が変わる
//
// 主体の切り替えはサーバー側で行う(/api/bridge/demo/*)。ブラウザに API キーは置かない。
// 主体の一覧は導入先 bridge.yaml の demo.personas から取得する。
// ロールを選んで入る導入先(window.AISB_DEMO_ROLE あり)では、現在のロールでの検索を主操作にし、
// 全主体の比較は別ボタンとして残す。ロールなしの導入先では従来どおり比較だけを出す。
window.AISB = window.AISB || {};
window.AISB.panels = window.AISB.panels || {};

window.AISB.panels.bridge = function renderBridgePanel(el, ctx) {
  const esc = ctx.escapeHtml;
  const SAMPLE_QUERIES = window.AISB.configBase.BRIDGE_SAMPLE_QUERIES || ctx.BRIDGE_SAMPLE_QUERIES || ["経理部の従業員を教えて", "経理部 課長", "営業部 出荷", "未払い 請求"];
  const ME = window.AISB_DEMO_ROLE || null;
  const AUDIT_NOTE = "すべての検索は監査ログに記録されます(公開デモのため、入力内容そのものは保存しません)。";

  const roleSummaryHtml = ME
    ? `<span class="aisb-badge aisb-bridge-role-badge">${esc(ME.label)}${ME.note ? ` (${esc(ME.note)})` : ""}</span><span class="aisb-bridge-acl-note">このロールで許可された行のみ検索されます</span>`
    : `<span class="aisb-badge aisb-bridge-role-badge">権限比較モード</span><span class="aisb-bridge-acl-note">各ロールで許可された行のみ検索されます</span>`;

  const actionBtnsHtml = ME
    ? `<button id="aisb-bridge-self-run">検索</button>
       <button id="aisb-bridge-self-ask" title="現在のロールの権限でAIに回答させる">AI回答</button>
       <button id="aisb-bridge-a2a" style="display:none" title="連携先システムの Agent にも A2A で問い合わせる">A2A連携回答</button>`
    : `<button id="aisb-bridge-run">比較検索</button>
       <button id="aisb-bridge-ask" title="同じ質問を各利用者の権限でAIに回答させる">AI回答を比較</button>`;

  const compareRowHtml = ME
    ? `<div style="font-size:11px;color:#666;margin:4px 0">
         権限比較:
         <button id="aisb-bridge-run">比較検索</button>
         <button id="aisb-bridge-ask" title="同じ質問を各利用者の権限でAIに回答させる">AI回答を比較</button>
         (AI回答の比較は利用者の人数分の回数を消費します)
       </div>`
    : "";

  const chipsHtml = SAMPLE_QUERIES
    .map((q) => `<button type="button" class="aisb-chip aisb-bridge-chip" data-q="${esc(q)}">${esc(q)}</button>`)
    .join("");

  el.innerHTML = `
    <div id="aisb-bridge-summary" class="aisb-card aisb-bridge-summary">
      <div class="aisb-bridge-summary-head">
        <span class="aisb-bridge-summary-title">🔒 Bridge 接続サマリー</span>
        <span id="aisb-bridge-index-meta" class="aisb-bridge-meta">データ状態を確認中...</span>
      </div>
      <div class="aisb-bridge-acl-row">${roleSummaryHtml}</div>
      <div class="aisb-bridge-audit-note">${AUDIT_NOTE}</div>
    </div>
    <div id="aisb-search-row">
      <input id="aisb-bridge-q" type="text" value="" placeholder="例: ${esc(SAMPLE_QUERIES[0] || "経理部 課長")}" />
      ${actionBtnsHtml}
    </div>
    ${compareRowHtml}
    <div id="aisb-bridge-chips-box" class="aisb-bridge-chips-box">
      <div class="aisb-bridge-chips-label">試せる検索例（クリックで入力して検索）:</div>
      <div class="aisb-chip-row aisb-bridge-chips-row">${chipsHtml}</div>
    </div>
    <div id="aisb-bridge-results">
      <div class="aisb-bridge-empty-hint">上の検索欄にキーワードを入力するか、検索例チップをクリックして権限フィルタ付き検索を実行できます。</div>
    </div>
    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:10px">
      <button id="aisb-bridge-sync">差分同期を実行</button>
      <button id="aisb-bridge-audit">監査ログ</button>
      <button id="aisb-bridge-verify">改ざん検証</button>
    </div>
    <div id="aisb-bridge-ops" style="margin-top:8px"></div>
  `;
  const $ = (s) => el.querySelector(s);

  async function call(method, path, body) {
    const res = await fetch(`${ctx.API_BASE}/api/bridge/demo${path}`, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(`${res.status} ${data.detail || ""}`.trim());
    return data;
  }

  const personasReady = call("GET", "/personas").then((d) => d.personas);
  const selfOnly = (all) => all.filter((p) => p.id === ME.id);

  // Bridge 接続サマリーのデータソース数・同期件数を非阻塞で更新
  const indexMetaEl = $("#aisb-bridge-index-meta");
  const apiBaseClean = String(ctx.API_BASE || "").replace(/\/+$/, "");
  const statusPromise = ctx.getBridgeStatus
    ? ctx.getBridgeStatus()
    : fetch(`${apiBaseClean}/api/bridge/status`)
        .then((r) => (r.ok ? r.json().then((d) => ({ state: "online", bridge: d })) : { state: "online", bridge: null }))
        .catch(() => ({ state: "offline", bridge: null }));

  Promise.resolve(statusPromise).then((info) => {
    if (!indexMetaEl) return;
    const b = info && info.bridge;
    if (b) {
      const srcCount = Array.isArray(b.sources) ? b.sources.length : 0;
      const docCount = typeof b.indexed_docs === "number" ? b.indexed_docs : 0;
      indexMetaEl.textContent = `ソース ${srcCount}件 · 同期済 ${docCount.toLocaleString()}件`;
      return;
    }
    personasReady
      .then((all) => {
        indexMetaEl.textContent = `接続中 · 検証可能ロール ${Array.isArray(all) ? all.length : 0}件`;
      })
      .catch(() => {
        indexMetaEl.textContent = info && info.state === "online" ? "オンライン" : "オフライン";
      });
  });

  function refLabel(r) {
    return `<span class="aisb-badge">${esc(r.entity)}</span> ${esc(r.title || r.pk)}`;
  }

  // 比較検索とAI回答比較は同じ結果欄を使うため、共通の世代番号で「後から始めた方」だけを描画する
  let resultsSeq = 0;

  async function compare(pick) {
    const qInput = $("#aisb-bridge-q");
    const q = qInput.value.trim();
    const out = $("#aisb-bridge-results");
    if (!q) {
      qInput.focus();
      return;
    }
    const seq = ++resultsSeq;
    out.textContent = "検索中...";
    let PRINCIPALS;
    try {
      PRINCIPALS = await personasReady;
    } catch (e) {
      out.textContent = `エラー: ${e.message}`;
      return;
    }
    if (pick) PRINCIPALS = pick(PRINCIPALS);
    const settled = await Promise.allSettled(PRINCIPALS.map((p) => call("POST", "/search", { persona: p.id, query: q })));
    if (seq !== resultsSeq) return;
    out.innerHTML = settled
      .map((s, i) => {
        const p = PRINCIPALS[i];
        const head = `<b>${esc(p.label)}</b> <span style="color:#888">(${esc(p.note)})</span>`;
        if (s.status === "rejected") return `<div class="aisb-card">${head}<br><span style="color:#d03b3b">${esc(String(s.reason.message || s.reason))}</span></div>`;
        const d = s.value;
        const items = d.results.length
          ? d.results.map((r) => `<li>${refLabel(r)}</li>`).join("")
          : `<li style="color:#888">閲覧できる範囲に該当なし</li>`;
        return `<div class="aisb-card">${head}
          <div style="font-size:11px;color:#666">表示 ${d.results.length} 件 / 権限で除外 ${window.AISB.domBase.escapeHtml(d.acl_filtered)} 件 · ${esc(d.strategy)} · 監査ID ${esc(String(d.audit_id).slice(0, 8))}</div>
          <ul style="margin:4px 0 0 16px;padding:0">${items}</ul></div>`;
      })
      .join("");
  }

  // AI回答の比較: LLM 呼び出しは数秒〜数十秒かかるため、返ってきた主体から順に描画する
  async function askCompare(pick) {
    const qInput = $("#aisb-bridge-q");
    const q = qInput.value.trim();
    const out = $("#aisb-bridge-results");
    if (!q) {
      qInput.focus();
      return;
    }
    const seq = ++resultsSeq;
    let PRINCIPALS;
    try {
      PRINCIPALS = await personasReady;
    } catch (e) {
      out.textContent = `エラー: ${e.message}`;
      return;
    }
    if (seq !== resultsSeq) return;
    if (pick) PRINCIPALS = pick(PRINCIPALS);
    out.innerHTML = PRINCIPALS.map(
      (p, i) => `<div class="aisb-card" id="aisb-ask-${i}"><b>${esc(p.label)}</b> <span style="color:#888">(${esc(p.note)})</span>
        <div style="color:#888;font-size:12px">AIが回答を作成中...</div></div>`,
    ).join("");
    PRINCIPALS.forEach(async (p, i) => {
      let html;
      try {
        const d = await call("POST", "/ask", { persona: p.id, question: q });
        const cites = d.citations.length
          ? d.citations.map((c) => `<li>[${window.AISB.domBase.escapeHtml(c.n)}] ${refLabel(c)}</li>`).join("")
          : `<li style="color:#888">${d.llm_called ? "根拠文書の引用なし" : "閲覧できる範囲に関係する文書がないため AI は呼び出していません"}</li>`;
        html = `<div style="white-space:pre-wrap;font-size:12px;margin:4px 0">${esc(d.answer)}</div>
          <div style="font-size:11px;color:#666">根拠(閲覧可能な文書のみ): 渡した ${window.AISB.domBase.escapeHtml(d.context_count)} 件 / 権限で除外 ${window.AISB.domBase.escapeHtml(d.acl_filtered)} 件 · 監査ID ${esc(String(d.audit_id).slice(0, 8))}</div>
          <ul style="margin:2px 0 0 16px;padding:0;font-size:11px">${cites}</ul>`;
      } catch (e) {
        html = `<span style="color:#d03b3b">${esc(e.message)}</span>`;
      }
      if (seq !== resultsSeq) return; // 新しい比較が始まっていれば古い結果は捨てる
      const card = $(`#aisb-ask-${i}`);
      if (card) card.innerHTML = `<b>${esc(p.label)}</b> <span style="color:#888">(${esc(p.note)})</span>${html}`;
    });
  }

  async function sync() {
    const out = $("#aisb-bridge-ops");
    out.textContent = "同期中...";
    try {
      const d = await call("POST", "/sync");
      const rows = d.entities
        .map((e) => `<tr><td>${esc(e.source)}</td><td>${esc(e.entity)}</td><td>${window.AISB.domBase.escapeHtml(e.source_unchanged ? '<span title="ファイル/ソースのハッシュが前回と同一のため読み込み自体を省略">未変更</span>' : esc(e.fetched))}</td><td><b>${window.AISB.domBase.escapeHtml(e.upserted)}</b></td><td>${window.AISB.domBase.escapeHtml(e.unchanged)}</td><td>${window.AISB.domBase.escapeHtml(e.deleted)}</td><td style="color:#d03b3b">${e.failed ? "失敗" : ""}</td></tr>`)
        .join("");
      out.innerHTML = `<div class="aisb-card">
        <b>差分同期</b> ${d.cached ? "(直前の結果を表示)" : `${window.AISB.domBase.escapeHtml(d.elapsed_ms)}ms`} — 再ベクトル化 ${window.AISB.domBase.escapeHtml(d.upserted)} 件 / 変更なし ${window.AISB.domBase.escapeHtml(d.unchanged)} 件 / 削除 ${window.AISB.domBase.escapeHtml(d.deleted)} 件
        <table style="width:100%;font-size:11px;margin-top:4px;border-collapse:collapse">
          <tr style="color:#666"><th align=left>接続元</th><th align=left>対象</th><th>取得</th><th>更新</th><th>不変</th><th>削除</th><th></th></tr>${rows}
        </table></div>`;
    } catch (e) {
      out.textContent = `エラー: ${e.message}`;
    }
  }

  function auditSummary(it) {
    const c = it.counts || {};
    if (it.kind === "retrieval") return `検索 → ${c.returned} 件返却 / ${c.acl_filtered} 件除外`;
    if (it.kind === "rag.answer") return `AI回答 → 根拠 ${c.context} 件 / 引用 ${c.cited} 件${c.llm_called ? "" : "(AI未呼出)"}`;
    if (it.kind === "sync.run") return `更新 ${c.upserted} / 不変 ${c.unchanged} / 削除 ${c.deleted}`;
    return esc([it.source, it.entity, it.ref].filter(Boolean).join("/"));
  }

  async function audit() {
    const out = $("#aisb-bridge-ops");
    out.textContent = "読み込み中...";
    try {
      const d = await call("GET", "/audit");
      out.innerHTML = `<div class="aisb-card"><b>監査ログ(新しい順)</b>${d.items
        .map((it) => `<div style="font-size:11px;border-top:1px solid #eee;padding:3px 0">
            #${window.AISB.domBase.escapeHtml(it.seq)} ${new Date(it.ts * 1000).toLocaleTimeString("ja-JP")} <span class="aisb-badge">${esc(it.kind)}</span>
            ${esc(it.actor || "")} — ${auditSummary(it)}
            <span style="color:#aaa;font-family:monospace">${esc(it.hash.slice(0, 10))}</span></div>`)
        .join("")}</div>`;
    } catch (e) {
      out.textContent = `エラー: ${e.message}`;
    }
  }

  async function verify() {
    const out = $("#aisb-bridge-ops");
    try {
      const d = await call("GET", "/audit/verify");
      out.innerHTML = d.ok
        ? `<div class="aisb-card" style="color:#0ca30c">✔ ハッシュチェーン整合: ${window.AISB.domBase.escapeHtml(d.checked)} 件を検証(先頭 ${esc(String(d.head).slice(0, 10))})</div>`
        : `<div class="aisb-card" style="color:#d03b3b">✘ 改ざん/欠落を検出: ${esc(JSON.stringify(d))}</div>`;
    } catch (e) {
      out.textContent = `エラー: ${e.message}`;
    }
  }

  // A2A 連携: 自システムの回答と、連携先 Agent が自分の権限で答えた結論を並べる
  let a2aPeers = [];
  async function a2aAsk() {
    const q = $("#aisb-bridge-q").value.trim();
    const out = $("#aisb-bridge-results");
    if (!q) return;
    const seq = ++resultsSeq;
    out.innerHTML = `<div class="aisb-card"><b>A2A連携回答</b><div style="color:#888;font-size:12px">自システムと連携先(${esc(a2aPeers.map((p) => p.name.toUpperCase()).join(", "))})に問い合わせ中...</div></div>`;
    let html;
    try {
      const res = await fetch(`${ctx.API_BASE}/api/a2a/demo/federated-ask`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona: ME.id, question: q }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(`${res.status} ${d.detail || ""}`.trim());
      const loc = d.local || {};
      const cites = (loc.citations || []).map((c) => `<li>[${esc(String(c.n))}] ${refLabel(c)}</li>`).join("");
      html = `<div class="aisb-card"><b>${esc(d.agent || "自システム")}</b> <span style="color:#888">(${esc(ME.label)}の権限)</span>
          <div style="white-space:pre-wrap;font-size:12px;margin:4px 0">${esc(loc.answer || "(回答なし)")}</div>
          <div style="font-size:11px;color:#666">権限で除外 ${esc(String(loc.acl_filtered ?? 0))} 件 · 監査ID ${esc(String(loc.audit_id || "").slice(0, 8))}</div>
          ${cites ? `<ul style="margin:2px 0 0 16px;padding:0;font-size:11px">${cites}</ul>` : ""}</div>`;
      html += (d.peers || []).map((p) => {
        const nameHtml = `${esc(p.peer.toUpperCase())} Agent <span class="aisb-badge">A2A</span>`;
        if (p.status === "forbidden") {
          return `<div class="aisb-card">${nameHtml}<div style="font-size:12px;color:#888;margin-top:4px">${esc(ME.label)}のロールは ${esc(p.peer.toUpperCase())} への委譲が許可されていないため、問い合わせていません(委譲の方針: 導入先の bridge.yaml)。</div></div>`;
        }
        const ok = p.status === "completed";
        return `<div class="aisb-card">${nameHtml} <span style="font-size:11px;color:${ok ? "#0ca30c" : "#d03b3b"}">${esc(p.status)}</span>
          <div style="white-space:pre-wrap;font-size:12px;margin:4px 0">${esc(p.answer || p.error || "(応答なし)")}</div>
          ${ok ? `<div style="font-size:11px;color:#666">相手側で権限により除外 ${esc(String(p.acl_filtered ?? 0))} 件 · 相手側の監査ID ${esc(String(p.audit_id || "").slice(0, 8))}(相手の DB には触れず、結論だけを受け取っています)</div>` : ""}</div>`;
      }).join("");
    } catch (e) {
      html = `<div class="aisb-card"><span style="color:#d03b3b">${esc(e.message)}</span></div>`;
    }
    if (seq !== resultsSeq) return;
    out.innerHTML = html;
  }
  if (ME) {
    fetch(`${ctx.API_BASE}/api/a2a/demo/peers?persona=${encodeURIComponent(ME.id)}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (!d || !d.enabled || !d.peers || !d.peers.length) return;
        a2aPeers = d.peers;
        // 委譲できないロールでもボタンは出し、「方針で委譲しない」結果そのものを見せる
        $("#aisb-bridge-a2a").style.display = "";
        $("#aisb-bridge-a2a").addEventListener("click", a2aAsk);
      })
      .catch(() => {});
  }

  const primarySearch = () => compare(ME ? selfOnly : null);
  $("#aisb-bridge-run").addEventListener("click", () => compare());
  $("#aisb-bridge-ask").addEventListener("click", () => askCompare());
  if (ME) {
    $("#aisb-bridge-self-run").addEventListener("click", primarySearch);
    $("#aisb-bridge-self-ask").addEventListener("click", () => askCompare(selfOnly));
  }
  el.querySelectorAll(".aisb-bridge-chip").forEach((b) =>
    b.addEventListener("click", () => {
      $("#aisb-bridge-q").value = b.dataset.q;
      primarySearch();
    }),
  );
  $("#aisb-bridge-q").addEventListener("keydown", (e) => e.key === "Enter" && primarySearch());
  $("#aisb-bridge-sync").addEventListener("click", sync);
  $("#aisb-bridge-audit").addEventListener("click", audit);
  $("#aisb-bridge-verify").addEventListener("click", verify);
};
