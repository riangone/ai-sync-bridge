# AI-Sync Bridge 客户内网 FDE 驻场交付指南

本手册面向 **Forward Deployed Engineer (FDE)**，覆盖从联网准备机打包离线交付物，到客户空气隔离内网（Air-Gapped）安装、Onboarding 配置、ACL 与审计验收、最终交接运维的完整标准化流程。

---

## 一、交付架构与安全基线

1. **非侵入对接**：Bridge 通过只读 SQL / 文件 / HTTP List 连接器同步数据，通过反向代理（Caddy / Nginx / `aisb-embed-host`）外挂 AI 侧边栏，**不修改客户旧系统源代码**。
2. **安全默认配置**：
   - 容器以非 root 用户 `aisb`（UID `10001`）运行，禁用提权（`no-new-privileges:true`）。
   - `bridge.yaml` 以只读方式挂载（`:ro`），所有密钥/口令/DSN 仅通过 `.env` 的 `${ENV_VAR}` 注入。
   - 服务默认仅绑定 `127.0.0.1`（`5011` / `5010`），由客户既有 TLS 网关或内网反向代理统一终止 HTTPS。
   - 持久化状态（SQLite 文档索引、同步游标、SHA-256 哈希链审计日志、A2A 治理状态）集中在 `/data` 卷。

---

## 二、Day 0：在联网准备机构建离线交付包

在具备外网（及 Docker 环境，如需打包镜像）的准备机执行：

```bash
# 1. 仅校验清单（无网演练）
./deploy/build-offline-kit.sh --dry-run

# 2. 打包源码 + Python 离线 wheels（推荐 venv 或客户机离线 docker build）
./deploy/build-offline-kit.sh --with-wheels

# 3. 如需连同 Docker 镜像一起打包（目标架构需与准备机一致，通常 x86_64）
./deploy/build-offline-kit.sh --with-wheels --with-docker-image --output ./dist
```

生成产物位于 `dist/`：
- `aisb-offline-kit-<version>.tar.gz`
- `aisb-offline-kit-<version>.tar.gz.sha256`

将该压缩包与 `.sha256` 文件通过客户安全摆渡通道传入内网服务器。

---

## 三、Day 1：客户内网服务器离线安装

### 1. 校验并解压

```bash
sha256sum -c aisb-offline-kit-<version>.tar.gz.sha256
tar -xzf aisb-offline-kit-<version>.tar.gz
cd aisb-offline-kit-<version>
```

### 2. 一键安装（二选一）

#### 方式 A：Docker Compose 部署（推荐）

```bash
./install-offline.sh --mode docker
```

安装脚本会自动完成：
1. 校验包内 `SHA256SUMS` 完整性。
2. 幂等初始化 `deploy/.env` 与 `deploy/config/bridge.yaml`（**绝不覆盖已有客户配置**）。
3. 加载 `images/*.tar.gz` 镜像，或利用本地 `wheels/` 离线执行 `docker build`。
4. 启动 `aisb-bridge` 容器（监听 `127.0.0.1:5011`）。

> 若需启用可选的零侵入侧边栏反向代理容器 `aisb-embed-host`：
> 在 `deploy/.env` 配置 `AISB_UPSTREAM_URL` 后执行：
> `docker compose -f deploy/docker-compose.customer.yml --profile embed up -d`

#### 方式 B：离线 Python venv + systemd 部署

```bash
./install-offline.sh --mode venv
```

安装脚本会利用 `wheels/` 离线创建 `ai-api-server/.venv`，并生成 `deploy/aisb-bridge.service` systemd 单元模板，按提示安装并 `systemctl enable --now aisb-bridge`。

---

## 四、Onboarding 向导配置与试跑

1. 使用客户准备好的管理员密钥配置 `.env` 中的 `AISB_ADMIN_KEY`（或 `AISB_BRIDGE_ADMIN_KEY`），并确保客户只读数据库连接串（如 `LEGACY_DB_DSN`）仅存在于 `.env`。
2. 在安全内网打开 Onboarding 向导（或从准备环境导出交付包）：
   - **Step 1–3**：选择连接器（`sql` / `file` / `http_list`），执行 `Probe` 探测表/列，配置主键、正文与 ACL 字段（`tenant` / `roles` / `depts`）。
   - **Step 4–5**：使用 `Preview` 与 `Dry-Run` 对比不同角色（如営業・経理・人事・別テナント）的可见文档数，确认跨租户/跨部门隔离无误（此阶段不会污染生产索引）。
   - **Step 6（ZIP 交付包下载）**：点击下载 `aisb-deploy-<slug>.zip`，内含：
     - `bridge.yaml`（保留 `${ENV_VAR}` 占位符，不含明文密钥）
     - `docker-compose.yml`（按向导参数生成并经安全转义，只读挂载 `./bridge.yaml:ro`）
     - `.env.example`（自动提取 `bridge.yaml` 中引用的所有 `${VAR}` 变量清单）
     - 网关片段（`Caddyfile.snippet` / `nginx.conf.snippet` / `start_embed.sh` 等）
     - `verify.sh`（现场快速验收脚本）
     - `README_DEPLOY.md`
3. 将生成的 `bridge.yaml` 放入 `deploy/config/bridge.yaml`（或替换到目标目录），更新 `.env` 后重启服务使配置生效。

---

## 五、现场验收（ACL & 审计哈希链）

在客户服务器上执行零依赖验收脚本（仅依赖 `bash` + `curl` + `python3`）：

```bash
# Docker 模式（自动读取 deploy/.env 中的端口与 AISB_ADMIN_KEY）
./verify-deployment.sh

# 或显式指定地址与管理员密钥
./verify-deployment.sh --url http://127.0.0.1:5011 --admin-key "$AISB_ADMIN_KEY"
```

验收脚本依次检查：
1. **Step 1**：`GET /api/health` 返回 HTTP 200 且 `status=ok`。
2. **Step 2**：`GET /api/bridge/status` 展示已加载 `sources` 与当前 `indexed_docs` 索引文档数。
3. **Step 3**：安全边界探针 — 未认证 `POST /api/bridge/sync` 必须返回 `401` 或 `403`。
4. **Step 4**：审计日志哈希链 — 调用 `GET /api/bridge/audit/verify` 确认 `ok=true` 且链条未被篡改。

全部输出 `RESULT: PASS`（退出码 `0`）即达到上线标准。

---

## 六、交接与日常运维

- **全量/增量手动同步**：
  ```bash
  curl -fsS -X POST http://127.0.0.1:5011/api/bridge/sync \
    -H "X-AISB-Key: ${AISB_ADMIN_KEY}"
  ```
- **数据备份**：
  - Docker 模式定时备份持久化卷 `aisb_data`（`/data/bridge_*.db` 与 `/data/aisb_*.db`）。
  - venv 模式备份 `ai-api-server/data/` 与 `config/bridge.yaml`、`.env`（加密保管）。
- **密钥轮换**：在 `bridge.yaml` 的 `auth.api_keys` 中配置新旧两把 `${ENV_VAR}` 密钥，更新 `.env` 重载后再下线旧密钥。
- **故障排查**：
  - Docker 日志：`docker compose -f deploy/docker-compose.customer.yml logs -f aisb-bridge`
  - 若 `AISB_AI_PROVIDER=mock`：检索与 ACL 过滤正常可用，回答生成会使用降级模板；切换至内网 vLLM/Ollama/OpenCode 后需重启服务并重新验证 `/api/health`。
