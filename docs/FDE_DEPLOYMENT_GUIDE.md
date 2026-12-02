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
- **数据备份**：bridge store（索引、审计、A2A、巡检）由内置定时备份负责，配置方法和恢复步骤见第十节。
  - 另外需要备份 `config/bridge.yaml`、`.env`（加密保管）。Docker 模式下 `aisb_data` 卷中的 `/data/aisb_*.db`（演示业务数据）照旧备份。
- **密钥轮换**：在 `bridge.yaml` 的 `auth.api_keys` 中配置新旧两把 `${ENV_VAR}` 密钥，更新 `.env` 重载后再下线旧密钥。
- **故障排查**：
  - Docker 日志：`docker compose -f deploy/docker-compose.customer.yml logs -f aisb-bridge`
  - 若 `AISB_AI_PROVIDER=mock`：检索与 ACL 过滤正常可用，回答生成会使用降级模板；切换至内网 vLLM/Ollama（`AISB_AI_PROVIDER=vllm|ollama` + `AISB_LLM_*`，见第七节）后需重启服务，并先用 `scripts/check_llm.py` 确认连通。


---

## 七、现场工作流（第 1〜5 天的推荐顺序）

> 以下工具都只做**只读**访问；除第 5 步外不会写入正式索引。

### 1. 接入内网 LLM（可选，完全断网时必做）

```bash
# deploy/.env
AISB_AI_PROVIDER=vllm                         # 或 ollama / openai_compat（同一实现，名字只用于状态和审计）
AISB_LLM_BASE_URL=http://10.0.0.5:8000/v1     # Docker 内访问宿主机的 Ollama: http://host.docker.internal:11434/v1
AISB_LLM_MODEL=Qwen/Qwen2.5-7B-Instruct
AISB_LLM_EMBED_MODEL=                         # 留空 = 伪向量 + BM25（只有对话模型也能检索）

# 启动服务前确认连通、延迟与向量维度
cd ai-api-server && .venv/bin/python scripts/check_llm.py
```

向量模型调用失败时会直接报错（同步失败），**不会**悄悄退回伪向量，避免索引里混入不同维度的向量。

### 2. 生成数据字典与术语表草稿（方案 7）

```bash
.venv/bin/python scripts/gen_data_dictionary.py --profile config/bridge.yaml \
    --source-dir /mnt/customer_src --out ./dd       # --source-dir 可选：COBOL/VB/SQL 源码（自动识别 cp932/EUC-JP）
```

产出 `dd/data_dictionary.md`（各列统计、代码值及件数、在旧源码中的出现位置 file:line）与 `dd/glossary_draft.yaml`。
人名/地址/备注类列不输出值。加 `--llm` 时**只把代码值列表**发给 LLM 生成别名候选（不发送行数据），候选必须与业务人员确认后再启用。

### 3. 写术语表与定型查询（方案 3）

- `glossary:` 每组第一个词是数据中的实际值，其后是用户的说法（如 `[キャンセル, 取り消し, 中止]`）。
- `queries:` 声明需要日期比较、排序、汇总、全量列表的问题。AI 只选择 id 和参数，参数按类型/选项校验；ACL 在过滤与汇总**之前**逐行生效；每次执行写入审计 `query.run`。
- 执行时每次通过连接器只读全量读取该实体（尚未把条件下推到 SQL），大表请先在视图/`query:` 中缩小范围。

### 4. 用客户自己的问题评测

按 `ai-api-server/evals/README.md` 的规则写 20〜40 个真实问题（每题写 `rule` 和提问者 `who`，期望文档必须对提问者可见；含"无权限应返回 0 件"的题）。
先放进确认用数据集测一次，再调整术语表，避免只对开发集过拟合。

```bash
.venv/bin/python scripts/eval_bridge.py --profile config/bridge.yaml --dataset my_gate.json --verbose
.venv/bin/python scripts/eval_queries.py --profile config/bridge.yaml --dataset my_structured.json
```

### 5. 交付给使用者：侧边栏 / MCP

- 侧边栏：`aisb-embed-host`（反向代理外挂，旧系统零改动）。
- MCP（Claude Desktop / IDE）：`python -m app.mcp_server`，环境变量 `AISB_BRIDGE_URL` 与**使用者本人**的 `AISB_BRIDGE_KEY`。
  只提供 4 个只读工具（检索 / 回答 / 定型查询一览 / 执行），权限、审计、频率限制全部在服务端生效。

### 6. 生产加固：SSO / PII / 定时巡检

**接入企业 SSO（OIDC）**：支持 Entra ID / Okta / Keycloak 等 IdP 签发的 RS256 / ES256 / PS256 JWT，按 `kid` 从 JWKS 取公钥，密钥轮换时自动重新拉取（同一未知 `kid` 30 秒内最多重拉一次）。IdP 暂时不可用时继续使用已缓存的公钥。`exp` 为必填项，`iss` 和 `aud` 只要配置了就会严格校验。

```yaml
auth:
  mode: oidc
  oidc:
    issuer: https://login.microsoftonline.com/<tenant-id>/v2.0
    audience: api://aisb
    # jwks_uri: ...            # 省略时通过 issuer 的 /.well-known/openid-configuration 自动发现
    # jwks: {keys: [...]}      # 完全离线：直接内嵌 JWKS，不发起任何网络请求
    algorithms: [RS256]        # 默认 [RS256, ES256]；none 一律拒绝
    roles_claim: roles         # Keycloak 填 realm_access.roles（支持点号路径）
    tenant_claim: tid
```

> 旧配置 `hs256_secret` 仍然可用（会自动允许 HS256），但仅建议在内部网关签发 token 时使用。

**Keycloak 接入（已在真实 Keycloak 26 上做端到端验证，CI 任务 `oidc-keycloak`）**：

```yaml
auth:
  mode: oidc
  oidc:
    issuer: https://<kc-host>/realms/<realm>
    audience: aisb-api                 # 必须在 Keycloak 侧加 Audience mapper，否则 token 没有 aud，会被 401 拒绝
    algorithms: [RS256, ES256]
    user_claim: preferred_username     # 默认 sub（Keycloak 的 sub 是 UUID，审计中不易读）
    roles_claim: realm_access.roles    # realm 角色；客户端角色用 resource_access.<client>.roles
    tenant_claim: tenant               # User Attribute mapper（单值）
    depts_claim: depts                 # User Attribute mapper（Multivalued = ON）
```

Keycloak 侧需要做三件事（参考 `ops/keycloak/realm-aisb-test.json`）：
1. 客户端添加 **Audience** mapper（Included Custom Audience = `aisb-api`，Add to access token = ON）。
2. 添加 `tenant` / `depts` 两个 **User Attribute** mapper。Keycloak 24 及以上版本默认会丢弃 user profile 未声明的属性，所以要么在 Realm settings → User profile 中声明这两个属性，要么把 Unmanaged attributes 设为 Enabled。
3. 管理员用户分配 realm 角色 `bridge_admin`。

验证命令：`ops/keycloak/run-test-idp.sh`，然后在 `ai-api-server` 目录执行 `AISB_KEYCLOAK_TEST_URL=http://127.0.0.1:18080 pytest tests/test_oidc_keycloak_live.py`。覆盖 discovery、RS256 和 ES256、嵌套 claim 映射、管理员门禁、文档 ACL、审计 actor、audience 和 issuer 不符时的拒绝、篡改 token 的拒绝，以及不重启进程完成密钥轮换。

**PII 脱敏**：

```yaml
pii:
  mask_llm: true     # 送给 LLM 前做可逆脱敏，拿到回答后还原（旧配置 answer.mask_pii 同样有效）
  mask_mcp: true     # /mcp 的 tools/call 结果在返回前做不可逆脱敏
  mask_a2a: true     # 返回给 Peer Agent 的 A2A 消息和成果物在发出前做不可逆脱敏
  fields: [customer_name, contact_name, address]   # 结构化数据中按列名整列脱敏
```

可识别：邮箱、日本电话（含全角）、信用卡号（Luhn 校验）、My Number（校验位，或带“個人番号”标签）、邮编（带 `〒` 或标签）、住址（都道府县开头，且含市区町村和门牌号；或带“住所”标签）、姓名（带标签，或后接 様/さん/殿/氏）。`audit_id`、`trace_id`、`messageId` 等 ID 类字段不做脱敏。

**定时巡检**：巡检草稿保存在 Bridge SQLite（`a2a_patrol_drafts`），重启后不丢失。多 worker 部署时通过 DB 租约保证同一时刻只有一个进程执行巡检；如果已有相同条件的待审批草稿，不会新建，只更新件数和证据。

```yaml
patrol:
  schedules:
    - id: overdue_ar_hourly
      query_id: overdue_ar
      interval_sec: 3600        # 最小 60
      threshold_rows: 1
      proposed_action: create_followup
      run_as: {user_id: "system:patrol", tenant: acme, roles: [bridge_admin]}
```

执行状态可通过 `GET /api/a2a/patrol/schedules` 查看，审批走 `POST /api/a2a/patrol/drafts/{id}/decision`。

### SQL 增量同步与物理删除

`watermark` 模式下，每次增量同步会额外只读主键列做对账，旧库中被物理删除的行会从索引删除（`options.reconcile_deletes`，默认开启）。
超大表可关闭，改用 `full_every` 或逻辑删除列。

## 八、HTTP MCP 接入与部署 profile（P1）

### 8.1 远程 MCP 客户端（IDE / Agent）接入 `/mcp`
- 传输：MCP 2025-06-18 Streamable HTTP（仅 JSON 响应，不提供服务端 SSE 流；`GET` 带 `Accept: text/event-stream` 返回 405）。
- 认证：与 `/api/bridge/*` 相同（api_key / trusted_header / oidc），Peer Agent key 一律 403。
- 会话：`initialize` 响应头返回 `Mcp-Session-Id`（HMAC 签名、绑定 tenant+user、默认 24h）。无效/过期 → 404，客户端应重新 `initialize`。
- 浏览器来源：带 `Origin` 的请求必须在白名单内，否则 403（防 DNS rebinding）。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `AISB_MCP_ALLOWED_ORIGINS` | 沿用 `AISB_CORS_ORIGINS` | 逗号分隔 |
| `AISB_MCP_SESSION_SECRET` | 自动生成到 `data/.mcp_session_key` | 多台机器负载均衡时需显式设置同一值 |
| `AISB_MCP_SESSION_TTL` | `86400` | 秒 |
| `AISB_MCP_REQUIRE_SESSION` | `false` | `true` 时除 `initialize` 外必须带会话 ID |

### 8.2 部署 profile（同一代码、多种部署形态）
部署差异（端口、实例名、公开路径）不再直接改工作区，而是写在 `ops/deploy/<name>.env`（入库、不含密钥）：

```bash
echo a2a-live > ops/deploy/ACTIVE                 # 选择 profile（gitignore）
pm2 start ecosystem.config.js && pm2 save          # 所有进程注入 profile 中的变量
python3 ops/deploy/render_landing.py --profile a2a-live   # 生成 landing/_site/（按公开路径改写链接）
```

不设置 profile 时即为标准构成（ERP 5010/5011、CRM 5020/5021、物流 5030/5031、landing 挂根路径），与以前完全一致。

## 九、pgvector 向量后端与 A2A 互通验证

**pgvector（文档超过 1 万件时）**

```bash
pip install "psycopg[binary]==3.3.9"           # 可选依赖，未安装时自动降级
export AISB_VECTOR_BACKEND=pgvector
export AISB_PGVECTOR_DSN=postgresql://aisb:***@db:5432/aisb
export AISB_PGVECTOR_TABLE=aisb_vectors         # 可选，表名前缀
```

- 多个 Bridge（ERP / CRM / 物流）可以共用同一个库：每个 Bridge 有独立的 namespace，默认由 store 路径推导，也可以在 profile 里用 `retrieval.namespace` 显式指定。
- 表按 embedding 维度分开（`aisb_vectors_d768` 等），并自动创建 HNSW（cosine）索引。更换 embedding 模型后，旧维度里本 namespace 的行会被清掉。
- Bridge 启动时会先清空本 namespace，再全量重建索引，已删除文档不会残留。
- PostgreSQL 连接不上时，按 `sqlite-vec → ann → brute-force` 自动降级，不影响启动。
- 集成测试：`AISB_PGVECTOR_TEST_DSN=... pytest tests/test_pgvector_live.py`（CI 使用 `pgvector/pgvector:pg16` 服务容器）。

**A2A 互通（官方 a2a-sdk 1.3.1）**

```bash
ops/a2a-interop/run.sh --fixture                # 双向验证，不需要 secrets（CI 同款）
ops/a2a-interop/run.sh http://127.0.0.1:5021    # 对线上 CRM Bridge 做 SDK 客户端方向验证
```

## 十、可运维性：指标 / trace-id / 备份恢复 / 审计链定期校验

### 10.1 `/metrics`（Prometheus）
- 访问限制：本机直连（不带 `X-Forwarded-*`），或带 `X-AISB-Admin-Key`，或带 `Authorization: Bearer $AISB_METRICS_TOKEN`（用于其他主机上的 Prometheus）。经 Caddy 转发的公网请求一律返回 403。
- 主要指标：`aisb_http_requests_total{method,route,status}`、`aisb_http_request_duration_seconds`（`route` 取路由模板，避免序列数无限增长）、`aisb_audit_events_total{kind}`、`aisb_audit_chain_ok`、`aisb_backup_last_success_timestamp_seconds`、`aisb_patrol_drafts{status}`。
- 不引入新依赖（离线安装包不需要增加 wheel）。抓取配置和告警规则在 `ops/prometheus/`，用 `promtool test rules` 做单元测试，CI 任务为 `prometheus-rules`。

### 10.2 trace-id
- 每个请求都有一个 128bit 的 trace-id。如果请求带了合法的 W3C `traceparent` 就沿用，否则新生成；响应头返回 `X-Trace-Id` 和 `traceparent`。
- 同一个 trace-id 会出现在：该请求的日志（`[trace=…]` 前缀）、审计记录的 `detail.trace_id`、由该请求发起的 A2A 调用（对方 Bridge 的审计中 `ref` 字段相同）。排查时用 trace-id 一条线串起来。
- `X-Request-ID` 只原样回显，不作为 trace-id。trace-id 在 A2A 链路追踪中被当作"只有发起人知道的值"，不能让外部指定。

### 10.3 定时备份（附恢复验证）
```yaml
ops:
  backup: {dir: /var/backups/aisb, interval_sec: 86400, keep: 14}   # 也可以只设置环境变量 AISB_BACKUP_DIR
  audit_verify: {interval_sec: 3600, full_every_sec: 86400}         # 默认开启；设为 0 关闭
```
- 每次备份：用 SQLite 在线备份 API 复制数据库，然后对副本跑 `integrity_check` 和审计链校验，**校验通过才写入** `*.db.gz` 和 `.sha256`，文件权限 600。校验不通过时不保留该副本，记一条 `ops.backup.failed`，15 分钟后重试。
- 多 worker 或多进程部署时，通过 DB 租约保证只有一个实例执行。执行结果写在 `ops_state` 表，任何一个 worker 的 `/metrics` 看到的都是同一个结果。

**恢复步骤**（会覆盖线上数据，务必先停服）：
```bash
cd ai-api-server
.venv/bin/python -m app.bridge.maintenance restore-check /var/backups/aisb/bridge_erp-20261202T000000Z.db.gz  # 只做验证，不改动线上
pm2 stop aisb-api-erp                                     # 或 docker compose stop
mv data/bridge_erp.db data/bridge_erp.db.broken; rm -f data/bridge_erp.db-wal data/bridge_erp.db-shm
.venv/bin/python -m app.bridge.maintenance restore /var/backups/aisb/bridge_erp-….db.gz --to data/bridge_erp.db
pm2 start aisb-api-erp
```
`restore` 会先校验再解压，目标文件已存在时拒绝执行，防止误覆盖正在运行的数据库。

### 10.4 审计哈希链定期校验
- 每小时做一次增量校验（只校验上次检查点之后新增的记录），每天做一次全量校验（能发现对历史记录的篡改）。如果增量校验不一致，会自动改做全量校验，以区分"合法的 `audit.rebase`（删除敏感字段后重建链）"和真正的篡改。
- 链断裂时：`aisb_audit_chain_ok=0`，记录一条 `CRITICAL` 日志，并触发 `AisbAuditChainBroken` 告警。手动检查：`python -m app.bridge.maintenance verify --db data/bridge_erp.db`，返回值 1 表示断裂，并给出断裂位置 `broken_at_seq`。


### 10.5 `/mcp`・`/a2a` 的限流与配额（按租户 / 按对方 Agent）
目的：防止 Agent 失控或被滥用，把背后的老系统压垮。实现在 `ai-api-server/app/bridge/quota.py`。

```yaml
limits:
  enabled: true
  day_tz: Asia/Tokyo                 # 日配额的切日时区（默认 Asia/Tokyo；没有 tzdata 时退回 UTC）
  defaults:                          # 未单独配置的主体使用；不写则用内置默认值，0 = 不限制
    mcp: {tenant: {per_min: 120, per_day: 10000}}
    a2a: {tenant: {per_min: 600}, peer: {per_day: 20000}}
  tenants:
    acme: {mcp: {per_min: 30, per_day: 1000}}   # 只写的字段覆盖 defaults，其余沿用
  peers:
    crm: {a2a: {per_day: 5000}}
```

| 入口 | 计数主体 | 每分钟（`per_min`） | 每日（`per_day`） |
|---|---|---|---|
| `POST /mcp` | 租户（`Principal.tenant`，没有租户时记为 `_none`） | JSON-RPC request 条数（批量按条计，notification 不计） | 只计 `tools/call`（真正访问老系统的调用） |
| `POST /a2a`、`/a2a/push` | 租户 + 对方 Agent（由 key → `inbound_user_id` 确定） | 每次调用计 1 | 只计 `SendMessage` / `SendStreamingMessage`（0.3 版为 `message/send` / `message/stream`） |

- **全部主体都通过才扣减**：比如对方 Agent 的日配额用完了，这次被拒绝的调用不会扣租户的额度。
- 每分钟限流按进程计（PM2 每个进程一个 worker）；日配额存在 SQLite `usage_quota` 表，多 worker 共享，重启后不丢。超过 35 天的统计数据在切日时自动清理。
- 对方 Agent 原有的 `rate_per_min`（Peer 治理策略，可以在页面上改）继续生效，和这里的限制叠加。
- 超限时返回 HTTP 429，带 `Retry-After`（日配额时为距离切日的秒数）、`X-RateLimit-Scope: <kind>;<per_min|per_day>` 和 `X-RateLimit-Limit`。`/mcp` 的响应体是 JSON-RPC 错误 `-32029`，`error.data` 中包含 `scope/kind/subject/limit/retry_after`。
- 每次拒绝都记一条审计 `limit.rejected`。同一主体、同一类拒绝每分钟最多记 1 条，避免被刷请求时审计链被撑大。
- 热重载：`reload_sources` 的配置里带 `limits:` 时立即生效；配置不合法会直接报错，保留原配置。

**观察**
- 指标：`aisb_limit_decisions_total{surface,kind,subject,result=allowed|rate_limited|quota_exceeded}`、`aisb_quota_used_today`、`aisb_quota_limit_per_day`、`aisb_quota_rejected_today`。`subject` 最多 200 个，超出部分合并为 `_other`。
- 告警：`AisbQuotaNearlyExhausted`（日配额用量超过 80%）、`AisbLimitRejectSpike`（10 分钟内被拒绝超过 100 次）。
- 运维 API：`GET /api/ops/limits[?day=YYYY-MM-DD]`（需要本机直连或 `X-AISB-Admin-Key`），返回当前生效的上限，以及各租户、各对方 Agent 的用量和拒绝次数。
