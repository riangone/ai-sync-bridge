"""aisb_embed サイドバー UX 改善 (階層タブ・ステータスバー・Bridge サマリー) の単体テスト。

Node.js 上に最小限の DOM / Shadow DOM / fetch モックを構築し、
ui-base.js と panel-bridge.js の実コードを実行して検証する。
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = ROOT / "packages" / "aisb-core" / "src" / "aisb_embed" / "static"


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


_HARNESS_PRELUDE = f"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");

function makeClassList(el) {{
  const set = new Set();
  return {{
    add(...cs) {{ cs.forEach((c) => c && set.add(c)); }},
    remove(...cs) {{ cs.forEach((c) => set.delete(c)); }},
    toggle(c, force) {{
      if (force === undefined) {{
        if (set.has(c)) {{ set.delete(c); return false; }}
        set.add(c); return true;
      }}
      if (force) {{ set.add(c); return true; }}
      set.delete(c); return false;
    }},
    contains(c) {{ return set.has(c); }},
    toArray() {{ return [...set]; }},
  }};
}}

function parseAttrs(attrStr) {{
  const attrs = {{}};
  const re = /([\\w:-]+)(?:="([^"]*)")?/g;
  let m;
  while ((m = re.exec(attrStr))) {{
    attrs[m[1]] = m[2] !== undefined ? m[2] : "";
  }}
  return attrs;
}}

function decodeHtml(s) {{
  return s.replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#39;/g, "'");
}}

function makeElement(tag) {{
  const el = {{
    tagName: tag.toUpperCase(),
    id: "",
    children: [],
    parentNode: null,
    style: {{ setProperty() {{}} }},
    dataset: {{}},
    attributes: {{}},
    hidden: false,
    value: "",
    _text: "",
    _listeners: {{}},
    classList: null,
    get className() {{ return el.classList.toArray().join(" "); }},
    set className(v) {{
      el.classList = makeClassList(el);
      String(v || "").split(/\\s+/).filter(Boolean).forEach((c) => el.classList.add(c));
    }},
    get textContent() {{
      if (el.children.length === 0) return el._text;
      return el._text + el.children.map((c) => c.textContent).join("");
    }},
    set textContent(v) {{
      el.children = [];
      el._text = String(v ?? "");
    }},
    set innerHTML(html) {{
      el.children = [];
      el._text = "";
      parseHtmlInto(el, String(html || ""));
    }},
    setAttribute(k, v) {{
      el.attributes[k] = String(v);
      if (k === "id") el.id = String(v);
      if (k === "class") el.className = String(v);
      if (k.startsWith("data-")) el.dataset[k.slice(5)] = String(v);
    }},
    getAttribute(k) {{
      if (k === "id") return el.id || null;
      if (k === "class") return el.className || null;
      return Object.prototype.hasOwnProperty.call(el.attributes, k) ? el.attributes[k] : null;
    }},
    appendChild(child) {{
      child.parentNode = el;
      el.children.push(child);
      return child;
    }},
    append(...nodes) {{
      nodes.forEach((n) => {{
        if (typeof n === "string") el._text += n;
        else el.appendChild(n);
      }});
    }},
    remove() {{
      if (el.parentNode) {{
        el.parentNode.children = el.parentNode.children.filter((c) => c !== el);
        el.parentNode = null;
      }}
    }},
    contains(other) {{
      let cur = other;
      while (cur) {{
        if (cur === el) return true;
        cur = cur.parentNode;
      }}
      return false;
    }},
    addEventListener(type, fn) {{
      (el._listeners[type] = el._listeners[type] || []).push(fn);
    }},
    dispatchEvent(evt) {{
      evt.target = evt.target || el;
      evt.stopPropagation = evt.stopPropagation || (() => {{}});
      evt.preventDefault = evt.preventDefault || (() => {{}});
      (el._listeners[evt.type] || []).forEach((fn) => fn(evt));
    }},
    click() {{ el.dispatchEvent({{ type: "click", target: el }}); }},
    focus() {{ el.focused = true; }},
    attachShadow() {{
      const shadow = makeElement("shadow-root");
      el._shadow = shadow;
      return shadow;
    }},
    querySelector(sel) {{ return queryAll(el, sel)[0] || null; }},
    querySelectorAll(sel) {{ return queryAll(el, sel); }},
  }};
  el.classList = makeClassList(el);
  return el;
}}

function parseHtmlInto(root, html) {{
  const stack = [root];
  const tokenRe = /<\\/?([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g;
  let m;
  while ((m = tokenRe.exec(html))) {{
    const cur = stack[stack.length - 1];
    if (m[3]) {{
      const txt = decodeHtml(m[3]).trim();
      if (txt) cur._text += (cur._text ? " " : "") + txt;
      continue;
    }}
    const full = m[0];
    const tag = m[1].toLowerCase();
    if (full.startsWith("</")) {{
      if (stack.length > 1) stack.pop();
      continue;
    }}
    const selfClosing = full.endsWith("/>") || tag === "input";
    const node = makeElement(tag);
    const attrs = parseAttrs(m[2] || "");
    for (const [k, v] of Object.entries(attrs)) {{
      if (k === "hidden") node.hidden = true;
      else if (k === "value") node.value = decodeHtml(v);
      else node.setAttribute(k, decodeHtml(v));
    }}
    cur.appendChild(node);
    if (!selfClosing) stack.push(node);
  }}
}}

function matchesSimple(el, sel) {{
  if (!el || !el.tagName || el.tagName === "SHADOW-ROOT") return false;
  let rest = sel.trim();
  const attrMatches = [];
  rest = rest.replace(/\\[([\\w-]+)="([^"]*)"\\]/g, (_, k, v) => {{
    attrMatches.push([k, v]);
    return "";
  }});
  const idMatch = rest.match(/#([\\w-]+)/);
  if (idMatch) {{
    if (el.id !== idMatch[1]) return false;
    rest = rest.replace(idMatch[0], "");
  }}
  const classes = [...rest.matchAll(/\\.([\\w-]+)/g)].map((x) => x[1]);
  rest = rest.replace(/\\.[\\w-]+/g, "");
  if (rest && el.tagName !== rest.toUpperCase()) return false;
  for (const c of classes) {{
    if (!el.classList.contains(c)) return false;
  }}
  for (const [k, v] of attrMatches) {{
    if (el.getAttribute(k) !== v) return false;
  }}
  return true;
}}

function matchesSelector(el, selector) {{
  const parts = selector.trim().split(/\\s+/);
  if (parts.length === 1) return matchesSimple(el, parts[0]);
  if (!matchesSimple(el, parts[parts.length - 1])) return false;
  let cur = el.parentNode;
  for (let i = parts.length - 2; i >= 0; i--) {{
    while (cur && !matchesSimple(cur, parts[i])) cur = cur.parentNode;
    if (!cur) return false;
    cur = cur.parentNode;
  }}
  return true;
}}

function queryAll(root, selector) {{
  const out = [];
  function walk(node) {{
    for (const c of node.children) {{
      if (matchesSelector(c, selector)) out.push(c);
      walk(c);
    }}
  }}
  walk(root);
  return out;
}}

global.window = global;
global.addEventListener = () => {{}};
global.setInterval = () => 0;
global.location = {{ origin: "http://localhost:5010", pathname: "/" }};
global.localStorage = {{ getItem: () => null, setItem() {{}} }};
global.document = {{
  documentElement: makeElement("html"),
  createElement: (tag) => makeElement(tag),
}};
global.AISB = {{}};
global.AISB_AI_NOTICE = null;

function loadJs(relPath) {{
  const full = path.join({json.dumps(str(STATIC_DIR))}, relPath);
  vm.runInThisContext(fs.readFileSync(full, "utf-8"), {{ filename: full }});
}}
loadJs("shared/dom-base.js");
loadJs("shared/config-base.js");
loadJs("shared/ui-base.js");
loadJs("modules/panel-bridge.js");
"""


def test_drawer_activates_only_above_five_panels_and_syncs_state():
    script = _HARNESS_PRELUDE + """
    (async () => {
      global.fetch = async (url) => {
        if (url.endsWith("/api/bridge/status")) {
          return { ok: true, status: 200, json: async () => ({ indexed_docs: 42, sources: [{}, {}] }) };
        }
        return { ok: false, status: 404, json: async () => ({}) };
      };
      global.AISB_DEMO_ROLE = { id: "sales", label: "営業", note: "営業部" };

      const rendered = [];
      const panels = {};
      const erpPanels = window.AISB.configBase.DEFAULT_PROFILE.panels;
      erpPanels.forEach((p) => { panels[p.id] = (el) => { rendered.push(p.id); el.textContent = p.id; }; });
      panels.valuation = (el) => { rendered.push("valuation"); el.textContent = "valuation"; };

      const erpWithExtra = [...erpPanels, { id: "valuation", label: "評価試算", enabled: true }];
      const shell = window.AISB.uiBase.initShell({
        profile: { sidebarWidthPx: 380, panels: erpWithExtra },
        sidebarOpen: true,
        panels,
        ctx: { API_BASE: "http://localhost:5011/", INSTANCE: "erp", escapeHtml: window.AISB.domBase.escapeHtml },
      });
      await new Promise((r) => setTimeout(r, 20));

      const tabsBox = shell.root.querySelector("#aisb-tabs");
      const primaryIds = tabsBox.querySelectorAll(".aisb-tab").map((b) => b.dataset.panel);
      const toolsBtn = shell.root.querySelector("#aisb-tools-btn");
      const drawer = shell.root.querySelector("#aisb-tools-drawer");
      const groupTitles = drawer.querySelectorAll(".aisb-tools-group-title").map((g) => g.textContent);
      const unknownGroupBtns = drawer.querySelectorAll(".aisb-tools-group")[groupTitles.length - 1]
        .querySelectorAll(".aisb-tab").map((b) => b.dataset.panel);

      toolsBtn.click();
      const openAfterClick = drawer.classList.contains("aisb-tools-drawer--open");

      shell.showPanel("inventory");
      const openAfterShowPanel = drawer.classList.contains("aisb-tools-drawer--open");
      const btnTextAfterInventory = toolsBtn.querySelector(".aisb-tools-btn-label").textContent;
      const btnActiveAfterInventory = toolsBtn.classList.contains("active");
      const activeTabsAfterInventory = shell.root.querySelectorAll(".aisb-tab.active").map((b) => b.dataset.panel);

      shell.showPanel("chat");
      const btnTextAfterChat = toolsBtn.querySelector(".aisb-tools-btn-label").textContent;
      const btnActiveAfterChat = toolsBtn.classList.contains("active");

      const statusText = shell.root.querySelector("#aisb-status-summary").textContent;
      const instanceText = shell.root.querySelector(".aisb-status-instance").textContent;
      const roleBadgeText = shell.root.querySelector(".aisb-status-role").textContent;
      const onboardingHref = shell.root.querySelector("#aisb-onboarding-link").getAttribute("href");
      const dotOnline = shell.root.querySelector("#aisb-status-dot").classList.contains("aisb-status-dot--online");

      console.log(JSON.stringify({
        primaryIds,
        groupTitles,
        unknownGroupBtns,
        openAfterClick,
        openAfterShowPanel,
        btnTextAfterInventory,
        btnActiveAfterInventory,
        activeTabsAfterInventory,
        btnTextAfterChat,
        btnActiveAfterChat,
        rendered,
        statusText,
        instanceText,
        roleBadgeText,
        onboardingHref,
        dotOnline,
      }));
    })();
    """
    res = _run_node(script)
    assert res["primaryIds"] == ["chat", "bridge", "a2a", "nlsql"]
    assert res["groupTitles"] == ["分析・検索", "在庫・調達", "財務・アラート", "入力・業務支援", "その他"]
    assert res["unknownGroupBtns"] == ["valuation"]
    assert res["openAfterClick"] is True
    assert res["openAfterShowPanel"] is False
    assert res["btnTextAfterInventory"] == "業務ツール: 在庫管理"
    assert res["btnActiveAfterInventory"] is True
    assert res["activeTabsAfterInventory"] == ["inventory"]
    assert res["btnTextAfterChat"] == "業務ツール (12)"
    assert res["btnActiveAfterChat"] is False
    assert res["rendered"] == ["chat", "inventory"]
    assert res["statusText"] == "2ソース · 42件同期"
    assert res["instanceText"] == "ERP"
    assert res["roleBadgeText"] == "権限: 営業"
    assert res["onboardingHref"] == "http://localhost:5011/onboarding"
    assert res["dotOnline"] is True


def test_five_or_fewer_panels_stay_flat_and_status_falls_back_to_health():
    script = _HARNESS_PRELUDE + """
    (async () => {
      global.fetch = async (url) => {
        if (url.endsWith("/api/bridge/status")) return { ok: false, status: 404, json: async () => ({}) };
        if (url.endsWith("/api/health")) return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
        return { ok: false, status: 404, json: async () => ({}) };
      };
      global.AISB_DEMO_ROLE = {
        id: "sales",
        label: "営業",
        selectable: true,
        personas: [{ id: "sales", label: "営業" }, { id: "legal", label: "法務" }],
      };

      const shell = window.AISB.uiBase.initShell({
        profile: {
          sidebarWidthPx: 380,
          panels: [
            { id: "a2a", label: "A2A連携", enabled: true },
            { id: "bridge", label: "権限検索・監査", enabled: true },
            { id: "chat", label: "AIチャット", enabled: true },
          ],
        },
        sidebarOpen: true,
        panels: { a2a: () => {}, bridge: () => {}, chat: () => {} },
        ctx: { API_BASE: "https://aisync.0101.click/crm-ai", INSTANCE: "crm", escapeHtml: window.AISB.domBase.escapeHtml },
      });
      await new Promise((r) => setTimeout(r, 20));

      console.log(JSON.stringify({
        tabCount: shell.root.querySelectorAll(".aisb-tab").length,
        hasToolsBtn: Boolean(shell.root.querySelector("#aisb-tools-btn")),
        hasDrawer: Boolean(shell.root.querySelector("#aisb-tools-drawer")),
        hasReadonlyRole: Boolean(shell.root.querySelector(".aisb-status-role")),
        personaHidden: shell.root.querySelector("#aisb-persona").hidden,
        instanceText: shell.root.querySelector(".aisb-status-instance").textContent,
        statusText: shell.root.querySelector("#aisb-status-summary").textContent,
        dotOnline: shell.root.querySelector("#aisb-status-dot").classList.contains("aisb-status-dot--online"),
        onboardingHref: shell.root.querySelector("#aisb-onboarding-link").getAttribute("href"),
      }));
    })();
    """
    res = _run_node(script)
    assert res["tabCount"] == 3
    assert res["hasToolsBtn"] is False
    assert res["hasDrawer"] is False
    assert res["hasReadonlyRole"] is False
    assert res["personaHidden"] is False
    assert res["instanceText"] == "CRM"
    assert res["statusText"] == "オンライン"
    assert res["dotOnline"] is True
    assert res["onboardingHref"] == "https://aisync.0101.click/crm-ai/onboarding"


def test_bridge_panel_summary_card_and_sample_chips():
    script = _HARNESS_PRELUDE + """
    (async () => {
      const calls = [];
      global.fetch = async (url, opts) => {
        calls.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body });
        if (url.endsWith("/api/bridge/status")) {
          return { ok: true, status: 200, json: async () => ({ indexed_docs: 18, sources: [{}] }) };
        }
        if (url.endsWith("/api/bridge/demo/personas")) {
          return { ok: true, status: 200, json: async () => ({ personas: [{ id: "sales", label: "営業", note: "営業部" }] }) };
        }
        if (url.endsWith("/api/bridge/demo/search")) {
          return { ok: true, status: 200, json: async () => ({ results: [{ entity: "Order", pk: "1", title: "受注A" }], acl_filtered: 2, strategy: "hybrid", audit_id: "abcdef123456" }) };
        }
        return { ok: false, status: 404, json: async () => ({}) };
      };
      global.AISB_DEMO_ROLE = { id: "sales", label: "営業", note: "営業部" };

      const pane = makeElement("div");
      window.AISB.panels.bridge(pane, {
        API_BASE: "http://localhost:5011",
        INSTANCE: "erp",
        BRIDGE_SAMPLE_QUERIES: ["未払い 請求", "顧客 ランク"],
        escapeHtml: window.AISB.domBase.escapeHtml,
      });
      await new Promise((r) => setTimeout(r, 20));

      const summaryText = pane.querySelector("#aisb-bridge-summary").textContent;
      const metaText = pane.querySelector("#aisb-bridge-index-meta").textContent;
      const initialQ = pane.querySelector("#aisb-bridge-q").value;
      const chipTexts = pane.querySelectorAll(".aisb-bridge-chip").map((b) => b.textContent);

      pane.querySelectorAll(".aisb-bridge-chip")[1].click();
      await new Promise((r) => setTimeout(r, 20));

      console.log(JSON.stringify({
        summaryText,
        metaText,
        initialQ,
        chipTexts,
        qAfterChipClick: pane.querySelector("#aisb-bridge-q").value,
        resultsText: pane.querySelector("#aisb-bridge-results").textContent,
        searchedUrls: calls.filter((c) => c.url.endsWith("/search")).map((c) => JSON.parse(c.body)),
      }));
    })();
    """
    res = _run_node(script)
    assert "このロールで許可された行のみ検索されます" in res["summaryText"]
    assert res["metaText"] == "ソース 1件 · 同期済 18件"
    assert res["initialQ"] == ""
    assert res["chipTexts"] == ["未払い 請求", "顧客 ランク"]
    assert res["qAfterChipClick"] == "顧客 ランク"
    assert "受注A" in res["resultsText"]
    assert res["searchedUrls"] == [{"persona": "sales", "query": "顧客 ランク"}]
