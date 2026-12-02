// AI-Sync 全サービスの pm2 定義。サーバー再起動後も `pm2 resurrect`(systemd pm2-ubuntu)で自動復帰させる。
// 起動: pm2 start ecosystem.config.js && pm2 save
const fs = require("fs");
const path = require("path");
const ROOT = __dirname;

// 配備プロファイル: 同じリポジトリを複数の構成(標準 / 同一ドメインに並べる A2A 版 等)で動かすための差分。
// 選び方: 環境変数 AISB_DEPLOY_PROFILE、無ければ ops/deploy/ACTIVE(gitignore、1行でプロファイル名)。
// 中身は ops/deploy/<name>.env(KEY=VALUE、秘密は書かない。秘密は ops/secrets/ 側)。
// 以前は配備ごとの差分を作業ツリーで直接書き換えており、`git checkout .` 一発で本番が壊れる状態だった。
function loadDeployProfile() {
  let name = process.env.AISB_DEPLOY_PROFILE || "";
  const activeFile = path.join(ROOT, "ops", "deploy", "ACTIVE");
  if (!name && fs.existsSync(activeFile)) name = fs.readFileSync(activeFile, "utf8").trim();
  if (!name) return { name: "", env: {} };
  if (!/^[A-Za-z0-9_-]+$/.test(name)) throw new Error(`invalid deploy profile name: ${name}`);
  const file = path.join(ROOT, "ops", "deploy", `${name}.env`);
  if (!fs.existsSync(file)) throw new Error(`deploy profile not found: ${file}`);
  return { name, env: parseEnv(fs.readFileSync(file, "utf8")) };
}

function parseEnv(text) {
  const env = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const m = line.match(/^([A-Z_][A-Z0-9_]*)=(.*)$/);
    if (!m) throw new Error(`bad line in deploy profile: ${raw}`);
    let v = m[2];
    // 'single' はそのまま(JSON を書くため)、"double" は外側の引用符だけ外す
    if ((v.startsWith("'") && v.endsWith("'")) || (v.startsWith('"') && v.endsWith('"'))) v = v.slice(1, -1);
    env[m[1]] = v;
  }
  return env;
}

const profile = loadDeployProfile();
const P = profile.env;

// 公開するデモは ERP と、ERP と A2A で連携する CRM・物流(2026-11)。dealer / realestate / koseki / nenkin は
// 一時的に公開を止めたのではなく、スコープを絞るために撤去した。コードは
// demo-legacy-system-* に残っているが、pm2 定義・Caddy・landing からは外している。
// CRM は 5020/5021 を使う(旧 dealer の番号。dealer の Caddy 経路は撤去済み)。
// 3つとも start.sh 経由(aisb_embed.host で AI サイドバーを外付け。旧システムのコードは無改造)。A2A キーは画面プロセスには渡さず、
// ai-api-server/start-*.sh が自分に必要なキーだけを ops/secrets/a2a.env から読む。
const demos = [
  // name は pm2 のプロセス名。並行配備では旧版と名前が衝突しないよう ERP 側だけ変えられる(例: erp-a2a)
  { name: P.AISB_ERP_PM2_NAME || "erp", apiScript: "start-erp.sh", dir: "demo-legacy-system", script: "start.sh" },
  { name: "crm", apiScript: "start-crm.sh", dir: "demo-legacy-system-crm", script: "start.sh" },
  // 3つ目: 物流・倉庫管理(2026-11-26)。ERP とだけ直接つながり、CRM の依頼は ERP の中継で縮退して受ける
  { name: "logistics", apiScript: "start-logistics.sh", dir: "demo-legacy-system-logistics", script: "start.sh" },
];

const apps = [
  // opencode serve(127.0.0.1:4096) は pm2 では管理しない。2026-10-26 のリモートコマンド実行インシデントを受け、
  // 専用ユーザー + systemd サンドボックス(ops/opencode/aisync-opencode.service)で動かす。
  // 導入/設定反映: sudo ops/opencode/install.sh
];

for (const d of demos) {
  // レガシーデモ本体。main.py の __main__ は reload=True なので使わず uvicorn を直接起動する。
  apps.push({ name: `aisync-demo-${d.name}`, cwd: path.join(ROOT, d.dir), script: d.script, interpreter: "bash" });
  // AI API インスタンス。AISB_INSTANCE 等は start-*.sh 側で設定される(DB 混線防止)。
  apps.push({
    name: `aisync-api-${d.name}`,
    cwd: path.join(ROOT, "ai-api-server"),
    script: d.apiScript,
    interpreter: "bash",
  });
}

module.exports = {
  apps: apps.map((a) => ({
    autorestart: true,
    max_restarts: 20,
    restart_delay: 3000,
    ...a,
    env: { ...(profile.name ? { AISB_DEPLOY_PROFILE: profile.name } : {}), ...P, ...(a.env || {}) },
  })),
};
