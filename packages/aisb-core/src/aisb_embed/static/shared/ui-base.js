// shared/ui-base.js — 埋め込み版
// chrome-extension/shared/ui-base.js の移植版。差分:
//   - CSSはインライン<style>ではなく<link rel="stylesheet">で読み込む
//   - 幅/開閉状態の永続化は chrome.storage.local ではなく localStorage
//     (configBase.saveJSON経由、同期的)
//   - 開閉(トグル/閉じる)状態もページ遷移をまたいで保持する(拡張版にはなかったが、
//     localStorageが常に使える環境かつページ遷移型のレガシー画面と相性が良いため追加)
//   - chrome.runtime.onMessage 相当の配線は無い(該当popupが存在しないため)
window.AISB = window.AISB || {};

window.AISB.uiBase = (function () {
  const MIN_WIDTH = 300;
  const MAX_WIDTH_RATIO = 0.9;

  // 文言は導入先の profile.json(ai_notice)由来。HTML として解釈させない。
  function renderNotice(el, notice) {
    if (!notice || !notice.text) return;
    el.textContent = notice.text;
    if (notice.link_url && /^https?:\/\//.test(notice.link_url)) {
      const a = document.createElement("a");
      a.href = notice.link_url;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = notice.link_label || notice.link_url;
      el.append(" ", a);
    }
    el.hidden = false;
  }

  const PRIMARY_PRIORITY = ["chat", "bridge", "a2a", "nlsql"];
  const PRIMARY_MAX = 4;
  const TOOL_GROUPS = [
    { label: "分析・検索", ids: ["analytics", "recommend", "search", "websearch"] },
    { label: "在庫・調達", ids: ["inventory", "purchase"] },
    { label: "財務・アラート", ids: ["profit", "arap", "alerts"] },
    { label: "入力・業務支援", ids: ["ocr", "assistant", "convinput", "legacy", "customers", "workflows", "notifications", "admin"] },
  ];

  function partitionPanels(panelDefs) {
    if (panelDefs.length <= 5) {
      return { useDrawer: false, primaryPanels: panelDefs, extraPanels: [] };
    }
    const byId = Object.fromEntries(panelDefs.map((p) => [p.id, p]));
    const primaryPanels = PRIMARY_PRIORITY.map((id) => byId[id]).filter(Boolean);
    if (primaryPanels.length < PRIMARY_MAX) {
      const picked = new Set(primaryPanels.map((p) => p.id));
      for (const p of panelDefs) {
        if (primaryPanels.length >= PRIMARY_MAX) break;
        if (!picked.has(p.id)) {
          primaryPanels.push(p);
          picked.add(p.id);
        }
      }
    }
    const primaryIds = new Set(primaryPanels.map((p) => p.id));
    const extraPanels = panelDefs.filter((p) => !primaryIds.has(p.id));
    return { useDrawer: extraPanels.length > 0, primaryPanels, extraPanels };
  }

  function groupExtraPanels(extraPanels) {
    const byId = Object.fromEntries(extraPanels.map((p) => [p.id, p]));
    const assigned = new Set();
    const groups = TOOL_GROUPS.map((g) => {
      const items = g.ids.map((id) => byId[id]).filter(Boolean);
      items.forEach((p) => assigned.add(p.id));
      return { label: g.label, items };
    }).filter((g) => g.items.length > 0);
    const others = extraPanels.filter((p) => !assigned.has(p.id));
    if (others.length > 0) {
      groups.push({ label: "その他", items: others });
    }
    return groups;
  }

  function initShell({ profile, sidebarOpen, panels, ctx }) {
    const esc = window.AISB.domBase.escapeHtml;
    const host = document.createElement("div");
    host.id = "aisb-host";
    host.style.setProperty("--aisb-width", `${profile.sidebarWidthPx}px`);
    document.documentElement.appendChild(host);
    const shadow = host.attachShadow({ mode: "closed" });

    const linkEl = document.createElement("link");
    linkEl.rel = "stylesheet";
    linkEl.href = (window.AISB_BASE_PATH || "") + "/aisb-embed/static/sidebar.css?v=pre-a2a-2";
    shadow.appendChild(linkEl);

    const root = document.createElement("div");
    root.id = "aisb-root";
    root.className = sidebarOpen === false ? "aisb-collapsed" : "";
    shadow.appendChild(root);

    const panelDefs = (profile.panels || []).filter((p) => p.enabled);
    const { useDrawer, primaryPanels, extraPanels } = partitionPanels(panelDefs);
    const extraMap = Object.fromEntries(extraPanels.map((p) => [p.id, p]));

    const role = window.AISB_DEMO_ROLE;
    const isDropdownRole = Boolean(role && role.selectable && Array.isArray(role.personas) && role.personas.length > 1);
    const instanceBadge = String((ctx && ctx.INSTANCE) || "erp").toUpperCase();
    const apiBaseClean = String((ctx && ctx.API_BASE) || "").replace(/\/+$/, "");
    let onboardingUrl = `${apiBaseClean}/onboarding`;
    const customOnboarding = window.AISB_PROFILE_CLIENT && window.AISB_PROFILE_CLIENT.onboarding_url;
    if (customOnboarding && /^(https?:\/\/|\/)/.test(customOnboarding)) {
      onboardingUrl = customOnboarding;
    } else {
      try {
        const parsedApi = new URL(apiBaseClean, window.location.origin);
        if (parsedApi.origin === window.location.origin && parsedApi.pathname && parsedApi.pathname !== "/") {
          // 同一オリジンのサブパス中継 (例: /crm-ai, /logistics-ai) ではルート /onboarding を使う
          onboardingUrl = `${window.location.origin}/onboarding`;
        }
      } catch (e) {
        // 相対/不正URLはそのままフォールバック
      }
    }

    const roleBadgeHtml = role && !isDropdownRole
      ? `<span class="aisb-status-role" title="現在の権限ロールでアクセス可能なデータのみ表示されます">権限: ${esc(role.label || role.id)}</span>`
      : "";

    const statusBarHtml = `
      <div id="aisb-status-bar">
        <div class="aisb-status-left">
          <span id="aisb-status-dot" class="aisb-status-dot aisb-status-dot--checking" title="接続確認中..."></span>
          <span class="aisb-status-instance">${esc(instanceBadge)}</span>
          <span id="aisb-status-summary" class="aisb-status-summary">接続確認中...</span>
        </div>
        <div class="aisb-status-right">
          ${roleBadgeHtml}
          <a id="aisb-onboarding-link" class="aisb-status-settings" href="${esc(onboardingUrl)}" target="_blank" rel="noopener" title="Bridge 接続設定ウィザード (Onboarding) を開く">⚙ 接続設定</a>
        </div>
      </div>
    `;

    const primaryTabsHtml = primaryPanels
      .map((p, i) => `<button type="button" class="aisb-tab${i === 0 ? " active" : ""}" data-panel="${esc(p.id)}">${esc(p.label)}</button>`)
      .join("");

    const toolsBtnHtml = useDrawer
      ? `<button type="button" id="aisb-tools-btn" class="aisb-tools-btn" aria-expanded="false" aria-controls="aisb-tools-drawer" title="その他の業務ツールを開く"><span class="aisb-tools-btn-label">業務ツール (${extraPanels.length})</span><span class="aisb-tools-caret" aria-hidden="true">▾</span></button>`
      : "";

    let drawerHtml = "";
    if (useDrawer) {
      const groupsHtml = groupExtraPanels(extraPanels)
        .map((g) => {
          const itemsHtml = g.items
            .map((p) => `<button type="button" class="aisb-tab aisb-drawer-tab" data-panel="${esc(p.id)}">${esc(p.label)}</button>`)
            .join("");
          return `<div class="aisb-tools-group"><div class="aisb-tools-group-title">${esc(g.label)}</div><div class="aisb-tools-group-grid">${itemsHtml}</div></div>`;
        })
        .join("");
      drawerHtml = `<div id="aisb-tools-drawer" class="aisb-tools-drawer" aria-hidden="true">${groupsHtml}</div>`;
    }

    root.innerHTML = `
      <div id="aisb-toggle" title="AI-Sync Bridge">🤖</div>
      <div id="aisb-panel">
        <div id="aisb-resize-handle" title="ドラッグして幅を調整"></div>
        <div id="aisb-header">
          <span>AI-Sync Bridge</span>
          <div id="aisb-header-btns">
            <button id="aisb-minimize" title="最小化">–</button>
            <button id="aisb-maximize" title="最大化/元に戻す">⛶</button>
            <button id="aisb-close" title="閉じる">×</button>
          </div>
        </div>
        ${statusBarHtml}
        <div id="aisb-tabs">
          ${primaryTabsHtml}
          ${toolsBtnHtml}
        </div>
        ${drawerHtml}
        <div id="aisb-notice" hidden></div>
        <div id="aisb-persona" hidden></div>
        <div id="aisb-body"></div>
      </div>
    `;

    renderNotice(root.querySelector("#aisb-notice"), window.AISB_AI_NOTICE);

    // ---- FDE リアルタイム接続状態チェック (非阻塞・サイレントフォールバック) ----
    const statusDotEl = root.querySelector("#aisb-status-dot");
    const statusSummaryEl = root.querySelector("#aisb-status-summary");

    async function fetchBridgeStatus() {
      try {
        const res = await fetch(`${apiBaseClean}/api/bridge/status`);
        if (res.ok) {
          const data = await res.json().catch(() => null);
          if (data && typeof data === "object") {
            return { state: "online", bridge: data };
          }
        }
      } catch (e) {
        // Bridge 未構成または到達不可の場合は /api/health へフォールバック
      }
      try {
        const hRes = await fetch(`${apiBaseClean}/api/health`);
        if (hRes.ok) {
          return { state: "online", bridge: null };
        }
      } catch (e) {
        // サブパス公開ゲートウェイ (/crm-ai 等) では /api/health が非公開の場合がある
      }
      try {
        const dRes = await fetch(`${apiBaseClean}/api/bridge/demo/personas`);
        if (dRes.ok) {
          return { state: "online", bridge: null };
        }
      } catch (e) {
        // オフライン扱い
      }
      return { state: "offline", bridge: null };
    }

    const statusPromise = fetchBridgeStatus();
    if (ctx && !ctx.getBridgeStatus) {
      ctx.getBridgeStatus = () => statusPromise;
    }
    statusPromise.then(({ state, bridge }) => {
      if (!statusDotEl || !statusSummaryEl) return;
      statusDotEl.classList.remove("aisb-status-dot--checking", "aisb-status-dot--online", "aisb-status-dot--offline");
      if (state === "online") {
        statusDotEl.classList.add("aisb-status-dot--online");
        statusDotEl.title = "AI-Sync Bridge オンライン";
        if (bridge) {
          const srcCount = Array.isArray(bridge.sources) ? bridge.sources.length : null;
          const docCount = typeof bridge.indexed_docs === "number" ? bridge.indexed_docs : null;
          if (srcCount !== null && docCount !== null) {
            statusSummaryEl.textContent = `${srcCount}ソース · ${docCount.toLocaleString()}件同期`;
          } else if (docCount !== null) {
            statusSummaryEl.textContent = `${docCount.toLocaleString()}件インデックス済`;
          } else if (srcCount !== null) {
            statusSummaryEl.textContent = `${srcCount}ソース接続`;
          } else {
            statusSummaryEl.textContent = "オンライン";
          }
        } else {
          statusSummaryEl.textContent = "オンライン";
        }
      } else {
        statusDotEl.classList.add("aisb-status-dot--offline");
        statusDotEl.title = "APIサーバーに接続できません (オフライン / 縮退)";
        statusSummaryEl.textContent = "オフライン";
      }
    });

    const bodyEl = root.querySelector("#aisb-body");
    const tabButtons = [...root.querySelectorAll(".aisb-tab")];
    const toolsBtn = root.querySelector("#aisb-tools-btn");
    const toolsDrawer = root.querySelector("#aisb-tools-drawer");

    function setDrawerOpen(open) {
      if (!toolsDrawer || !toolsBtn) return;
      toolsDrawer.classList.toggle("aisb-tools-drawer--open", open);
      toolsDrawer.setAttribute("aria-hidden", open ? "false" : "true");
      toolsBtn.setAttribute("aria-expanded", open ? "true" : "false");
      toolsBtn.classList.toggle("open", open);
    }

    function syncToolsButton(activeId) {
      if (!toolsBtn) return;
      const activeExtra = extraMap[activeId];
      const labelEl = toolsBtn.querySelector(".aisb-tools-btn-label");
      if (activeExtra) {
        toolsBtn.classList.add("active");
        if (labelEl) labelEl.textContent = `業務ツール: ${activeExtra.label}`;
        toolsBtn.title = `選択中: ${activeExtra.label} (クリックして他の業務ツールを切替)`;
      } else {
        toolsBtn.classList.remove("active");
        if (labelEl) labelEl.textContent = `業務ツール (${extraPanels.length})`;
        toolsBtn.title = "その他の業務ツールを開く";
      }
    }

    if (toolsBtn && toolsDrawer) {
      toolsBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        setDrawerOpen(!toolsDrawer.classList.contains("aisb-tools-drawer--open"));
      });
      root.addEventListener("click", (e) => {
        if (!toolsDrawer.classList.contains("aisb-tools-drawer--open")) return;
        if (!toolsDrawer.contains(e.target) && !toolsBtn.contains(e.target)) {
          setDrawerOpen(false);
        }
      });
      root.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && toolsDrawer.classList.contains("aisb-tools-drawer--open")) {
          setDrawerOpen(false);
        }
      });
    }

    const panelEls = {};
    function showPanel(id) {
      tabButtons.forEach((b) => b.classList.toggle("active", b.dataset.panel === id));
      syncToolsButton(id);
      setDrawerOpen(false);
      Object.entries(panelEls).forEach(([pid, paneEl]) => {
        paneEl.style.display = pid === id ? "" : "none";
      });
      if (!panelEls[id]) {
        const paneEl = document.createElement("div");
        paneEl.className = "aisb-panel-pane";
        paneEl.dataset.panel = id;
        bodyEl.appendChild(paneEl);
        panelEls[id] = paneEl;
        const renderer = panels[id] || renderUnknownPanel;
        renderer(paneEl, ctx);
      }
    }
    tabButtons.forEach((b) => b.addEventListener("click", () => showPanel(b.dataset.panel)));
    if (panelDefs[0]) showPanel(panelDefs[0].id);

    // ---- 利用者ロールの切り替え(ロールの入口を持たない導入先のみ。config-base.js selectPersona) ----
    if (isDropdownRole) {
      const box = root.querySelector("#aisb-persona");
      box.innerHTML = `<label>利用者ロール:
          <select id="aisb-persona-select">${role.personas
            .map((p) => `<option value="${esc(p.id)}"${p.id === role.id ? " selected" : ""}>${esc(p.label)}${p.note ? `(${esc(p.note)})` : ""}</option>`)
            .join("")}</select></label>
        <span class="aisb-persona-hint">デモ用の切り替え(認証ではありません)。権限は AI 側で判定されます</span>`;
      box.hidden = false;
      box.querySelector("#aisb-persona-select").addEventListener("change", (e) => {
        if (!window.AISB.configBase.switchPersona(e.target.value)) return;
        // 各パネルは描画時にロールを読むので、描画済みのものを捨てて今のタブだけ描き直す
        const current = (tabButtons.find((b) => b.classList.contains("active")) || {}).dataset;
        Object.values(panelEls).forEach((paneEl) => paneEl.remove());
        Object.keys(panelEls).forEach((k) => delete panelEls[k]);
        if (current && current.panel) showPanel(current.panel);
      });
    }

    // ---- 幅リサイズ(ドラッグ) ----
    const resizeHandle = root.querySelector("#aisb-resize-handle");
    let resizing = false;
    let latestWidth = profile.sidebarWidthPx || 380;

    resizeHandle.addEventListener("mousedown", (e) => {
      if (root.classList.contains("aisb-maximized")) return;
      resizing = true;
      resizeHandle.classList.add("aisb-resizing");
      document.body.style.userSelect = "none";
      e.preventDefault();
    });
    window.addEventListener("mousemove", (e) => {
      if (!resizing) return;
      const maxWidth = Math.min(900, window.innerWidth * MAX_WIDTH_RATIO);
      const newWidth = Math.min(Math.max(window.innerWidth - e.clientX, MIN_WIDTH), maxWidth);
      latestWidth = newWidth;
      host.style.setProperty("--aisb-width", `${newWidth}px`);
    });
    window.addEventListener("mouseup", () => {
      if (!resizing) return;
      resizing = false;
      resizeHandle.classList.remove("aisb-resizing");
      document.body.style.userSelect = "";
      ctx.persistWidth(Math.round(latestWidth));
    });

    // ---- 最小化(ヘッダーのみに折りたたむ) / 最大化(広い固定幅) ----
    root.querySelector("#aisb-minimize").addEventListener("click", () => {
      root.classList.remove("aisb-maximized");
      root.classList.toggle("aisb-minimized");
    });
    root.querySelector("#aisb-maximize").addEventListener("click", () => {
      root.classList.remove("aisb-minimized");
      root.classList.toggle("aisb-maximized");
    });

    // ---- 通知タブに未読件数バッジを表示する ----
    const notifTab = tabButtons.find((b) => b.dataset.panel === "notifications");
    function refreshUnreadBadge() {
      if (!notifTab) return;
      fetch(`${ctx.API_BASE}/api/notifications/unread-count`)
        .then((r) => r.json())
        .then((data) => {
          const label = panelDefs.find((p) => p.id === "notifications")?.label || "通知";
          notifTab.textContent = data.unread_count > 0 ? `${label} (${data.unread_count})` : label;
        })
        .catch(() => {});
    }
    if (notifTab) {
      refreshUnreadBadge();
      setInterval(refreshUnreadBadge, 15000);
    }
    ctx.refreshUnreadBadge = refreshUnreadBadge;

    // 開閉状態はページ遷移をまたいで保持する(localStorageが常に使える環境かつ
    // ページ遷移型のレガシー画面と相性が良いため、拡張版にはない永続化を追加している)。
    root.querySelector("#aisb-toggle").addEventListener("click", () => {
      root.classList.toggle("aisb-collapsed");
      window.AISB.configBase.saveJSON(window.AISB.configBase.STORAGE_KEY_OPEN, !root.classList.contains("aisb-collapsed"));
    });
    root.querySelector("#aisb-close").addEventListener("click", () => {
      root.classList.add("aisb-collapsed");
      window.AISB.configBase.saveJSON(window.AISB.configBase.STORAGE_KEY_OPEN, false);
    });

    return { host, shadow, root, showPanel };
  }

  function renderUnknownPanel(el) {
    el.innerHTML = `<p>未対応パネルです。</p>`;
  }

  return { initShell };
})();
