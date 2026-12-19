# MediaFlow 外部系统开放 API 需求与交互方案

**适用版本 v2.6.39**　｜　[全部模块](README.md)　·　[操作排错](../OPERATIONS.md)　·　[首页](../../README.md)

- **接口规范**：遵循 **OpenAPI 3.1** 规范，响应统一采用标准 **data-meta 信封**（错误采用 **error-meta 信封**）
- **核心边界**：覆盖 **统一开放查询底座（ead:all）**、**剧集目录黑盒异常工单（issue:submit，外部仅提单与查结果、不参与处理过程）**、**PT 站影视剧资源脱敏检索与标题裁决（pt:search）** 三大能力域。

---

## 1. 总体架构与核心设计原则

### 1.1 系统交互总览

```mermaid
flowchart LR
    EXT["外部系统 (自建元数据站 / Emby 巡检 / 调度平台)"]
    SUBAPP["MediaFlow Open API 独立子应用 (/api/open/v1)\n遵循 OpenAPI 3.1 · 标准 data-meta 信封"]
    AUTH["路由级 Fail-Closed 鉴权 + Scope 授权 + 分桶限流 + 白名单脱敏"]

    subgraph CAP["三大开放能力域 (18 个端点)"]
        direction TB
        C1["1. 只读查询底座 (read:all)\n系统概览 / 任务 / 剧季 / 作品聚合 / 异常池 / 目录台账 / 规则"]
        C2["2. 剧集目录异常工单 (issue:submit)\n外部仅提单与查结果；MediaFlow 内部自动自愈或转内部工作台闭环"]
        C3["3. PT 站资源检索 (pt:search)\n脱敏站点目录 / Shield 实时检索 / 快照分页 / 异步批查 / 标题解析裁决器"]
    end

    subgraph CORE["MediaFlow 现有核心引擎复用"]
        direction TB
        E1["初检与元数据交叉核验\n(inspector.py / overflow_order.py)"]
        E2["内部工作台与物理安全执行\n(review_engine.py / archive.py / directory_ledger_service.py)"]
        E3["MP 代理与选种解析\n(moviepilot.py / download_service.py)"]
    end

    UP["上游依赖\n(CloudDrive2 / MoviePilot / TMDB / 豆瓣 / NeoDB)"]

    EXT -->|HTTPS + X-API-Key / Bearer| SUBAPP
    SUBAPP --> AUTH
    AUTH --> C1
    AUTH --> C2
    AUTH --> C3
    C1 --> E1
    C2 --> E1
    C2 --> E2
    C3 --> E3
    E1 --> UP
    E2 --> UP
    E3 --> UP
```

### 1.2 七项核心工程原则

1. **遵循 OpenAPI 3.1 与子应用隔离**：开放网关以独立子应用挂载于 `/api/open/v1`，全部接口定义、错误响应及 Webhook 契约均遵循 **OpenAPI 3.1** 规范（契约地址 `GET /api/open/v1/openapi.json`），与内部 `/api/*` 路由完全物理隔离。
2. **Fail-Closed 默认拒绝与最小权限**：未配置 `MF_OPEN_API_KEYS` 时一律返回 `503 OPEN_API_DISABLED`；按外部职责仅颁发三类 Scope（`read:all`、`pt:search`、`issue:submit`），配套内部 `/api/*` 访问隔离，防止绕过开放网关。
3. **黑盒工单制（外部不参与处理过程）**：在剧集目录异常处理上，**外部系统仅负责“提交异常工单”和“获取工单处理结果”**，不传执行策略、不预览删除清单、不参与任何中间确认或审批；开放 API **零网盘物理删除入口**，处置决策 100% 在 MediaFlow 内部闭环。
4. **自然键寻址与源盘/归档盘分层**：统一以 **物理路径（`season_path` / `show_path`）** 或 **媒体自然键（`tmdb_id + season_number`）** 寻址；内部严格区分 `source_root`（待整理源目录）与 `archive_root`（Emby 成品归档库），禁止将面向源盘的清理算子误作用于成品库。
5. **白名单 Schema 投影 + 正则擦洗双保险脱敏**：所有开放接口均采用强类型白名单响应模型，彻底剥离含 `passkey`/`downhash` 的种子下载链（`enclosure`）、站点 `cookie`/`rss`/`apikey` 及系统密钥；一期采用无状态 `torrent_fingerprint` 零私密载荷驻留。
6. **SQLite 零长事务与重启孤儿自愈**：遵循“短事务落库 -> 释放连接跑 CD2/MP 网络 IO -> 短事务写回”，杜绝 `database is locked`；后台工单与异步检索作业接入 `lifespan` 启动孤儿自愈。
7. **PT 站防封与 Singleflight 取消隔离**：内置 20 分钟查询缓存、基于 `asyncio.shield` 的 Singleflight 并发合并、本地 `snapshot_id` 快照分页与全局回源并发信号量，保护 MoviePilot 与 PT 站点。

---

## 2. 开放 API 基础规范

### 2.1 接口契约标准

- 全部开放接口遵循 **OpenAPI 3.1** 规范，统一使用 `UTF-8` 与 `application/json`。
- 开放契约端点：`GET /api/open/v1/openapi.json`（需携带任一有效 Open API Key 访问；交互文档 `/api/open/v1/docs` 默认关闭，可通过 `MF_OPEN_API_DOCS_ENABLED=true` 开启）。

### 2.2 认证、内部隔离与 Scope 权限矩阵

外部系统支持以下两种等价认证请求头：

- `X-API-Key: mf_live_xxxxxxxxxxxxxxxx`（推荐）
- `Authorization: Bearer mf_live_xxxxxxxxxxxxxxxx`

通用可选请求头：

- `X-Request-Id`：调用方请求追踪 ID，服务端在 `meta.request_id` 原样回传。
- `Idempotency-Key`：提交工单、创建异步检索任务时的 24 小时幂等去重键。

#### 网关隔离与 Key 配置

1. **未配即关（Fail-Closed）**：若实例未配置有效的 `MF_OPEN_API_KEYS`，所有 `/api/open/v1/*` 请求一律返回 `503 OPEN_API_DISABLED`。
2. **内部路由隔离**：启用 `MF_OPEN_API_KEYS` 时默认开启 `MF_OPEN_API_STRICT_ISOLATION=true`——若未设置全局 `MF_AUTH_TOKEN`，内部 `/api/(tasks|archive|moviepilot|system|inspect)` 仅允许本机回环（`127.0.0.1` / `::1`）或 `MF_INTERNAL_ADMIN_CIDRS` 管理网段访问。
3. **Key 存储结构**（环境变量 `MF_OPEN_API_KEYS` 或 `data/open_api_keys.json`，仅保存 `key_sha256` 哈希）：

```json
{
  "keys": [
    {
      "key_id": "ext_emby_inspector",
      "key_sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
      "scopes": ["read:all", "pt:search", "issue:submit"],
      "enabled": true,
      "expires_at": null,
      "allowed_cidrs": ["10.0.0.0/8", "192.168.0.0/16"],
      "rate_limit": {
        "read_qps": 10,
        "pt_live_per_minute": 10
      },
      "webhook_url": null,
      "webhook_secret": null
    }
  ]
}
```

> **静态终态 Webhook（消除 SSRF）**：回调地址不在请求体中动态传入，统一在 `open_api_keys.json` 中按 Key 静态绑定固定的 `webhook_url` 与 `webhook_secret`，仅在工单或异步任务**到达终态**时推送一次结果（强制 `follow_redirects=False`，超时 `5s`）。未绑定时直接使用轮询获取结果。

#### Scope 权限划分

| Scope | 允许能力 | 写网盘 / 调下载 | 典型使用方 |
| :--- | :--- | :---: | :--- |
| `read:all` | 查询全量只读业务台账、剧季状态、异常池、目录审计、治理规则、工单结果，以及调用离线 PT 种子标题解析器 | 否 | 外部监控面板、自建元数据平台 |
| `pt:search` | 查询脱敏 PT 站点目录，提交电影/剧集/分季 PT 站实时或异步批量检索，获取规范化资源列表与标题裁决摘要 | 否（纯只读检索） | 外部搜片服务、追更完结探测 |
| `issue:submit` | 提交单个或批量剧集目录异常工单，查询工单进度与最终处理结果（**不参与内部处理过程，不直接触发网盘物理删改**） | 仅登记工单与触发内部安全体检/非破坏自愈 | Emby 巡检系统、外部质检告警服务 |

### 2.3 标准 `data-meta` 响应信封与错误码

所有 `/api/open/v1/*` 响应均采用标准的 **`data-meta` 信封**（错误响应对应 **`error-meta` 信封**），业务成功与否由标准 HTTP 状态码表达：

#### 1) 单资源 / 动作成功响应（`200 OK` / `202 Accepted`）

```json
{
  "data": {
    "id": "..."
  },
  "meta": {
    "request_id": "req_20261219_001",
    "timestamp": "2026-12-19T12:00:00Z"
  }
}
```

#### 2) 分页集合成功响应（`200 OK`）

```json
{
  "data": [
    { "...": "..." }
  ],
  "meta": {
    "request_id": "req_20261219_002",
    "timestamp": "2026-12-19T12:00:00Z",
    "pagination": {
      "page": 1,
      "page_size": 50,
      "total": 128,
      "total_pages": 3,
      "has_next": true
    }
  }
}
```

#### 3) 统一错误响应（`4xx` / `5xx`，含 `422` 参数校验失败）

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "请求参数校验未通过",
    "details": [
      {
        "field": "tmdb_id",
        "reason": "must be greater than 0"
      }
    ]
  },
  "meta": {
    "request_id": "req_20261219_003",
    "timestamp": "2026-12-19T12:00:00Z"
  }
}
```

#### 标准错误码清单

| HTTP | `error.code` | 含义与调用方处置建议 |
| :--- | :--- | :--- |
| `400` | `INVALID_ARGUMENT` | 业务参数组合非法（如显式站点列表为空、自然键三者全空） |
| `401` | `UNAUTHORIZED` | 缺失 Key、Key 无效、已停用或已过期 |
| `403` | `FORBIDDEN_SCOPE` | Key 缺少所需 Scope 或来源 IP 不在白名单 |
| `403` | `PATH_OUT_OF_SANDBOX` | 路径不在 `source_root` / `archive_root` 受管范围内，或含 `..` 目录穿越 |
| `404` | `TARGET_NOT_FOUND` | 指定物理目录、剧季、工单或异步检索任务不存在 |
| `409` | `TARGET_AMBIGUOUS` | 仅传 `tmdb_id` 时命中多个不同目录（同 TMDB 多目录），需补充精确 `season_path` |
| `409` | `IDEMPOTENCY_CONFLICT` | 同一 `Idempotency-Key` 传入了不同的请求参数 |
| `410` | `SNAPSHOT_EXPIRED` | PT 检索分页 `snapshot_id` 已过期（默认 20 分钟），请重新请求第 1 页 |
| `422` | `VALIDATION_ERROR` | 字段类型、枚举或取值范围校验失败（明细见 `error.details`） |
| `429` | `RATE_LIMITED` | 触发限流或 PT 实时回源并发上限，按响应头 `Retry-After` 退避重试 |
| `502` | `UPSTREAM_ERROR` | MoviePilot / CloudDrive2 / TMDB 返回错误或未知格式 |
| `503` | `OPEN_API_DISABLED` | 服务端尚未配置启用 `MF_OPEN_API_KEYS` |
| `503` | `UPSTREAM_NOT_CONFIGURED` | MediaFlow 尚未配置 MP 或 CD2 连接信息 |
| `504` | `UPSTREAM_TIMEOUT` | 上游请求超时（当显式设 `fallback_to_async=false` 时返回） |

### 2.4 双层强制脱敏机制

1. **强类型白名单模型投影**：所有响应对象配置 `extra="ignore"`，系统密钥（`cd2_token`、`mp_token`、`auth_token`、`tmdb_api_key`、`douban_cookie`、`douban_proxy_token`）、站点敏感配置（`cookie`、`passkey`、`apikey`、`rss`、`ua`、`proxy`）与种子私有下载链（`enclosure`、`download_url`、`magnet`）均不在输出模型中存在。
2. **URL 与错误文本正则擦洗**：站点 URL 裁剪至 `scheme://host`；种子 `page_url` 与错误提示文本统一执行 `(?i)(passkey|downhash|apikey|api_key|token|auth|sign|signature|rsskey|secret)=([^&\s"']+)` -> `\1=***` 掩码替换。

---

## 3. 基础开放查询 API（只读底座）

全部 9 个端点均要求 `read:all` 权限。增量拉取统一在 `R03`、`R06`、`R07`、`I04` 使用 `updated_after`（ISO-8601 UTC 时间戳，客户端保留 2 秒重叠窗按自然键幂等覆盖）。

| 编号 | 方法与路径 | `operationId` | 核心用途 |
| :--- | :--- | :--- | :--- |
| `R01` | `GET /api/open/v1/system/overview` | `getSystemOverview` | 服务版本、运行态、CD2/MP/TMDB/豆瓣/NeoDB 连通摘要与受管根路径（`source_root` / `archive_root`） |
| `R02` | `GET /api/open/v1/tasks` | `listTasks` | 初检任务列表、扫描根目录、运行状态与五模块统计汇总 |
| `R03` | `GET /api/open/v1/seasons` | `listSeasons` | 多条件分页查询最新有效剧季记录（支持 `tmdb_id`、`status`、`path_prefix`、`updated_after`） |
| `R04` | `GET /api/open/v1/seasons/by-path` | `getSeasonByPath` | 按规范化 `season_path` 或 `show_path` 反查最新剧季状态、集号覆盖、异常证据与生效规则 |
| `R05` | `GET /api/open/v1/works/{tmdb_id}` | `getWorkByTmdbId` | 按作品 `tmdb_id` 聚合所有季的源盘/归档目录、跨条目映射与同 ID 多目录组状态 |
| `R06` | `GET /api/open/v1/anomalies` | `listAnomalies` | 分页查询异常剧集、待复核清理、待确认目录组、实盘空壳等全量待治理项 |
| `R07` | `GET /api/open/v1/directory-ledger` | `listDirectoryLedger` | 分页查询实盘目录台账与清理审计记录 |
| `R08` | `GET /api/open/v1/directory-groups` | `listDirectoryGroups` | 查询同一 TMDB 多目录组及其成员目录与确认状态 |
| `R09` | `GET /api/open/v1/governance-rules` | `getGovernanceRules` | 查询已沉淀治理规则：跨条目季映射、人工确认、补缺站点规则、整理复用规则 |

---

## 4. 剧集目录异常工单 API（外部仅提单与拿结果，内部闭环处理）

### 4.1 交互边界与工单生命周期

- **外部系统**：仅负责 ① 提交异常目录线索（`POST /issues` 或 `/issues/batch`）；② 获取工单最终处理结果（`GET /issues/{issue_id}` / `GET /issues` / 终态 Webhook）。**外部系统不指定修复动作、不预览文件删除清单、不参与任何中间确认或审批。**
- **MediaFlow 本系统**：全权接管处理过程：
  - 核实无异常，或属于漏扫、缓存过期、总集数/播期偏差、缺 `.nfo`/海报刮削等安全非破坏问题 -> **全自动自愈并直接结案（`resolved`）**；
  - 涉及物理文件删改或复杂裁决（删多版本副本、超范围番外迁 `Season 0`、花絮归位、清冗余源/空壳、多目录冲突、成品库文件异常）-> **自动挂入本系统内部对应 Web 工作台（状态置为 `pending_internal`）**，待内部处置完毕（或驳回）后，由内部完成钩子自动更新为终态 `resolved` / `rejected` 并回填结果。

```mermaid
stateDiagram-v2
    [*] --> queued: "外部系统 POST /issues 提单"
    queued --> processing: "MediaFlow 自动接单并执行实盘体检"
    processing --> resolved: "核实无异常 / 自动刷新重核 / 自动补刮削完成"
    processing --> rejected: "路径越界 / 目录物理不存在 / 无效目标"
    processing --> pending_internal: "涉及物理删改或复杂裁决, 自动转入 MediaFlow 内部工作台"
    processing --> failed: "上游持续故障 / 异常中断"
    pending_internal --> resolved: "MediaFlow 内部工作台处置完成, 自动联动结案"
    pending_internal --> rejected: "MediaFlow 内部判定无需处理 / 驳回结案"
```

#### 对外可见状态定义

| 状态值 | 是否终态 | 对外部系统的含义 |
| :--- | :---: | :--- |
| `queued` | 否 | 工单已受理，正在排队等待后台处理 |
| `processing` | 否 | MediaFlow 正在自动读取网盘目录、交叉核验元数据或执行安全自愈 |
| `pending_internal` | 否 | 因涉及物理文件变更或人工裁决，已转入 MediaFlow 内部工作台处理中；**外部系统无需任何操作，继续等待终态即可** |
| `resolved` | **是** | 已处理完成（含自动自愈完成、内部工作台处理完成、或实盘核验无异常），`data.result` 含完整结论 |
| `rejected` | **是** | 工单不予受理或已驳回（目标不存在、无效目标或内部驳回），`data.result` 含具体原因 |
| `failed` | **是** | 处理过程中发生不可恢复故障，外部可按需重新提单 |

### 4.2 异常工单接口清单（共 4 个接口）

| 编号 | 方法与路径 | `operationId` | 所需 Scope | 状态码与说明 |
| :--- | :--- | :--- | :--- | :--- |
| `I01` | `POST /api/open/v1/issues` | `createIssue` | `issue:submit` | `wait_seconds` 内结案返 `200`；转后台或 `pending_internal` 返 `202`（带 `Location` 头） |
| `I02` | `POST /api/open/v1/issues/batch` | `createIssueBatch` | `issue:submit` | 批量提交（单批 1–20 条），固定返 `202` 异步串行处理 |
| `I03` | `GET /api/open/v1/issues/{issue_id}` | `getIssue` | `issue:submit` 或 `read:all` | 返 `200`，查询单个工单当前状态与最终处理结果 |
| `I04` | `GET /api/open/v1/issues` | `listIssues` | `issue:submit` 或 `read:all` | 返 `200`，按 `status`、`is_terminal`、`external_issue_id`、`tmdb_id`、`season_path`、`updated_after` 分页查询 |

### 4.3 提单输入契约与内部闭环分流表

#### 外部提单入参

| 字段 | 类型与默认值 | 说明与约束 |
| :--- | :--- | :--- |
| `external_issue_id` | `string \| null` | 外部系统业务单号（便于双向对账检索） |
| `target.season_path` | `string \| null` | 季目录完整路径（与 `show_path` / `tmdb_id` 至少填一项；推荐优先传路径，零歧义） |
| `target.show_path` | `string \| null` | 剧集根目录路径 |
| `target.tmdb_id` | `int \| null` | 作品 TMDB ID（未传路径时必填；命中同 ID 多目录返 `409 TARGET_AMBIGUOUS`） |
| `target.season_number` | `int \| null` | 季号（支持 `0` 特别季） |
| `symptom.category` | `"unknown" \| "episode_count" \| "duplicate_files" \| "wrong_match" \| "missing_metadata" \| "redundant_dir"`（默认 `"unknown"`） | 外部观察到的粗分类；不确定时保持 `"unknown"`，MediaFlow 一律做全量体检 |
| `symptom.summary` | `string`（默认 `""`） | 外部附带的现象说明（记入内部审计） |
| `symptom.episodes` | `int[]`（默认 `[]`） | 可选疑似异常集号列表 |
| `wait_seconds` | `int`（默认 `10`，`0–15`） | 同步短等秒数；`0` 表示立即返 `202` |
| `notify_webhook` | `bool`（默认 `true`） | 到达终态时是否向该 Key 静态绑定的 `webhook_url` 推送结果 |

#### MediaFlow 内部自动闭环分流

| 内部体检结论 | 所属存储域 | 本系统内部闭环处置（外部零介入） | 结案 `resolution_code` |
| :--- | :--- | :--- | :--- |
| 实盘视频、集号、元数据均完整合规 | `source_root` / `archive_root` | 刷新检查时间并自动结案 | `NO_ISSUE_FOUND` |
| 目录漏扫、状态陈旧、上次读盘失败，或总集数/播期缓存偏差 | `source_root` | 自动强刷 CD2 目录 + 跨源核验（TMDB/豆瓣/NeoDB/MP 整季包）重算状态并结案 | `AUTO_REFRESHED` |
| 视频正常，仅缺失 `.nfo` / 海报刮削文件 | `source_root` / `archive_root` | 自动调用 `MoviePilotClient.scrape_media_path` 补刮削复核并结案 | `AUTO_SCRAPED` |
| 同集多版本、超范围尾集番外/DVD 排序、未规范花絮、空壳/冗余源、多目录冲突、身份/季映射争议 | `source_root` | 未建档目录先挂入托管任务 `open_api_managed` 建档，推入 MediaFlow 内部对应工作台并置为 `pending_internal`；内部处置完毕后由完成钩子自动回写结果结案 | `INTERNAL_HANDLED` / `REJECTED_INTERNAL` |
| 成品库发现缺集、重复视频或集号超范围 | `archive_root` | 严守成品库只读护栏（不自动删改视频），记录诊断报告并置为 `pending_internal` 供管理员内部核处结案 | `INTERNAL_HANDLED` / `REJECTED_INTERNAL` |

### 4.4 提单与获取结果 JSON 示例（标准 `data-meta` 信封）

#### 1) 提交异常工单：`POST /api/open/v1/issues`

```json
{
  "external_issue_id": "EMBY-PATROL-20261219-0088",
  "target": {
    "season_path": "/115/Library_incs/nas/动漫/日本动漫/无职转生 (2021) [tmdbid=94664]/Season 1",
    "tmdb_id": 94664,
    "season_number": 1
  },
  "symptom": {
    "category": "duplicate_files",
    "summary": "巡检发现第 5 集存在两个视频文件",
    "episodes": [5]
  },
  "wait_seconds": 5
}
```

#### 2) 提单即时响应（`HTTP 202 Accepted`，响应头 `Location: /api/open/v1/issues/iss_01JFX9Q8M2K3N4P5`）：

```json
{
  "data": {
    "issue_id": "iss_01JFX9Q8M2K3N4P5",
    "external_issue_id": "EMBY-PATROL-20261219-0088",
    "status": "pending_internal",
    "is_terminal": false,
    "storage_zone": "source_root",
    "target": {
      "show_path": "/115/Library_incs/nas/动漫/日本动漫/无职转生 (2021) [tmdbid=94664]",
      "season_path": "/115/Library_incs/nas/动漫/日本动漫/无职转生 (2021) [tmdbid=94664]/Season 1",
      "tmdb_id": 94664,
      "season_number": 1
    },
    "result": null,
    "created_at": "2026-12-19T12:00:01Z",
    "updated_at": "2026-12-19T12:00:04Z"
  },
  "meta": {
    "request_id": "req_20261219_101",
    "timestamp": "2026-12-19T12:00:04Z"
  }
}
```

#### 3) 获取终态处理结果：`GET /api/open/v1/issues/iss_01JFX9Q8M2K3N4P5`（`HTTP 200 OK`）

```json
{
  "data": {
    "issue_id": "iss_01JFX9Q8M2K3N4P5",
    "external_issue_id": "EMBY-PATROL-20261219-0088",
    "status": "resolved",
    "is_terminal": true,
    "storage_zone": "source_root",
    "target": {
      "show_path": "/115/Library_incs/nas/动漫/日本动漫/无职转生 (2021) [tmdbid=94664]",
      "season_path": "/115/Library_incs/nas/动漫/日本动漫/无职转生 (2021) [tmdbid=94664]/Season 1",
      "tmdb_id": 94664,
      "season_number": 1
    },
    "result": {
      "resolution_code": "INTERNAL_HANDLED",
      "detected_problems": ["duplicate_episode_versions"],
      "summary": "已完成同集重复版本清理并通过实盘复核，当前本季 1-23 集齐全无重复",
      "before_season_status": "review_needed",
      "after_season_status": "archive_ready",
      "local_episode_count": 23,
      "total_episodes": 23,
      "missing_episodes": [],
      "duplicate_episodes": [],
      "finished_at": "2026-12-19T12:15:30Z"
    },
    "created_at": "2026-12-19T12:00:01Z",
    "updated_at": "2026-12-19T12:15:30Z"
  },
  "meta": {
    "request_id": "req_20261219_188",
    "timestamp": "2026-12-19T12:16:00Z"
  }
}
```

### 4.5 内部安全保障与终态 Webhook

1. **零外部删盘入口**：所有物理变更均走 MediaFlow 既有内部流程，天然继承路径沙箱、同剧互斥锁（`_acquire_show_locks`）、字幕 100% 保护、0 字节熔断与连载锁定护栏。
2. **同路径活跃工单自动归并**：同一规范化 `season_path` 若已有未结案工单，新提交的同路径工单自动归并复用同一待办上下文，防止外部定时巡检重复刷屏。
3. **终态 Webhook 通知**：若该 Key 静态配置了 `webhook_url` 且 `notify_webhook=true`，工单到达终态（`resolved` / `rejected` / `failed`）时推送一次标准 `data-meta` 信封载荷，附带 `X-MediaFlow-Event: issue.terminal`、`X-MediaFlow-Timestamp` 与 `X-MediaFlow-Signature`（HMAC-SHA256 签名）。

---

## 5. PT 站影视剧资源检索 API（外部提交检索 -> 返回脱敏结构化结果）

### 5.1 解决的核心问题

在不暴露 MoviePilot Token 与任何 PT 站 Cookie/Passkey、**纯只读不触发下载**的前提下，向外部系统开放多模式影视剧检索、站点规则路由、防同名异片身份校验、分集覆盖范围解析以及完结整季包/最高集号裁决能力。

### 5.2 PT 站检索接口清单（共 5 个接口）

| 编号 | 方法与路径 | `operationId` | 所需 Scope | 状态码与说明 |
| :--- | :--- | :--- | :--- | :--- |
| `P01` | `GET /api/open/v1/pt/sites` | `listPtSites` | `pt:search` 或 `read:all` | 返 `200`，获取脱敏 PT 站点目录、MP 默认索引站点 ID、MediaFlow 动漫/非动漫规则站点 ID |
| `P02` | `POST /api/open/v1/pt/search` | `searchPtResources` | `pt:search` | 同步完成返 `200`；超 `timeout_seconds` 且 `fallback_to_async=true` 返 `202`（带 `Location` 头） |
| `P03` | `POST /api/open/v1/pt/search/jobs` | `createPtSearchJob` | `pt:search` | 返 `202`，创建异步批量检索任务（单批 1–20 个目标，2s 串行节流回源） |
| `P04` | `GET /api/open/v1/pt/search/jobs/{job_id}` | `getPtSearchJob` | `pt:search` 或 `read:all` | 返 `200`，查询异步批量检索进度与逐条结果 |
| `P05` | `POST /api/open/v1/pt/torrents/analyze` | `analyzePtTorrents` | `read:all` 或 `pt:search` | 返 `200`，纯离线无状态 PT 种子标题解析裁决器（不访问 MP/PT） |

### 5.3 检索请求参数契约（`POST /api/open/v1/pt/search`）

| 分组 | 字段名 | 类型与默认值 | 说明与约束 |
| :--- | :--- | :--- | :--- |
| **快照翻页** | `snapshot_id` | `string \| null` | 翻第 2+ 页时传入首页返回的 `snapshot_id`（直接切本地快照，0 上游开销；过期返 `410`） |
| **检索目标** | `media_type` | `"tv" \| "movie"`（默认 `"tv"`） | 影视类型；电影忽略 `season` |
| | `tmdb_id` | `int \| null` | 正整数；传入时优先走 MP `/api/v1/search/media/tmdb:{id}` |
| | `keyword` | `string`（默认 `""`） | 无 `tmdb_id` 且无 `snapshot_id` 时必填；与 `tmdb_id` 同传时作为辅助 `title` |
| | `season` | `int \| null` | 仅 `tv` 生效，支持 `0`（`S00` 特别季），拒绝负数 |
| | `year` | `string \| null` | 可选 4 位年份，用于防同名异片校验 |
| | `aliases` | `string[]`（默认 `[]`） | 可选别名/原名列表，增强关键词与整季包校验 |
| | `expected_total_episodes` | `int \| null` | 可选本季预期总集数，用于 `verify_season_pack_candidate` 核验整季包 |
| **站点路由** | `site_policy` | `"mp_default" \| "explicit" \| "mediaflow_rule"`（默认 `"mp_default"`） | MP 默认站点 / 指定站点列表 / 复用 MediaFlow 动漫或非动漫站点规则 |
| | `site_ids` | `int[] \| null` | `site_policy="explicit"` 时必填且**严禁为空数组**（防退化全站扫描） |
| | `category` | `"anime" \| "non_anime" \| null` | `site_policy="mediaflow_rule"` 时必填 |
| **筛选去重** | `keyword_fallback` | `bool`（默认 `false`） | `tmdb_id` 返回 0 条且有 `keyword` 时是否回退关键词搜索（强制过身份核验） |
| | `verify_identity` | `bool`（默认 `true`） | 调用 `verify_candidate_media_identity` 过滤同名异片、错季与 TMDB 冲突资源 |
| | `min_seeders` | `int`（默认 `0`） | 最小做种数门槛 |
| | `min_resolution` | `"" \| "480p" \| "720p" \| "1080p" \| "2160p"` | 最低清晰度过滤 |
| | `require_chinese` | `bool`（默认 `false`） | 仅保留带中字/国语/双语线索的资源 |
| | `scope_filter` | `string[] \| null` | 按范围类别过滤（如仅看整季包 `["verified_season_pack", "claimed_pack"]`） |
| | `dedup_cross_site` | `bool`（默认 `false`） | 按 `_torrent_identity_key` 合并跨站同种并汇总 `site_sources` |
| **排序输出** | `sort_by` | `"seeders_desc" \| "mp_order" \| "size_asc" \| "size_desc" \| "resolution_desc" \| "score_desc"` | 默认 `seeders_desc` |
| | `page` / `page_size` | `1` / `50`（上限 `200`） | 快照分页参数 |
| | `include_arbiter` | `bool \| null` | 是否返回裁决摘要（默认 `tv=true, movie=false`） |
| **超时缓存** | `cache_mode` | `"prefer_cache" \| "bypass_cache"`（默认 `"prefer_cache"`） | 默认复用 20 分钟内同参快照 |
| | `timeout_seconds` | `int`（默认 `25`，`5–55`） | 单次同步等待上限 |
| | `fallback_to_async` | `bool`（默认 `true`） | 超时未返回时自动转为 `202` 异步作业 |

### 5.4 结构化输出字段与无状态指纹

1. **无状态去重指纹 `torrent_fingerprint`**：`sha256(f"{site_id}:{info_hash_or_norm_title}:{size_bytes}")[:16]`，服务端零私密载荷驻留。
2. **单条资源四块白名单结构**：
   - `torrent`：`title`、`subtitle`、`site_id`、`site_name`、`site_sources`、`size_bytes`、`size_display`（`GiB`/`MiB`）、`seeders`、`peers`、`grabs`、`pubdate`、`labels`、`volume_factor`、`page_url`（已擦除敏感参数）、`has_download_enclosure`（布尔值，不返下载链）。
   - `media_tags`：`resolution`（保留 `2160p`/`1080p`/`2025p`/`1012p` 等真实值，无证据为 `null`）、`video_codec`、`audio_codec`、`hdr`、`has_chinese`、`release_group`。
   - `recognized_media`：`media_type`、`tmdb_id`、`douban_id`、`title`、`en_title`、`year`。
   - `episode_scope`：`scope_kind`（`movie` / `single_episode` / `multi_episode` / `verified_season_pack` / `claimed_pack` / `multi_season` / `season_only` / `conflict` / `unknown`）、`season_number`、`episodes`、`episode_ranges_text`、`evidence_source`、`verify_note`、`conflict_warning`。
3. **剧集聚合裁决摘要 `arbiter_summary`**：
   - `complete_pack_consensus`：完结整季包共识（是否有共识、集数/单位、站点、样本标题、冲突候选）；
   - `max_observed_episode`：4 层防噪声过滤后的本季最高观察正片集号；
   - `covered_episodes_union` 与统计计数 `stats`。

### 5.5 PT 站检索响应 JSON 示例（标准 `data-meta` 信封）

```json
{
  "data": {
    "snapshot_id": "snap_01JFXA2K9M8N7P6Q",
    "snapshot_expires_at": "2026-12-19T12:30:05Z",
    "arbiter_summary": {
      "complete_pack_consensus": {
        "has_consensus": true,
        "count": 23,
        "unit": "集",
        "sites": ["天空", "观众"],
        "matched_torrents": 4,
        "sample": "无职转生 第一季 全23集 Complete 1080p BDRip",
        "conflict": null
      },
      "max_observed_episode": 23,
      "covered_episodes_union": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23],
      "stats": {
        "total_verified": 18,
        "verified_season_pack_count": 4,
        "claimed_pack_count": 2,
        "single_or_multi_ep_count": 12,
        "rejected_by_identity_count": 7,
        "returned_sites": ["天空", "观众", "彩虹岛"]
      }
    },
    "items": [
      {
        "torrent_fingerprint": "tfp_8c41d9a20e7b11f3",
        "torrent": {
          "title": "Mushoku.Tensei.S01.Complete.1080p.BDRip.HEVC.10bit-GroupA",
          "subtitle": "无职转生 第一季 全23集 简繁内封",
          "site_id": 1,
          "site_name": "天空",
          "site_sources": ["天空", "观众"],
          "size_bytes": 28454159974,
          "size_display": "26.50 GiB",
          "seeders": 38,
          "peers": 2,
          "grabs": 512,
          "pubdate": "2024-03-10T08:00:00Z",
          "labels": ["官方", "中字"],
          "volume_factor": "FREE",
          "page_url": "https://hdsky.example/details.php?id=123456",
          "has_download_enclosure": true
        },
        "media_tags": {
          "resolution": "1080p",
          "video_codec": "HEVC",
          "audio_codec": "FLAC",
          "hdr": [],
          "has_chinese": true,
          "release_group": "GroupA"
        },
        "recognized_media": {
          "media_type": "tv",
          "tmdb_id": 94664,
          "douban_id": "33447755",
          "title": "无职转生",
          "en_title": "Mushoku Tensei",
          "year": "2021"
        },
        "episode_scope": {
          "scope_kind": "verified_season_pack",
          "season_number": 1,
          "episodes": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23],
          "episode_ranges_text": "E01–E23",
          "evidence_source": "title_claimed",
          "verify_note": "MP元数据及全23集声明核验完整",
          "conflict_warning": null
        },
        "identity_check": {
          "verified": true,
          "reason": ""
        }
      }
    ]
  },
  "meta": {
    "request_id": "req_20261219_201",
    "timestamp": "2026-12-19T12:10:05Z",
    "pagination": {
      "page": 1,
      "page_size": 20,
      "total": 18,
      "total_raw": 46,
      "total_pages": 1,
      "has_next": false
    },
    "query": {
      "media_type": "tv",
      "search_mode": "tmdb",
      "tmdb_id": 94664,
      "season": 1,
      "keyword_fallback_used": false,
      "effective_site_ids": [1, 4, 12],
      "cache_hit": false,
      "elapsed_ms": 3420
    }
  }
}
```

### 5.6 Singleflight 取消隔离与防风控限流机制

1. **`asyncio.shield` Singleflight 合并**：同一规范化查询指纹在途回源时，底层 `mp.search_resources()` 运行于独立后台 `asyncio.Task`，各请求协程通过 `asyncio.shield()` 等待；单个客户端断连不影响同行请求，完成后写入 20 分钟快照缓存。
2. **默认配额基线**：快照缓存 TTL **20 分钟**；全局实时回源并发上限 **2**；单 Key 实时回源速率 **10 次 / 分钟**；异步批量任务单批最多 20 条、2 秒串行间隔。
3. **严格区分空结果与上游故障**：MP 返回“未搜索到任何资源” -> `200 OK` + `data.items: []`；MP 连接失败或返回异常结构 -> `502 UPSTREAM_ERROR`；单条脏数据仅标记 `data_incomplete: true` 不拖垮整批。

---

## 6. 工程落地架构与分阶段实施计划

### 6.1 代码落地模块清单（`v2.6.39`）

采用 `app.mount("/api/open/v1", create_open_v1_app())` 独立挂载，无需改动 `app/api/router.py`：

| 变更类型 | 文件路径 | 职责说明 |
| :--- | :--- | :--- |
| **新增** | `app/core/open_api_auth.py` | Key SHA-256 校验、Fail-Closed 依赖、Scope/IP 校验、分桶限流与 URL 正则擦洗工具 |
| **新增** | `app/schemas/open_v1.py` | 遵循 OpenAPI 3.1 的 `data-meta` / `error-meta` 信封与全部业务请求/响应 Pydantic Schema |
| **新增** | `app/models/external_issue.py` | `ExternalDirectoryIssue`（黑盒异常工单表）与 `OpenPtSearchJob`（异步 PT 检索任务表） |
| **新增** | `app/services/open_issue_service.py` | 路径沙箱校验、同路径活跃工单归并、自动实盘体检与非破坏自愈、`pending_internal` 内部工作台挂接、`resolve_linked_external_issues` 内部结案联动钩子与终态 Webhook 投递 |
| **新增** | `app/services/open_pt_search_service.py` | 脱敏站点目录、`asyncio.shield` Singleflight、`snapshot_id` TTL 快照缓存、身份防撞片、跨站去重、无状态 `torrent_fingerprint` 与异步串行批查 |
| **新增** | `app/services/open_torrent_arbiter.py` | 复用 `_parse_mp_season_pack_torrents`、`verify_season_pack_candidate`、`_extract_standalone_episodes`，实现单条 `episode_scope` 分类与 4 层防噪声 `max_observed_episode` 聚合器 |
| **新增** | `app/api/open_v1.py` | `create_open_v1_app()` 子应用（遵循 OpenAPI 3.1，挂载 18 个开放端点与独立 `error-meta` 异常处理器） |
| **小改** | `app/config.py` | 新增 `open_api_keys`、`open_api_keys_file`、`open_api_docs_enabled`、`open_api_strict_isolation`、`internal_admin_cidrs`、`open_pt_search_cache_ttl_seconds`、`open_pt_search_max_concurrency` |
| **小改** | `app/main.py` | `lifespan` 增加孤儿工单与检索作业自愈；`auth_middleware` 实施内部 `/api/*` 隔离并挂载 `/api/open/v1` 子应用 |
| **小改** | `app/api/archive.py` & `app/api/tasks.py` | 在内部完成副本清理、特别季迁入、花絮归位、冗余/空壳清理、目录组合并、季映射确认或标记已处理处，挂载 `resolve_linked_external_issues` 自动结案钩子 |
| **小改** | `app/models/__init__.py` | 注册新 ORM 模型由 `init_db()` 自动建表 |

### 6.2 `ExternalDirectoryIssue` 表结构

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `String(36)` PK | 工单唯一 ID（`iss_...`） |
| `external_issue_id` | `String(128)` Index | 外部系统业务单号 |
| `idempotency_key` / `request_hash` | `String(128)` Unique / `String(64)` | 24h 幂等键与请求体摘要（防同键异参冲突） |
| `api_key_id` | `String(64)` | 调用方 Key ID（静态关联其 `webhook_url`） |
| `storage_zone` | `String(32)` | `source_root` 或 `archive_root` |
| `show_path` / `season_path` | `Text` Index | 规范化物理路径自然键 |
| `tmdb_id` / `season_number` | `Integer` | 媒体自然键 |
| `symptom_json` | `Text` | 外部提交的现象分类、描述与疑似集号 |
| `status` | `String(32)` Index | `queued` / `processing` / `pending_internal` / `resolved` / `rejected` / `failed` |
| `resolution_code` | `String(64)` | `NO_ISSUE_FOUND` / `AUTO_REFRESHED` / `AUTO_SCRAPED` / `INTERNAL_HANDLED` / `REJECTED_INTERNAL` / `INVALID_TARGET` / `EXECUTION_ERROR` |
| `detected_problems_json` | `Text` | 内部诊断识别出的细分问题码数组 |
| `result_json` | `Text` | 最终处理结果回执（处理摘要、前后剧季状态、最新集数与缺重集明细） |
| `webhook_status` | `String(32)` | `not_configured` / `pending` / `delivered` / `failed` |
| `created_at` / `updated_at` / `finished_at` | `DateTime` Index | 全周期时间戳（支持 `updated_after` 增量查询） |

### 6.3 三阶段研发与离线回归验收路线

> 全程遵循测试红线：所有单测与集成测试强制设置临时 `MF_DATA_DIR` 与 `MEDIAFLOW_ISOLATED_TEST=1`，严禁触碰生产 `data/mediaflow.db`，不自动启动本地 `18080` 服务。

| 阶段 | 交付范围 | 必过离线回归验收用例 |
| :--- | :--- | :--- |
| **Phase 1：开放网关底座 + 只读查询 + PT 站检索** | `open_api_auth.py`、`schemas/open_v1.py`、`open_torrent_arbiter.py`、`open_pt_search_service.py`、`open_v1.py`（`R01–R09` + `P01–P05`） | 1) 校验 `/api/open/v1/openapi.json` 符合 OpenAPI 3.1 规范且零内部路由混入，全部成功/错误响应严格符合 `data-meta` / `error-meta` 信封（且不影响主应用既有 `/api/*` 错误格式）；<br>2) 未配 Key 返 `503`、`enclosure`/`passkey`/`cookie`/`mp_token` 零泄漏；<br>3) Singleflight `CancelledError` 隔离、`snapshot_id` 翻页、空站点数组返 `400`、`max_observed_episode` 4 层防噪声全绿 |
| **Phase 2：黑盒异常工单提单/查单 + 自动自愈闭环** | `external_issue.py`、`open_issue_service.py`、`lifespan` 自愈、路由 `I01–I04` | 1) `createIssue` 短等完成返 `200`、转后台处理返 `202` 并带 `Location` 头；<br>2) 路径越界返 `403`，幂等冲突返 `409`，同路径活跃工单自动归并；<br>3) 无异常/缓存过期/缺 `.nfo` 目录自动闭环为 `resolved`，涉及物理删改目录稳定转入 `pending_internal` 且零自动删盘 |
| **Phase 3：内部工作台结案联动 + 异步批查 + 终态 Webhook** | `archive.py` / `tasks.py` 内部结案联动钩子、批量异步工单/PT 批查、静态终态 Webhook | 1) 内部完成副本清理/迁特别季/空壳清理/标记已处理后，关联 `pending_internal` 工单自动推进至 `resolved (INTERNAL_HANDLED)`；<br>2) 终态 Webhook 仅触发一次且 `follow_redirects=False`；<br>3) CD2/MP 网络等待期间零 SQLite 写锁占用，`python -u tests/run_all_tests.py --jobs 4` 全量 100% 通过 |
