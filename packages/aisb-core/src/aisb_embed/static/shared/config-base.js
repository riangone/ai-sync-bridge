// shared/config-base.js — 埋め込み版
// chrome-extension/shared/config-base.js の移植版。プロファイル/既定設定の読み込みと
// APIオリジン解決を担う。環境依存の差分は chrome.storage.local → localStorage のみ
// (詳細は modules/bootstrap.js 冒頭のコメント参照)。
window.AISB = window.AISB || {};

window.AISB.configBase = (function () {
  const STORAGE_KEY_PROFILE = "aisb_embed_activeProfile";
  const STORAGE_KEY_OPEN = "aisb_embed_sidebarOpen";

  function loadJSON(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      return raw === null ? fallback : JSON.parse(raw);
    } catch (e) {
      return fallback;
    }
  }
  function saveJSON(key, value) {
    try {
      localStorage.setItem(key, JSON.stringify(value));
    } catch (e) {
      // private mode 等でlocalStorageが使えない場合は無視(次回起動時に既定値へ戻るだけ)
    }
  }

  // 既定プロファイル。chrome-extension側の background.js DEFAULT_PROFILE /
  // shared/config-base.js と内容を揃える(新パネル追加時は3箇所とも更新すること)。
  const DEFAULT_PROFILE = {
    apiBaseUrl: "http://localhost:5011",
    sidebarWidthPx: 380,
    // AI関連機能に絞って表示する暫定措置(chrome-extension/shared/config-base.js と同じ
    // 理由・同じ内容。業務データ閲覧/顧客検索/通知/管理/ワークフローは単純なCRUD・
    // 一覧表示でAIを本質的には使わないため一時的にenabled:falseにしている)。
    panels: [
      { id: "chat", label: "AIチャット", enabled: true },
      // /api/bridge(権限付き検索・差分同期・監査)。bridge.yaml を持つ導入先でのみ有効化する
      { id: "bridge", label: "権限検索・監査", enabled: true },
      // /api/a2a/demo(システム間 A2A 連携デモ・Agent Card 発見と二重権限境界)
      { id: "a2a", label: "A2A連携", enabled: true },
      { id: "legacy", label: "業務データ", enabled: false },
      { id: "nlsql", label: "AI検索", enabled: true },
      { id: "customers", label: "顧客検索", enabled: false },
      { id: "ocr", label: "OCR取込", enabled: true },
      // 簡易ベクトルでは結果が検索語と無関係になるため非表示。検索の入口は bridge パネルに一本化した
      { id: "search", label: "セマンティック検索", enabled: false },
      { id: "analytics", label: "予測分析", enabled: true },
      { id: "workflows", label: "ワークフロー", enabled: false },
      { id: "notifications", label: "通知", enabled: false },
      // Phase2/4追加分。chrome-extension/shared/config-base.js と同じ基準・同じ内容
      // (新パネル追加時は3箇所とも更新すること)。2026-08-20: 同期時に暫定falseを
      // 引き継いでいたのを是正、AI異常検知/AI提案/AIリスク診断を持つ機能を有効化。
      { id: "inventory", label: "在庫管理", enabled: true },
      { id: "purchase", label: "発注管理", enabled: true },
      { id: "profit", label: "利益・粗利", enabled: true },
      { id: "arap", label: "売掛買掛", enabled: true },
      { id: "alerts", label: "アラート", enabled: true },
      { id: "recommend", label: "類似検索", enabled: true },
      { id: "websearch", label: "企業・物件検索", enabled: true },
      { id: "assistant", label: "AIアシスタント", enabled: true },
      { id: "convinput", label: "自然言語入力", enabled: true },
      { id: "admin", label: "管理", enabled: false },
    ],
  };

  // legacyOrigin (このページの実オリジン) から対応するAPIオリジンを引く。
  // chrome-extension版と同じ理由: サーバー機ではlocalhost想定でも、公開ドメイン経由で
  // 開いている場合はそちらを優先する。
  // 導入先 aisb_profile/profile.json の "client"(middleware.py が window.AISB_PROFILE_CLIENT で注入)。
  // ERP は client を持たないので、以下はすべて従来の既定値のまま。
  const CLIENT = window.AISB_PROFILE_CLIENT || {};

  // client.panels(表示するパネル id の並び)があれば、その順・その集合だけを有効にする
  if (Array.isArray(CLIENT.panels)) {
    const byId = Object.fromEntries(DEFAULT_PROFILE.panels.map((p) => [p.id, p]));
    const labels = CLIENT.panel_labels || {};
    DEFAULT_PROFILE.panels = [
      ...CLIENT.panels.filter((id) => byId[id]).map((id) => ({ ...byId[id], label: labels[id] || byId[id].label, enabled: true })),
      ...DEFAULT_PROFILE.panels.filter((p) => !CLIENT.panels.includes(p.id)).map((p) => ({ ...p, enabled: false })),
    ];
  }

  const ORIGIN_API_MAP = {
    "http://localhost:5010": "http://localhost:5011",
    "https://aisync.0101.click": "https://aisync-api.0101.click",
  };
  // "/" で始まる値は同一オリジンのパス(例: CRM は /crm-ai → Caddy が CRM の Bridge へ中継)
  Object.entries(CLIENT.api_base_map || {}).forEach(([origin, base]) => {
    ORIGIN_API_MAP[origin] = String(base).startsWith("/") ? origin + base : base;
  });

  // このコピーが属する業態("erp"|"dealer")。パネルJS(panel-web-search.js等)が
  // 共通コードのまま業態ごとに表示/機能を出し分けるための唯一の分岐点。
  // ai-api-server側のsettings.instance(AISB_INSTANCE環境変数)と対応関係にあるが、
  // こちらは埋め込み先のレガシー画面によって静的に決まるためハードコードでよい。
  const INSTANCE = CLIENT.instance || "erp";
  // 権限検索パネルの例文 / A2A パネルの導入先別設定(シナリオ・検証ボタン等。panel-a2a.js 参照)
  const BRIDGE_SAMPLE_QUERIES = Array.isArray(CLIENT.bridge_sample_queries) ? CLIENT.bridge_sample_queries : null;
  const A2A = CLIENT.a2a || null;

  // レガシーERP 6.3章 全13業務エンティティ。chrome-extension版と同一定義。
  const LEGACY_ENTITIES = [
    { id: "Customer", label: "顧客", hasDetail: true, cols: ["Id", "Name", "Tel", "CreditLimit"] },
    { id: "Order", label: "受注", hasDetail: true, cols: ["Id", "CustomerName", "OrderDate", "TotalAmount", "Status"] },
    { id: "Product", label: "商品/在庫", hasDetail: false, cols: ["Id", "Name", "Category", "UnitPrice", "Stock"] },
    { id: "Supplier", label: "仕入先", hasDetail: true, cols: ["Id", "Name", "Category", "Tel"] },
    { id: "Employee", label: "従業員", hasDetail: true, cols: ["Id", "Name", "Department", "Position"] },
    { id: "Estimate", label: "見積", hasDetail: true, cols: ["Id", "CustomerName", "EstimateDate", "TotalAmount", "Status"] },
    { id: "Invoice", label: "請求", hasDetail: true, cols: ["Id", "CustomerName", "DueDate", "TotalAmount", "Status"] },
    { id: "PurchaseOrder", label: "発注", hasDetail: true, cols: ["Id", "SupplierName", "OrderDate", "TotalAmount", "Status"] },
    { id: "InventoryTransaction", label: "在庫トランザクション", hasDetail: false, cols: ["ProductName", "Type", "Quantity", "Date"] },
    { id: "GoodsReceipt", label: "入荷", hasDetail: false, cols: ["Id", "SupplierName", "ProductName", "Quantity", "ReceiptDate"] },
    { id: "Property", label: "物件", hasDetail: true, cols: ["Id", "Name", "Address", "Price"] },
    { id: "ArAp", label: "売掛買掛", hasDetail: false, cols: ["Type", "PartnerName", "Balance"] },
    { id: "Profit", label: "利益", hasDetail: false, cols: ["ProductName", "Sales", "Cost", "Gross", "GrossRate"] },
  ];

  // ロールの入口を持つ導入先では、サーバーが window.AISB_DEMO_ROLE で表示できるパネルを渡す。
  // 表示の制御であり、API 側の権限制御ではない。
  function panelsForRole(panels) {
    const allowed = window.AISB_DEMO_ROLE && window.AISB_DEMO_ROLE.panels;
    if (!allowed || allowed.includes("*")) return panels;
    return panels.map((p) => ({ ...p, enabled: p.enabled && allowed.includes(p.id) }));
  }

  // ログイン画面を持たない(=ロールの入口を足せない)旧システム向け。業務画面には手を入れず、
  // サイドバー自身が Bridge の公開デモ主体(bridge.yaml の demo.personas)から1人を選ぶ。
  // ERP の /role と同じく表示上の切り替えで認証ではない。権限判定は Bridge 側が主体ごとに行う。
  const STORAGE_KEY_PERSONA = "aisb_embed_persona_" + INSTANCE;
  async function selectPersona(apiBase) {
    try {
      const res = await fetch(`${apiBase}/api/bridge/demo/personas`);
      if (!res.ok) return;
      const personas = ((await res.json()).personas || []).map((p) => ({ id: p.id, label: p.label, note: p.note || "" }));
      if (!personas.length) return;
      const saved = loadJSON(STORAGE_KEY_PERSONA, null);
      const current = personas.find((p) => p.id === saved) || personas[0];
      window.AISB_DEMO_ROLE = { ...current, panels: ["*"], selectable: true, personas };
    } catch (e) {
      // Bridge に届かない場合はロールなし(各パネルはロール不要の表示に落ちる)
    }
  }
  function switchPersona(id) {
    const role = window.AISB_DEMO_ROLE;
    const next = role && role.personas && role.personas.find((p) => p.id === id);
    if (!next) return false;
    saveJSON(STORAGE_KEY_PERSONA, id);
    window.AISB_DEMO_ROLE = { ...role, ...next };
    return true;
  }

  // chrome.storage.local.get() 相当。埋め込み版はコンテキスト無効化という概念が
  // 存在しない(ページと運命を共にする通常のスクリプト)ため、常に値を返す。
  async function loadContext() {
    const stored = loadJSON(STORAGE_KEY_PROFILE, null);
    // panels(どのパネルを表示するか)はユーザーがカスタマイズするUIが存在しない
    // コード管理の設定なので、保存済みプロファイルの他のフィールド(sidebarWidthPx等)は
    // 保持しつつ panels だけは常にDEFAULT_PROFILE側を優先する(chrome-extension版の
    // shared/config-base.js と同じ理由)。
    const profile = { ...DEFAULT_PROFILE, ...(stored || {}), panels: panelsForRole(DEFAULT_PROFILE.panels) };
    const sidebarOpen = loadJSON(STORAGE_KEY_OPEN, true);
    const API_BASE = ORIGIN_API_MAP[location.origin] || CLIENT.api_base_default || profile.apiBaseUrl;
    if (CLIENT.persona_select && !window.AISB_DEMO_ROLE) await selectPersona(API_BASE);
    // サブパス公開時にmiddleware.pyが埋め込むwindow.AISB_BASE_PATHを補う
    // (demo-legacy-system-dealer側と同一パターン。現状ERP版はサブパス公開して
    // いないためこの値は常に""=従来通りlocation.originのみと同じ結果になる)。
    const LEGACY_ORIGIN = location.origin + (window.AISB_BASE_PATH || "");
    return { profile, sidebarOpen, API_BASE, LEGACY_ORIGIN };
  }

  return { DEFAULT_PROFILE, ORIGIN_API_MAP, LEGACY_ENTITIES, INSTANCE, BRIDGE_SAMPLE_QUERIES, A2A, loadContext, switchPersona, loadJSON, saveJSON, STORAGE_KEY_PROFILE, STORAGE_KEY_OPEN };
})();
