// modules/bootstrap.js — 埋め込み版エントリーポイント
// chrome-extension/modules/bootstrap.js の移植版。差分:
//   - chrome.runtime?.id ガード(拡張コンテキスト無効化検知)は該当コンテキストが
//     存在しないため無い
//   - chrome.runtime.onMessage (popupからの開閉指示の中継)は該当popupが存在しない
//     ため無い
//   - persistWidthはlocalStorageへの同期書き込み(configBase.saveJSON)
//
// この機能自体のON/OFFは aisb_embed/middleware.py が担当する(無効時はこの
// ファイル自体が読み込まれない)。読み込まれた時点で常に描画してよい。
(async function () {
  // profile.json client.nav_links: 旧システムのナビゲーションに外付けページへのリンクを足す
  // (旧システムのテンプレートには AI へのリンクを置かない)。[{selector, label, href}]
  for (const link of (window.AISB_PROFILE_CLIENT || {}).nav_links || []) {
    const nav = document.querySelector(link.selector);
    if (!nav || !link.href || !link.label) continue;
    const a = document.createElement("a");
    a.className = "aisb-nav-link";
    a.href = (window.AISB_BASE_PATH || "") + link.href;
    a.textContent = link.label;
    nav.prepend(a);
  }

  const loaded = await window.AISB.configBase.loadContext();
  const { profile, sidebarOpen, API_BASE, LEGACY_ORIGIN } = loaded;

  const client = window.AISB.apiBase.createClient(API_BASE, LEGACY_ORIGIN, window.AISB.domBase.escapeHtml);

  function persistWidth(px) {
    const latest = window.AISB.configBase.loadJSON(window.AISB.configBase.STORAGE_KEY_PROFILE, profile);
    const merged = { ...latest, sidebarWidthPx: px };
    window.AISB.configBase.saveJSON(window.AISB.configBase.STORAGE_KEY_PROFILE, merged);
  }

  const ctx = {
    API_BASE,
    LEGACY_ORIGIN,
    escapeHtml: window.AISB.domBase.escapeHtml,
    renderChart: window.AISB.domBase.renderChart,
    renderStatusDistributionChart: window.AISB.domBase.renderStatusDistributionChart,
    LEGACY_ENTITIES: window.AISB.configBase.LEGACY_ENTITIES,
    INSTANCE: window.AISB.configBase.INSTANCE,
    BRIDGE_SAMPLE_QUERIES: window.AISB.configBase.BRIDGE_SAMPLE_QUERIES || null,
    detectLegacyContext: () => window.AISB.domBase.detectLegacyContext(window.AISB.configBase.LEGACY_ENTITIES),
    runInsight: client.runInsight,
    postJson: client.postJson,
    persistWidth,
  };

  // shared/demo-scenario-engine.js が「▶ 自動デモを見る」でパネルを開閉・操作するために
  // shellハンドル(host/shadow/root/showPanel)をグローバルに保持しておく。shadowは
  // mode:"closed"だが、closedが制限するのは外部コードが`host.shadowRoot`から新規に
  // 参照を取得することだけなので、ここで保持した参照経由の操作は問題なく行える。
  window.AISB.shell = window.AISB.uiBase.initShell({
    profile,
    sidebarOpen,
    panels: window.AISB.panels,
    ctx,
  });
})();
