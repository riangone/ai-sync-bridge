"""
Demo Legacy CRM System (Sales & Customer Support) — Port 5020.

ERP(demo-legacy-system, Port 5010)とは別に作られた、営業・クレーム管理の旧システム。
顧客コード(C0001..)と受注番号で ERP と緩く対応している。OrderId は ERP の固定シード(data.py)の
実在行(例: ORD1015 = 山田商事 / 確認中 / 納期 2026-08-24)。ERP のシードを変えたら合わせること。
機密の顧客契約・補償条件は自分の SQLite(crm.db)にだけ持つ。

このファイルは「旧システム本体」であり、AI に関するコードを持たない:
  - AI サイドバー(A2A 連携・権限検索・AIチャット)は aisb_embed の外付けモードで載せる。
    起動コマンドを `uvicorn --factory aisb_embed.host:create_app` に差し替えるだけ(start.sh)。
    差分は aisb_profile/(profile.json・bridge.yaml)に閉じている。
  - AI-Sync Bridge(5021)は /api/{entity}/list を同期で読むだけ。この画面から Bridge は呼ばない。
"""
from __future__ import annotations

import ipaddress
import json
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

DB_PATH = os.getenv("AISB_CRM_DB_PATH", str(Path(__file__).resolve().parent / "crm.db"))

SEED_ACCOUNTS = [
    {
        "Id": "ACC-001",
        "CustomerId": "C0001",
        "CustomerName": "山田商事",
        "Tier": "VIP",
        "AccountOwner": "営業部・佐藤",
        "AnnualRevenue": 48000000,
        "RenewalDate": "2026-12-31",
        "Notes": "重点VIP顧客。来月大型追加発注(約1,200万円)の商談中。納期遅延に極めて敏感。",
    },
    {
        "Id": "ACC-002",
        "CustomerId": "C0002",
        "CustomerName": "佐藤工業",
        "Tier": "Enterprise",
        "AccountOwner": "営業部・鈴木",
        "AnnualRevenue": 32000000,
        "RenewalDate": "2027-03-31",
        "Notes": "店舗設備の定期購入顧客。保守部品の即納体制を重視。",
    },
    {
        "Id": "ACC-003",
        "CustomerId": "C0003",
        "CustomerName": "鈴木商店",
        "Tier": "Standard",
        "AccountOwner": "営業部・高橋",
        "AnnualRevenue": 12000000,
        "RenewalDate": "2026-09-30",
        "Notes": "価格感度が高く、競合他社からの切替提案を受けている。",
    },
    {
        "Id": "ACC-004",
        "CustomerId": "C0004",
        "CustomerName": "高橋物産",
        "Tier": "VIP",
        "AccountOwner": "営業部・佐藤",
        "AnnualRevenue": 55000000,
        "RenewalDate": "2027-01-31",
        "Notes": "全国拠点向け一括納入契約。四半期ごとに品質レビューを実施。",
    },
]

SEED_TICKETS = [
    {
        "Id": "TCK-2026-001",
        "CustomerId": "C0001",
        "CustomerName": "山田商事",
        "OrderId": "ORD1015",
        "Severity": "High",
        "Status": "Open",
        "Subject": "受注 ORD1015 の納期遅延に関するクレーム",
        "Summary": "山田商事より注文 ORD1015(納期 2026-08-24)が未出荷のままとの緊急クレーム。最短の出荷日と来月大型案件への影響確認を要求されている。",
        "CreatedAt": "2026-11-24",
    },
    {
        "Id": "TCK-2026-002",
        "CustomerId": "C0002",
        "CustomerName": "佐藤工業",
        "OrderId": "ORD1032",
        "Severity": "Medium",
        "Status": "InProgress",
        "Subject": "受注 ORD1032 の納期確認と予備在庫の引当依頼",
        "Summary": "佐藤工業より ORD1032(納期 2026-09-17)の納期確認と予備品確保について問い合わせ。ERP側の受注状況と在庫を確認中。",
        "CreatedAt": "2026-11-22",
    },
    {
        "Id": "TCK-2026-003",
        "CustomerId": "C0004",
        "CustomerName": "高橋物産",
        "OrderId": "ORD1025",
        "Severity": "Low",
        "Status": "Resolved",
        "Subject": "出荷済み ORD1025 の検収書類の再送依頼",
        "Summary": "高橋物産より出荷済みの ORD1025 について検収書類の再送依頼。送付済みでクローズ。",
        "CreatedAt": "2026-11-18",
    },
]

# Confidential contracts — ONLY visible to crm_legal / crm_manager, NEVER to ERP peer
SEED_CONTRACTS = [
    {
        "Id": "CTR-2026-001",
        "CustomerId": "C0001",
        "CustomerName": "山田商事",
        "ConfidentialLevel": "STRICTLY_CONFIDENTIAL",
        "PenaltyClause": "納期遅延が5営業日を超過した場合、受注金額の15%を違約金として返金し、次期契約を10%特別値引する。",
        "MaxDiscountRate": "18%",
        "ApprovedBy": "法務部長・田中",
    },
    {
        "Id": "CTR-2026-002",
        "CustomerId": "C0004",
        "CustomerName": "高橋物産",
        "ConfidentialLevel": "STRICTLY_CONFIDENTIAL",
        "PenaltyClause": "SLA違反時の無償代替機提供および年間リベート8%の秘密合意あり。",
        "MaxDiscountRate": "12%",
        "ApprovedBy": "法務部長・田中",
    },
]

TABLES = {
    "Account": ("accounts", SEED_ACCOUNTS),
    "Ticket": ("tickets", SEED_TICKETS),
    "Contract": ("contracts", SEED_CONTRACTS),
}


def _init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    for _, (table, seed) in TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if count == 0:
            conn.executemany(
                f"INSERT INTO {table} (id, value) VALUES (?, ?)",
                [(row["Id"], json.dumps(row, ensure_ascii=False)) for row in seed],
            )
    conn.commit()
    return conn


_conn = _init_db()
app = FastAPI(title="Demo Legacy CRM System", version="1.0.0")


# ---------------------------------------------------------------------------
# 公開経路の境界: 業務データの一覧API(/api/*)は社内(サーバー内部)からの呼び出し専用。
# 前段プロキシ経由(公開)では 404。機密契約(Contract)が素の API で読めると、
# 「権限のない利用者や他システムからは見えない」前提が崩れる。
# ---------------------------------------------------------------------------
_PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-prefix", "x-real-ip", "forwarded")


def _is_local_direct(request: Request) -> bool:
    if any(h in request.headers for h in _PROXY_HEADERS):
        return False
    try:
        return ipaddress.ip_address(request.client.host if request.client else "").is_loopback
    except ValueError:
        return False


@app.middleware("http")
async def _internal_api_gate(request: Request, call_next):
    if request.scope["path"].startswith("/api/") and not _is_local_direct(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return await call_next(request)


def _load_public_crm_data() -> dict:
    """画面表示用データ。Contract は機密のため件数のみ返し、本文・違約金は画面に出さない。"""
    def rows(table: str) -> list[dict]:
        return [json.loads(r[0]) for r in _conn.execute(f"SELECT value FROM {table} ORDER BY id").fetchall()]

    contract_count = _conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0]
    return {"accounts": rows("accounts"), "tickets": rows("tickets"), "contract_count": contract_count}


@app.get("/", response_class=HTMLResponse)
def index():
    data_json = json.dumps(_load_public_crm_data(), ensure_ascii=False).replace("</", "<\\/")
    return _INDEX_HTML.replace("__CRM_PUBLIC_DATA__", data_json)


_INDEX_HTML = """<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>営業・クレーム管理システム（レガシーCRM） | AI-Sync Bridge デモ</title>
<meta name="description" content="旧来の営業・クレーム管理システム(CRM)。ソースを改修せずに AI サイドバーを外付けし、ERP・物流と A2A で連携するデモ。">
<style>
  *{box-sizing:border-box}
  body{font-family:"MS PGothic","Hiragino Sans","Noto Sans JP",sans-serif;margin:0;color:#222;background:#eef1f5;font-size:14px}
  .topbar{background:#203a5c;color:#fff;padding:.55rem 1rem;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:.5rem}
  .brand{font-weight:700} .brand small{font-weight:400;color:#b8c6d9;margin-left:.5rem;font-size:.8rem}
  .toplinks a{color:#dbe4ef;text-decoration:none;font-size:.82rem;margin-left:.75rem}
  .wrap{max-width:1120px;margin:1rem auto;padding:0 1rem}
  .kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:.5rem;margin-bottom:.75rem}
  @media(max-width:760px){.kpis{grid-template-columns:repeat(2,1fr)}}
  .kpi{background:#fff;border:1px solid #c9d2de;padding:.5rem .75rem}
  .kpi .lbl{font-size:.75rem;color:#5b6b7f} .kpi .val{font-size:1.2rem;font-weight:700}
  .tabs{display:flex;gap:2px;border-bottom:2px solid #203a5c;flex-wrap:wrap}
  .tab{padding:.45rem 1rem;border:1px solid #c9d2de;border-bottom:none;background:#dde3ea;color:#203a5c;font-weight:700;cursor:pointer;font-size:.88rem}
  .tab.active{background:#203a5c;color:#fff}
  .pane{display:none;background:#fff;border:1px solid #c9d2de;border-top:none;padding:.75rem 1rem}
  .pane.active{display:block}
  h3{margin:.25rem 0 .5rem;font-size:1rem;color:#203a5c}
  .sub{color:#5b6b7f;margin:0 0 .5rem;font-size:.85rem}
  .tbl-wrap{overflow-x:auto} table{border-collapse:collapse;width:100%;font-size:.85rem}
  th{background:#e7ecf2;color:#203a5c} td,th{border:1px solid #d3dae3;padding:.4rem .5rem;text-align:left;vertical-align:top}
  .badge{display:inline-block;padding:1px 6px;font-size:.75rem;font-weight:700;border:1px solid #9fb3c8;background:#f2f6fa}
  .badge.red{border-color:#e2a3a3;background:#fdecec;color:#9b1c1c} .badge.green{border-color:#9fd3ae;background:#ecf8ef;color:#166534} .badge.amber{border-color:#e7c98a;background:#fff6e0;color:#8a5a00}
  .lock-box{background:#fdf3f3;border:1px solid #e9b8b8;padding:.75rem;color:#7f1d1d}
  .meta{font-size:.75rem;color:#6b7785;margin-top:.5rem}
</style></head>
<body>
  <header class="topbar">
    <div class="brand">営業・クレーム管理システム<small>CRM Ver.3.2（crm.db）</small></div>
    <div class="toplinks"><a href="/erp/ai-panel">基幹ERP</a><a href="/logistics/">物流・倉庫</a><a href="/">トップ</a></div>
  </header>
  <main class="wrap">
    <div class="kpis">
      <div class="kpi"><div class="lbl">登録顧客</div><div class="val" id="kpiAcc">-</div></div>
      <div class="kpi"><div class="lbl">クレーム・問合せ</div><div class="val" id="kpiTck">-</div></div>
      <div class="kpi"><div class="lbl">対応中</div><div class="val" id="kpiOpen">-</div></div>
      <div class="kpi"><div class="lbl">機密契約</div><div class="val" id="kpiCtr">-</div></div>
    </div>
    <nav class="tabs">
      <button class="tab active" data-tab="accounts">顧客台帳</button>
      <button class="tab" data-tab="tickets">クレーム・問合せ</button>
      <button class="tab" data-tab="contracts">機密契約</button>
    </nav>
    <section id="pane-accounts" class="pane active">
      <h3>顧客台帳（Account）</h3>
      <p class="sub">顧客コードは基幹ERPの得意先コードと共通です。</p>
      <div class="tbl-wrap"><table>
        <thead><tr><th>顧客コード</th><th>顧客名</th><th>ランク</th><th>担当</th><th>年間売上</th><th>契約更新日</th><th>備考</th></tr></thead>
        <tbody id="accBody"></tbody>
      </table></div>
    </section>
    <section id="pane-tickets" class="pane">
      <h3>クレーム・問合せ一覧（Ticket）</h3>
      <p class="sub">関連受注は基幹ERPの受注番号です（受注・出荷の状況はERP側で確認してください）。</p>
      <div class="tbl-wrap"><table>
        <thead><tr><th>ID</th><th>重要度</th><th>状態</th><th>顧客</th><th>関連受注</th><th>件名・概要</th><th>登録日</th></tr></thead>
        <tbody id="tckBody"></tbody>
      </table></div>
    </section>
    <section id="pane-contracts" class="pane">
      <h3>機密契約（Contract）</h3>
      <div class="lock-box"><strong>法務部限定（閲覧制限中）</strong>
        <p style="margin:.35rem 0 0;font-size:.85rem">違約金条項・最大値引率などを含む機密契約が <b id="ctrCountText">-</b> 件登録されています。この画面には表示しません。</p>
      </div>
      <div class="meta">データは毎日 04:10 に初期状態へ戻ります。架空のサンプルであり、実在の企業とは関係ありません。</div>
    </section>
  </main>
  <footer style="text-align:center;font-size:.75rem;color:#6b7785;margin:1.5rem 0"><a href="https://0101.click/privacy.html" style="color:#203a5c">プライバシーポリシー</a></footer>
<script>
const CRM_DATA = __CRM_PUBLIC_DATA__;
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
document.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach((x) => x.classList.toggle('active', x === t));
  document.querySelectorAll('.pane').forEach((p) => p.classList.toggle('active', p.id === 'pane-' + t.dataset.tab));
}));
(function () {
  const accs = CRM_DATA.accounts || [], tcks = CRM_DATA.tickets || [];
  $('kpiAcc').textContent = accs.length + ' 社';
  $('kpiTck').textContent = tcks.length + ' 件';
  $('kpiOpen').textContent = tcks.filter((t) => t.Status !== 'Resolved').length + ' 件';
  $('kpiCtr').textContent = (CRM_DATA.contract_count ?? 0) + ' 件';
  $('ctrCountText').textContent = CRM_DATA.contract_count ?? 0;
  const tier = (t) => t === 'VIP' ? 'amber' : t === 'Enterprise' ? '' : 'green';
  $('accBody').innerHTML = accs.map((a) => `<tr><td>${esc(a.CustomerId)}</td><td><b>${esc(a.CustomerName)}</b></td>
    <td><span class="badge ${tier(a.Tier)}">${esc(a.Tier)}</span></td><td>${esc(a.AccountOwner)}</td>
    <td>¥${Number(a.AnnualRevenue || 0).toLocaleString('ja-JP')}</td><td>${esc(a.RenewalDate)}</td><td>${esc(a.Notes)}</td></tr>`).join('');
  const sev = (s) => s === 'High' ? 'red' : s === 'Medium' ? 'amber' : '';
  const st = (s) => s === 'Resolved' ? 'green' : s === 'Open' ? 'red' : 'amber';
  $('tckBody').innerHTML = tcks.map((t) => `<tr><td>${esc(t.Id)}</td><td><span class="badge ${sev(t.Severity)}">${esc(t.Severity)}</span></td>
    <td><span class="badge ${st(t.Status)}">${esc(t.Status)}</span></td><td>${esc(t.CustomerName)}<div class="meta">${esc(t.CustomerId)}</div></td>
    <td>${esc(t.OrderId || '—')}</td><td><b>${esc(t.Subject)}</b><div>${esc(t.Summary)}</div></td><td>${esc(t.CreatedAt)}</td></tr>`).join('');
})();
</script>
</body></html>"""


@app.get("/api/health")
def health():
    return {"status": "ok", "system": "legacy-crm"}


@app.get("/api/{entity}/list")
def list_entity(entity: str, limit: int = Query(default=1000, ge=1, le=10000)):
    if entity not in TABLES:
        raise HTTPException(status_code=404, detail=f"Unknown entity: {entity}")
    table, _ = TABLES[entity]
    total = _conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    rows = [
        json.loads(r[0])
        for r in _conn.execute(f"SELECT value FROM {table} ORDER BY id LIMIT ?", (limit,)).fetchall()
    ]
    return {"entity": entity, "count": total, "rows": rows}
