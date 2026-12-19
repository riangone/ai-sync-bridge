# AI-Sync Bridge 设计思路与架构文档

> 本文档基于最新代码库整理，系统阐述 **AI-Sync Bridge** 的核心设计哲学、整体架构、关键子系统实现思路以及安全与工程边界。

---

## 1. 项目定位与核心设计哲学

**AI-Sync Bridge** 是一个面向存量/遗留业务系统（Legacy Systems）的 AI 接入与检索增强（RAG）中间件平台。其核心目标是在**不改造原业务系统代码与数据库结构**的前提下，将分散在 API、数据库和批处理文件中的业务数据安全地同步至 AI 侧，并严格在用户权限范围内提供混合检索、受控问答与可审计追踪能力。

整个代码库围绕以下五项核心设计原则展开：

1. **零侵入接入（Non-Invasive Integration）**
   - 数据侧：仅通过只读连接（HTTP 列表 API、只读 SQL SELECT、固定长/CSV 导出文件）获取数据，原系统无需感知 Bridge 的存在。
   - 界面侧：通过 Starlette HTML 注入中间件（`aisb_embed`）或 Chrome 扩展将 AI 侧边栏动态挂载到遗留页面上，原页面模板与路由保持零修改。
2. **权限优先、默认拒绝（ACL-First & Default Deny）**
   - 所有检索与生成操作均以调用主体（`Principal`）为前提，严格执行 `tenant`（租户强制隔离，管理员不可越境）、`roles`（角色交集）、`depts`（部门隔离）三维校验。
   - 权限过滤必须在向 LLM 提交上下文之前完成，绝不依赖 LLM 自身过滤敏感信息。
3. **声明式配置与业种解耦（Declarative & Domain-Agnostic）**
   - 核心引擎不包含特定行业的硬编码逻辑。数据源、字段映射、ACL 规则、角色视图全部通过導入先的 `bridge.yaml` 声明。
   - 路由层通过 `app/domains.py` 明确划分 `CORE_ROUTERS`（核心通用能力）与 `DOMAIN_ROUTERS`（特定行业扩展）。
4. **Fail-Loud 与多层次安全防御（Defense in Depth）**
   - AI 调用异常统一抛出 `AIProviderError` 并由全局异常处理器转换为 HTTP `502`，杜绝将报错信息伪装成正常回答返回给用户（防止“静默损坏”）。
   - 针对公开 Demo 与 LLM 工具调用风险，构建了“沙箱禁用工具 + 工具白名单 + 系统护栏提示词 + 输出正则脱敏”的多层防线。
5. **全链路可审计（Tamper-Evident Auditability）**
   - 数据同步、权限检索、AI 回答均以 SHA-256 哈希链形式写入追加式审计日志，任何篡改或删除均可被 `verify()` 检出。

---

## 2. 整体系统架构

```mermaid
flowchart LR
    subgraph Legacy["存量业务系统 (零改造)"]
        API["只读 HTTP API"]
        DB["遗留 DB (SQLite / ODBC)"]
        File["批处理导出文件 (CP932/CSV)"]
        UI["遗留 Web 页面"]
    end

    subgraph Embed["前端无侵入挂载层"]
        MW["AisbEmbedMiddleware\n(packages/aisb-core)"]
        EXT["Chrome Extension\n(chrome-extension)"]
        UI -.->|动态注入 script| MW
        UI -.->|Content Script| EXT
    end

    subgraph Server["AI API Server (FastAPI - ai-api-server)"]
        direction TB
        Guard["请求限流 / Body 限制 / 运维鉴权"]
        subgraph Bridge["Legacy-to-AI Bridge (app/bridge)"]
            Conn["Connectors\n(http_list / sql / file)"]
            Sync["SyncEngine\n(行级哈希增量同步)"]
            Store["BridgeStore\n(SQLite: 文档/向量/游标)"]
            ACL["PrincipalResolver & ACL"]
            Ret["Retriever\n(ACL前置 + BM25/向量 RRF)"]
            Ans["GroundedAnswerer\n(受控RAG + 会话隔离)"]
            Audit["AuditLog\n(SHA-256 哈希链)"]
        end
        AI["AI Client & AI Guard\n(多Provider抽象 + 安全脱敏)"]
    end

    API & DB & File -->|只读拉取| Conn
    Conn --> Sync
    Sync --> Store
    Sync --> Audit
    MW & EXT -->|REST API| Guard
    Guard --> ACL
    ACL --> Ret
    Store --> Ret
    Ret -->|仅权限内文档| Ans
    Ret --> Audit
    Ans --> AI
    Ans --> Audit
```

### 核心目录职责

| 路径 | 职责说明 |
|---|---|
| `ai-api-server/app/bridge/` | 核心桥接引擎：连接器、增量同步、ACL、混合检索、受控 RAG、防篡改审计链 |
| `ai-api-server/app/services/` | AI Provider 抽象、安全护栏（`ai_guard`）、向量索引抽象、限流及业务服务 |
| `ai-api-server/app/routers/` | FastAPI 路由层，由 `app/domains.py` 按核心/行业域注册 |
| `packages/aisb-core/` | 嵌入式侧边栏中间件（`aisb_embed`）及前后端共享静态资源 |
| `chrome-extension/` | Chrome 扩展形态的侧边栏（与 `aisb-core` 共享原生 JS 模块结构） |
| `demo-legacy-system/` | 制造業 ERP 模拟遗留系统（含 `aisb_profile/bridge.yaml` 与 `demo_roles.py`） |
| `ops/` | 运维脚本与 OpenCode 沙箱配置（`aisync-opencode.json`） |

---

## 3. 核心引擎：Legacy-to-AI Bridge (`app/bridge/`) 设计思路

### 3.1 声明式配置 (`bridge.yaml`)
每个接入目标通过一份 YAML（参考 `demo-legacy-system/aisb_profile/bridge.yaml`）定义：
- `auth`：认证模式（`api_key` / `trusted_header` / `none`）及密钥与主体映射。
- `sources`：数据源列表，声明每个实体的主键（`pk`）、标题（`title`）、检索文本字段（`text`）以及行级/表级 `acl`（支持 `$Department` 等动态字段绑定）。
- `audit` / `answer` / `sync`：控制是否落盘明文问答、默认 `top_k` 及定时同步间隔。

### 3.2 只读连接器 (`connectors/`)
抽象统一 `Connector` 接口，提供三种低侵入接入方式：
- `http_list`：调用现有只读列表接口。
- `sql`：通过只读查询（SQLite / ODBC）直接 `SELECT`。
- `file`：解析夜间批处理导出的定长文本（支持 `cp932` 与字节偏移）或结构化文件。

### 3.3 增量同步引擎 (`sync_engine.py`)
`SyncEngine` 保证了同步的幂等性、低成本与事务一致性：
- **行级内容哈希（Content Hash）**：对 `title + body + acl` 计算内容哈希。若内容哈希与 `embedder_id` 均未变化，则直接跳过，避免重复调用 Embedding API。
- **Spec 指纹校验（`SPEC_CURSOR_KEY`）**：当 `bridge.yaml` 中的 ACL 或字段模板变更时，自动使旧游标失效并触发全量重读，防止残留旧权限数据。
- **事务外计算嵌入**：先在事务外批量完成异步 Embedding 调用，再开启单一数据库事务执行 `upsert_doc`、`delete_doc`、写入 `AuditLog` 并推进游标，避免 AI 网络耗时期间长时间持有 SQLite 写锁。
- **快照删除策略**：仅当连接器返回 `snapshot=True` 时，才将库中存在但本次未出现的文档标记删除，避免增量拉取误删历史数据。
- **实体级故障隔离**：单个实体同步异常仅记录在 `EntitySyncStats.error` 中，不中断其他实体的同步。

### 3.4 访问控制模型 (`acl.py`)
- **主体解析（`PrincipalResolver`）**：支持 `api_key`（推荐，使用 `hmac.compare_digest` 恒定时间比对）、`trusted_header`（信任前置 SSO/网关注入的 `X-AISB-*` 头）和 `none`（匿名，仅可见无 ACL 限制的公开文档）。
- **三维权限判定（`can_read`）**：
  1. `tenant`：文档指定租户时，必须与主体租户严格相等（即使是 `bridge_admin` 也不可跨租户）。
  2. `roles`：文档指定角色列表时，主体角色必须至少命中一个。
  3. `depts`：文档指定部门列表时，主体部门必须至少命中一个（除非主体拥有 `dept:*` 通配角色）。

### 3.5 混合检索与召回保障 (`retriever.py`)
- **ACL 前置过滤与双路径策略**：
  - 当主体可见文档数 `<= exact_threshold`（默认 5000）时，直接对可见集合执行精确余弦计算（`exact-prefilter`），零漏检且零越权。
  - 当可见文档数较大时，先通过向量后端（`sqlite-vec` / `ann` / `brute-force` 三层降级）过采样（`oversample`）召回候选，再进行 ACL 过滤；若过滤后不足 `top_k`，自动回退至精确扫描以保证召回率。
- **BM25 + 向量 RRF 融合**：词法检索（`LexicalIndex`）同样仅在 ACL 允许的文档集合上计算统计量，随后通过倒数排名融合（RRF）合并向量与词法得分。
- **相关性截断**：通过 `min_matched_terms` 和 `min_score_ratio` 过滤噪声文档；若无有效命中，直接返回空集，避免无意义的 LLM 调用。
- **嵌入模型切换自动追平**：应用启动时（`app/main.py`）检测库中是否存在其他 `embedder_id` 的旧向量，若存在则在后台异步触发 `bridge.reembed_stale()`，防止新旧向量混用导致检索静默失效。

### 3.6 权限内受控生成 (`answerer.py`)
`GroundedAnswerer` 强制执行五项不变量：
1. **严格上下文边界**：仅将 `Retriever` 返回的权限内文档封装在 `<documents>` 标签中传入，并对文档内的 `<`、`>` 进行全角转义（`_clean`），防止文档内容伪造闭合标签实施提示词注入。
2. **零文档短路**：检索命中 0 篇时，直接返回定型提示语，不调用 LLM，杜绝模型凭空捏造。
3. **会话历史隔离（`_HistoryStore`）**：采用内存 LRU 缓存，键为 `(tenant, user_id, session_id, client)`。匿名访问额外按客户端标识隔离，切换主体时不会发生历史记录串扰。
4. **引用编号校验**：通过正则提取回答中的 `[n]`，自动剔除超出传入文档数量范围的幻觉引用。
5. **审计关联**：每次回答均记录 `rag.answer`，并与对应的 `retrieval` 审计记录关联。

### 3.7 防篡改审计链 (`audit.py`)
- 每条记录的 `hash = sha256(prev_hash + canonical_json(body))`，首条记录以 64 位 `"0"`（`GENESIS`）起链。
- `verify()` 顺序遍历全表重算哈希，可精确定位首个被篡改或删除的 `seq`。
- `rebase_redacting()` 支持在合规脱敏场景下清除指定字段并重算整条链，同时在链上追加 `audit.rebase` 记录保留旧链头哈希与脱敏原因，确保变更对外部审计方透明。

---

## 4. 前端无侵入集成架构 (`packages/aisb-core/` & `chrome-extension/`)

为了同时支持“服务端统一嵌入”和“浏览器端按需挂载”两种交付形态，前端采用**无构建工具（Zero-Build）的纯原生 JS 模块化架构**：

- **统一加载顺序**：`shared/`（`config-base` → `dom-base` → `api-base` → `ui-base` → `auto-input-engine`）→ `modules/panel-*.js`（各功能面板向 `window.AISB.panels` 自注册）→ `modules/bootstrap.js`。
- **服务端零侵入注入（`AisbEmbedMiddleware`）**：
  - 拦截 HTML 响应，在 `</body>` 前动态插入 `<script defer>` 标签群，不修改遗留系统的任何路由与模板。
  - 支持通过 `/aisb-embed/admin` 运行时热开关，无需重启服务。
  - 支持通过请求头 `X-Forwarded-Prefix` 动态拼装静态资源与 API 路径，无缝兼容独立子域名与反向代理子路径部署。
  - 支持通过 `EmbedProfile.extra_modules` 按行业/项目动态插入专属面板。

---

## 5. AI 服务抽象与安全防线

### 5.1 多 Provider 抽象与 Fail-Loud 机制
- `app/config.py` 与 `app/services/ai_client.py` 统一封装 `mock`、`opencode`、`antigravity`、`openai`、`gemini` 五种后端。
- 所有未由业务层主动降级处理的 AI 异常统一抛出 `AIProviderError`，由 `app/main.py` 全局捕获并返回 `502`（限流返回 `429`），避免错误文本污染业务响应。

### 5.2 AI 安全护栏 (`app/services/ai_guard.py`)
针对曾发生的“LLM 通过默认工具执行宿主机命令”风险，建立了三层纵深防御：
1. **沙箱层（OpenCode 配置）**：在 `ops/opencode/aisync-opencode.json` 中默认 `deny` 所有工具，并将工作目录锁定为空沙箱。
2. **请求层（工具白名单 + 护栏提示词）**：`build_tool_flags()` 显式将除 `websearch` 外的所有工具（含易导致 SSRF 的 `webfetch`）置为 `False`；强制注入 `GUARDRAIL_SYSTEM_PROMPT` 禁止泄露服务器、路径、密钥与内部配置。
3. **输出层（最终防波堤）**：`redact_output()` 对 AI 响应执行正则扫描，自动将 Unix 绝对路径、IPv4 地址、私钥块及常见 API Key/Token 模式替换为 `[非公開]`。

### 5.3 运维鉴权与边界防护
- **运维接口鉴权（`app/operator_auth.py`）**：`/api/admin`、`/api/search` 等敏感接口仅放行“非反向代理的本机直连（检测 `X-Forwarded-*` 头防止 Caddy 本地转发绕过）”或携带正确 `X-AISB-Admin-Key` 的请求。
- **流量与载荷保护**：全局挂载 `BodySizeLimitMiddleware` 与 `ClientContextMiddleware`，按实例与客户端 IP 维度实施 LLM 并发与每小时调用次数限制；生产/公开环境默认关闭 `/docs` 与 `/openapi.json`。

---

## 6. 模块化边界与多实例部署

- **核心与行业域解耦（`app/domains.py`）**：通过环境变量 `AISB_DOMAINS` 控制挂载的行业路由（如 `erp_sales`、`realestate`），核心产品代码与行业演示代码保持清晰边界。
- **多实例数据物理隔离**：不同业务实例通过 `AISB_INSTANCE` 自动隔离业务库（`aisb_{instance}.db`）与桥接库（`bridge_{instance}.db`），避免同一代码库多进程运行时互相覆盖。
- **公开 Demo 角色控制**：ERP 演示环境通过 `demo-legacy-system/demo_roles.py` 读取 `bridge.yaml` 中的 `personas` 与 `screens` 定义，在无密码前提下模拟不同角色的页面可见性与 AI 面板权限（仅 `admin` 角色展示未接入 ACL 的面板）。

---

## 7. 当前实现状态与演进边界

根据最新代码与实测状态，系统当前处于 **PoC / 演示验证阶段**：

- **已完备并经过测试的核心能力**：
  - 增量同步引擎、三维 ACL 控制、BM25 + 向量混合检索、权限内 RAG 与引用校验、SHA-256 审计链与脱敏 Rebase、三层 AI 安全护栏。
  - 单机 SQLite + 内存检索架构在 **1 万文档规模内**可保持良好响应。
- **尚未覆盖的生产化演进项**：
  - `sqlite-vec` 在当前 aarch64 环境暂不可用（当前依赖 `brute-force` / 精确过滤路径）。
  - ODBC 连接器（SQL Server / Oracle / Access）已完成代码编写，但仅在 SQLite 上完成实测。
  - 完全闭域本地 LLM Provider、企业级 SSO 权限自动同步、PII 自动脱敏、Bridge 以外旧 API 的统一 ACL、以及定时工作流/推送通知的真实执行引擎尚未落地。
