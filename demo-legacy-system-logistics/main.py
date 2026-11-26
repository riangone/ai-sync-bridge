"""
Demo Legacy Logistics & Warehouse System (WMS/TMS) — Port 5030.

出荷・配送(Shipment)、倉庫在庫(Stock)、機密の運送契約(FreightContract)を自分の DB(logistics.db)に
持つ旧来の物流システム。ERP(5010)の受注番号(ORD1015 …)と顧客コード(C0001 …)で緩く対応している。

このファイルは「旧システム本体」であり、AI に関するコードを持たない:
  - AI サイドバー(A2A 連携・受信ログ・権限検索・AIチャット)は aisb_embed の外付けモードで載せる
    (start.sh が `uvicorn --factory aisb_embed.host:create_app` で起動。main.py は無改造)。
  - A2A の信頼関係(ERP とだけ直接つながる / CRM の依頼は ERP 中継時に縮退評価)は
    aisb_profile/bridge.yaml に宣言し、AI-Sync Bridge(5031)が判定する。
  - Bridge は /api/{entity}/list を同期で読むだけ。この画面から Bridge は呼ばない。
"""
from __future__ import annotations

import ipaddress
import json
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

DB_PATH = os.getenv("AISB_LOGI_DB_PATH", str(Path(__file__).resolve().parent / "logistics.db"))

# ERP の固定シード(demo-legacy-system/data.py)と突き合わせた値。ERP 側が変わったら合わせる:
#   ORD1015 = 山田商事 / 確認中 / 納期 2026-08-24、ORD1032 = 佐藤工業 / 確認中、ORD1025 = 高橋物産 / 出荷済
SEED_SHIPMENTS = [
    {
        "Id": "SHP-L-1015", "OrderId": "ORD1015", "CustomerId": "C0001", "CustomerName": "山田商事",
        "Carrier": "西濃運輸", "Status": "出荷保留", "ShipDate": "", "ETA": "2026-12-03",
        "Destination": "山田商事 本社工場(大阪府東大阪市)",
        "DelayReason": "同梱部材「軸受ユニット E-104」の仕入先入荷遅延(11/20予定→11/28)。代替ロットを手配済みで 11/29 出荷予定。",
    },
    {
        "Id": "SHP-L-1032", "OrderId": "ORD1032", "CustomerId": "C0002", "CustomerName": "佐藤工業",
        "Carrier": "ヤマト運輸", "Status": "ピッキング中", "ShipDate": "2026-11-27", "ETA": "2026-11-29",
        "Destination": "佐藤工業 名古屋第二工場", "DelayReason": "",
    },
    {
        "Id": "SHP-L-1025", "OrderId": "ORD1025", "CustomerId": "C0004", "CustomerName": "高橋物産",
        "Carrier": "西濃運輸", "Status": "配達完了", "ShipDate": "2026-08-23", "ETA": "2026-08-25",
        "Destination": "高橋物産 東日本物流センター", "DelayReason": "",
    },
]

SEED_STOCKS = [
    {
        "Id": "STK-001", "ProductId": "P004", "ProductName": "軸受ユニット E-104", "Warehouse": "厚木第2倉庫",
        "Location": "A-12-03", "OnHand": 12, "Allocated": 12, "AllocatedOrderId": "ORD1015",
        "NextInbound": "2026-11-28 (+40)",
    },
    {
        "Id": "STK-002", "ProductId": "P001", "ProductName": "産業用ポンプ B-101", "Warehouse": "厚木第1倉庫",
        "Location": "B-03-01", "OnHand": 299, "Allocated": 20, "AllocatedOrderId": "ORD1032",
        "NextInbound": "",
    },
    {
        "Id": "STK-003", "ProductId": "P002", "ProductName": "制御盤 C-102", "Warehouse": "大阪倉庫",
        "Location": "C-07-02", "OnHand": 29, "Allocated": 0, "AllocatedOrderId": "",
        "NextInbound": "2026-12-05 (+10)",
    },
]

# 機密: 物流の契約担当(logi_contract)だけ。ERP / CRM の Agent からは絶対に見えない
SEED_FREIGHT = [
    {
        "Id": "FRT-2026-001", "Carrier": "西濃運輸", "ConfidentialLevel": "CONFIDENTIAL",
        "BaseRate": "1ケース ¥1,850(関西向け)", "CustomerSurcharge": "山田商事向け特急便 1便 ¥42,000",
        "SecretDiscount": "年間物量コミット達成時 秘密割引 22%", "ApprovedBy": "物流部長・中村",
    },
    {
        "Id": "FRT-2026-002", "Carrier": "ヤマト運輸", "ConfidentialLevel": "CONFIDENTIAL",
        "BaseRate": "1ケース ¥1,620(中部向け)", "CustomerSurcharge": "時間指定便 1便 ¥8,500",
        "SecretDiscount": "繁忙期除外 秘密割引 17%", "ApprovedBy": "物流部長・中村",
    },
]

TABLES = {
    "Shipment": ("shipments", SEED_SHIPMENTS),
    "Stock": ("stocks", SEED_STOCKS),
    "FreightContract": ("freight_contracts", SEED_FREIGHT),
}


def _init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    for _, (table, seed) in TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0:
            conn.executemany(
                f"INSERT INTO {table} (id, value) VALUES (?, ?)",
                [(row["Id"], json.dumps(row, ensure_ascii=False)) for row in seed],
            )
    conn.commit()
    return conn


_conn = _init_db()
app = FastAPI(title="Demo Legacy Logistics System", version="1.0.0")

# ---------------------------------------------------------------------------
# 公開経路の境界: 業務データの一覧API(/api/*)は社内(サーバー内部)からの呼び出し専用。
# 前段プロキシ経由(公開)では 404。運賃・秘密割引が素の API で読めないようにする。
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


def _load_public_data() -> dict:
    """画面表示用。運送契約は件数のみで、運賃・秘密割引は画面に出さない。"""
    def rows(table: str) -> list[dict]:
        return [json.loads(r[0]) for r in _conn.execute(f"SELECT value FROM {table} ORDER BY id").fetchall()]

    return {
        "shipments": rows("shipments"),
        "stocks": rows("stocks"),
        "freight_count": _conn.execute("SELECT COUNT(*) FROM freight_contracts").fetchone()[0],
    }


@app.get("/", response_class=HTMLResponse)
def index():
    data_json = json.dumps(_load_public_data(), ensure_ascii=False).replace("</", "<\\/")
    return _INDEX_HTML.replace("__LOGI_PUBLIC_DATA__", data_json)


@app.get("/api/health")
def health():
    return {"status": "ok", "system": "legacy-logistics"}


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


_INDEX_HTML = """<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>物流・倉庫管理システム（レガシーWMS/TMS） | AI-Sync Bridge デモ</title>
<meta name="description" content="旧来の物流・倉庫管理システム。ソースを改修せずに AI サイドバーを外付けし、ERP と A2A で連携。CRM の依頼は ERP の中継で権限を縮退して受けるデモ。">
<style>
  *{box-sizing:border-box}
  body{font-family:"MS PGothic","Hiragino Sans","Noto Sans JP",sans-serif;margin:0;color:#222;background:#eef3ee;font-size:14px}
  .topbar{background:#2f5233;color:#fff;padding:.55rem 1rem;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:.5rem}
  .brand{font-weight:700} .brand small{font-weight:400;color:#c4dcc6;margin-left:.5rem;font-size:.8rem}
  .toplinks a{color:#e0eee1;text-decoration:none;font-size:.82rem;margin-left:.75rem}
  .wrap{max-width:1120px;margin:1rem auto;padding:0 1rem}
  .kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:.5rem;margin-bottom:.75rem}
  @media(max-width:760px){.kpis{grid-template-columns:repeat(2,1fr)}}
  .kpi{background:#fff;border:1px solid #c8d6c9;padding:.5rem .75rem}
  .kpi .lbl{font-size:.75rem;color:#5d6f5f} .kpi .val{font-size:1.2rem;font-weight:700}
  .tabs{display:flex;gap:2px;border-bottom:2px solid #2f5233;flex-wrap:wrap}
  .tab{padding:.45rem 1rem;border:1px solid #c8d6c9;border-bottom:none;background:#dce6dd;color:#2f5233;font-weight:700;cursor:pointer;font-size:.88rem}
  .tab.active{background:#2f5233;color:#fff}
  .pane{display:none;background:#fff;border:1px solid #c8d6c9;border-top:none;padding:.75rem 1rem}
  .pane.active{display:block}
  h3{margin:.25rem 0 .5rem;font-size:1rem;color:#2f5233}
  .sub{color:#5d6f5f;margin:0 0 .5rem;font-size:.85rem}
  .tbl-wrap{overflow-x:auto} table{border-collapse:collapse;width:100%;font-size:.85rem}
  th{background:#e6eee7;color:#2f5233} td,th{border:1px solid #d2ddd3;padding:.4rem .5rem;text-align:left;vertical-align:top}
  .badge{display:inline-block;padding:1px 6px;font-size:.75rem;font-weight:700;border:1px solid #a9c2ab;background:#f3f8f3}
  .badge.red{border-color:#e2a3a3;background:#fdecec;color:#9b1c1c} .badge.green{border-color:#9fd3ae;background:#ecf8ef;color:#166534} .badge.amber{border-color:#e7c98a;background:#fff6e0;color:#8a5a00}
  .lock-box{background:#fdf3f3;border:1px solid #e9b8b8;padding:.75rem;color:#7f1d1d}
  .meta{font-size:.75rem;color:#6b7785;margin-top:.25rem}
</style></head>
<body>
  <header class="topbar">
    <div class="brand">物流・倉庫管理システム<small>WMS/TMS Ver.2.8（logistics.db）</small></div>
    <div class="toplinks"><a href="/erp/ai-panel">基幹ERP</a><a href="/crm/">営業・クレーム管理</a><a href="/">トップ</a></div>
  </header>
  <main class="wrap">
    <div class="kpis">
      <div class="kpi"><div class="lbl">出荷・配送</div><div class="val" id="kpiShp">-</div></div>
      <div class="kpi"><div class="lbl">出荷保留</div><div class="val" id="kpiHold">-</div></div>
      <div class="kpi"><div class="lbl">倉庫在庫ロット</div><div class="val" id="kpiStk">-</div></div>
      <div class="kpi"><div class="lbl">運送契約</div><div class="val" id="kpiFrt">-</div></div>
    </div>
    <nav class="tabs">
      <button class="tab active" data-tab="ship">出荷・配送</button>
      <button class="tab" data-tab="stock">倉庫在庫</button>
      <button class="tab" data-tab="freight">運送契約</button>
    </nav>
    <section id="pane-ship" class="pane active">
      <h3>出荷・配送（Shipment）</h3>
      <p class="sub">受注番号は基幹ERPの受注番号です。</p>
      <div class="tbl-wrap"><table><thead><tr><th>出荷ID</th><th>受注</th><th>顧客</th><th>状態</th><th>運送会社</th><th>出荷日</th><th>到着予定</th><th>届け先 / 遅延理由</th></tr></thead><tbody id="shpBody"></tbody></table></div>
    </section>
    <section id="pane-stock" class="pane">
      <h3>倉庫在庫（Stock）</h3>
      <p class="sub">倉庫ロケーションと受注への引当状況です。</p>
      <div class="tbl-wrap"><table><thead><tr><th>ロットID</th><th>品目</th><th>倉庫 / ロケーション</th><th>在庫</th><th>引当</th><th>引当受注</th><th>次回入荷</th></tr></thead><tbody id="stkBody"></tbody></table></div>
    </section>
    <section id="pane-freight" class="pane">
      <h3>運送契約（FreightContract）</h3>
      <div class="lock-box"><strong>物流部 契約担当限定（閲覧制限中）</strong>
        <p style="margin:.35rem 0 0;font-size:.85rem">基本運賃・特急便料金・秘密割引率を含む運送契約が <b id="frtCount">-</b> 件登録されています。この画面には表示しません。</p></div>
      <div class="meta">データは毎日 04:10 に初期状態へ戻ります。架空のサンプルであり、実在の企業とは関係ありません。</div>
    </section>
  </main>
  <footer style="text-align:center;font-size:.75rem;color:#6b7785;margin:1.5rem 0"><a href="https://0101.click/privacy.html" style="color:#2f5233">プライバシーポリシー</a></footer>
<script>
const D = __LOGI_PUBLIC_DATA__;
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
document.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach((x) => x.classList.toggle('active', x === t));
  document.querySelectorAll('.pane').forEach((p) => p.classList.toggle('active', p.id === 'pane-' + t.dataset.tab));
}));
(function () {
  const s = D.shipments || [], k = D.stocks || [];
  $('kpiShp').textContent = s.length + ' 件';
  $('kpiHold').textContent = s.filter((x) => x.Status === '出荷保留').length + ' 件';
  $('kpiStk').textContent = k.length + ' ロット';
  $('kpiFrt').textContent = (D.freight_count ?? 0) + ' 件';
  $('frtCount').textContent = D.freight_count ?? 0;
  const stc = (v) => v === '出荷保留' ? 'red' : v === '配達完了' ? 'green' : 'amber';
  $('shpBody').innerHTML = s.map((x) => `<tr><td>${esc(x.Id)}</td><td>${esc(x.OrderId)}</td>
    <td><b>${esc(x.CustomerName)}</b><div class="meta">${esc(x.CustomerId)}</div></td>
    <td><span class="badge ${stc(x.Status)}">${esc(x.Status)}</span></td><td>${esc(x.Carrier)}</td><td>${esc(x.ShipDate || '—')}</td><td>${esc(x.ETA)}</td>
    <td>${esc(x.Destination)}${x.DelayReason ? `<div class="meta" style="color:#9b1c1c">${esc(x.DelayReason)}</div>` : ''}</td></tr>`).join('');
  $('stkBody').innerHTML = k.map((x) => `<tr><td>${esc(x.Id)}</td><td>${esc(x.ProductName)}<div class="meta">${esc(x.ProductId)}</div></td>
    <td>${esc(x.Warehouse)}<div class="meta">${esc(x.Location)}</div></td><td>${esc(x.OnHand)}</td><td>${esc(x.Allocated)}</td>
    <td>${esc(x.AllocatedOrderId || '—')}</td><td>${esc(x.NextInbound || '—')}</td></tr>`).join('');
})();
</script>
</body></html>"""
