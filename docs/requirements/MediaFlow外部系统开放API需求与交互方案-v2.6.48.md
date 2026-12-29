# MediaFlow 外部系统开放 API 需求与交互方案

**适用版本 v2.6.48** · [全部模块](README.md) · [历史版本 v2.6.47](MediaFlow外部系统开放API需求与交互方案-v2.6.47.md) · [安装](../INSTALL.md) · [恢复](../RECOVERY.md) · [版本记录](../VERSIONING.md)

外部巡检系统（如 `cd2spect`）可以查阅台账、按剧集根目录提交整剧目录异常工单并获取最终结论；检索客户端可以查找 PT 影视资源、比较版本与离线分析标题。涉及清理、移动、重命名、映射、下载或人工裁决的操作留在 MediaFlow 内部，开放接口不提供任何网盘删改端点。

## 1. 从一个请求开始

1. 管理员登录 MediaFlow（唯一管理员账号 `admin`）后打开 **系统配置 → 开放 API**，按用途为每个调用方分配独立 Key。仅做巡检提单时勾选 `issue:submit`，无需授予全库只读权限。妥善保存首次展示的明文，管理列表不会再次显示它。
2. 对接 **`cd2spect`（含当前未修改的 0.6.0 版本）** 时，在同一管理页点击该 Key 的 **工单策略**，将核查模式设为 **整剧核查 · 兼容现版 cd2spect（`show_tree_compat`）**，填写允许核查的 TV 路径前缀（如 `/115/Library_incs/nas/电视剧`、`/115/Library_incs/nas.finish/电视剧`）与允许的存储域，**默认保持全部受控自动动作关闭（纯只读核查）**。
3. 调用方在密钥管理工具中配置 `MEDIAFLOW_OPEN_KEY`，通过 `X-API-Key` 或 `Authorization: Bearer <key>` 传递（每个请求选一种），勿写入 URL、日志或代码仓库。未启用有效 Key 时，业务接口与契约统一返回 `503 OPEN_API_DISABLED`。交互文档默认关闭，可用 `MF_OPEN_API_DOCS_ENABLED=true` 启用受保护的 `/api/open/v1/docs`。

```sh
BASE='https://mediaflow.example/api/open/v1'
curl -fsS -H "X-API-Key: $MEDIAFLOW_OPEN_KEY" "$BASE/openapi.json"
```

契约采用 OpenAPI 3.1，包含 18 项业务操作和两种终态事件。每个操作的 `x-any-of-scopes` 给出可用权限，具备其中一项即可。以下路径均省略 `/api/open/v1`。

| 权限 | 可用操作 | 数据范围 |
|---|---|---|
| `read:all` | R01–R09、I03、I04、P01、P04、P05 | 可读取所有调用方的工单与检索作业，不能单凭该权限提单或回源检索；不输出整剧提交能力头 |
| `issue:submit` | I01–I04 | 可创建工单、读取本 Key 的工单，不参与内部审批；配置整剧策略后在 I04 返回能力提示头 |
| `pt:search` | P01–P05 | 可检索、翻页、查本 Key 作业、离线分析标题，无下载权限 |

**管理面与开放面认证隔离**　v2.6.48 内置唯一管理员 `admin` 登录会话 Cookie 仅保护内部工作台与管理路由；`/api/open/v1/*` 独立维持 SHA-256 API Key + Scope + 可选单 Key `allowed_cidrs` 鉴权，不受网页登录状态影响。开放 API Key 仍不能访问内部管理接口。

### 1.1 v2.6.48 相对 v2.6.47 的变化与兼容性

| v2.6.48 变化 | 兼容说明与调用方操作 |
|---|---|
| 向后兼容扩展 `OpenApiErrorDetail`：保留原有必填 `field`、`reason`，新增可选字段 `index`（items 原始 0 起始下标）、`code`（条目级机器错误码）与 `external_issue_id`（原始输入存在且有效时返回） | 未设置的可选字段序列化时省略（`exclude_none=True`），旧客户端只读 `field`/`reason` 零破坏；调用方可根据 `index` 与 `code` 直接定位并剔除坏项 |
| `I02`（`POST /issues/batch`）422 参数校验与 400/403/404/409 业务校验均输出条目级结构化 `error.details[]`；业务受理拆分为**只读预校验 → 统一错误汇总 → 写事务并发复验与原子登记** | 同一校验阶段一次性收集全部可独立判断的业务坏项（含同一条目多字段错误、整剧模式已落库及批内重复 `external_issue_id` 内容冲突），顶层 HTTP 状态与 `error.code` 沿用数组顺序中第一个业务错误 |
| 保留整批原子受理，全局错误不伪造下标 | 存在任一坏项时零工单/零别名/零任务/零回执落盘；批次级 `Idempotency-Key` 冲突、空白 `Idempotency-Key`、认证失败（401）、权限不足（403）及 `items` 空数组等全局错误不伪造 `index` |
| 单条提单 `I01`（`POST /issues`）同步返回结构化 `field`/`code`/`external_issue_id`（不附带 `index`） | 保持原有 HTTP 状态、错误码与幂等行为不变 |

### 1.2 请求追踪、返回格式和分页

可用 `X-Request-Id` 传最多 128 个可打印 ASCII 字符，随响应头与 `meta.request_id` 返回。成功返回 `data` 与 `meta`，错误返回 HTTP 状态码、`error.code`、`error.message`、`error.details[]` 与 `meta`。分页默认第 1 页、每页 50 条、上限 200。`I04` 的 `updated_after` 统一按 UTC 微秒精度比对（兼容历史秒级记录），建议传带 `Z` 的 UTC 时间戳并保持至少 2 秒回看重叠，辅以按 `issue_id` 对账兜底。

## 2. 读取系统与媒体状态（R01–R09）

查询仅读取已有记录，不触发外部服务探测或实盘写操作。路径使用 CD2 以 `/` 开头的绝对路径。

| 编号与请求 | 参数和读取方法 |
|---|---|
| R01 `GET /system/overview` | `version`、运行态、当前 Key 与权限、受管根路径及最近一次内部服务探测摘要 |
| R02 `GET /tasks` | 任务 ID、名称、扫描根、类型、运行状态、五模块汇总和时间 |
| R03 `GET /seasons` | 支持 `tmdb_id`、`status`、`path_prefix`、`latest_only`、增量与分页；默认同路径仅取最新有效记录 |
| R04 `GET /seasons/by-path` | `season_path`、`show_path` 或旧参数 `path` 三选一，返回数组与核查证据、冲突、映射与人工确认 |
| R05 `GET /works/{tmdb_id}` | 按作品 ID 汇总各季、目录、多目录组、映射与人工确认，同作品多物理副本独立保留 |
| R06 `GET /anomalies` | 按 `kind`（`season_anomaly` / `review_needed` / `directory_group` / `empty_shell`）与增量分页 |
| R07 `GET /directory-ledger` | 按 `scope_root`、`ledger_status` 与增量分页读取历史盘点与清理审计 |
| R08 `GET /directory-groups` | 按 `tmdb_id` 或 `status` 查询同作品多目录组 |
| R09 `GET /governance-rules` | 返回生效跨条目映射、人工确认、当前 MP 实例补缺站点规则与整理复用规则 |

## 3. 剧集目录异常工单（I01–I04）

### 3.1 两种对接模式与能力协商

| 模式 | 适用场景 | 目标参数要求 | 默认写权限 |
|---|---|---|---|
| **整剧兼容模式（`show_tree_compat`）** | 兼容未修改的 `cd2spect 0.6.0`（推荐先启用） | 接受仅含 `show_path`（可选 `tmdb_id`、不含 `season_path`/`season_number`）的剧根请求，也接受显式 `scope="show_tree"` | 全只读（零台账写、零 MP 补刮、零删改） |
| **整剧正式模式（`show_tree_strict`）** | 升级后的正式整剧客户端 | 必须显式传 `target.scope="show_tree"` 与非空 `show_path`（可选 `tmdb_id`、`expected_directory_id`），拒绝省略 `scope` 或混传季参数 | 全只读（按需显式分库分项开启） |
| **传统单季模式（`legacy`）** | 既有 v2.6.46 单季巡检调用方 | 支持 `season_path`、`show_path + season_number` 或 `tmdb_id`；拒绝 `scope="show_tree"`（返 403） | 沿用 v2.6.46 原有行为 |

**能力探测（D01 + I04）**

- `GET /api/open/v1/openapi.json`（D01）在 `IssueTargetInput` 中声明可选枚举 `scope: "show_tree"` 与 `expected_directory_id`，并在 `OpenApiErrorDetail` 中声明可选字段 `index`、`code`、`external_issue_id`；不将单把 Key 的个人授权写进全局契约。
- `GET /api/open/v1/issues?page=1&page_size=1`（I04）按当前认证 Key 实时计算，**仅当**该 Key 具备 `issue:submit`、启用了整剧模式（`show_tree_compat` 或 `show_tree_strict`）且绑定了至少 1 条允许的 TV 前缀与存储域时，返回响应头：
  ```http
  X-MediaFlow-Issue-Capability: show_tree_v1
  ```
- 每次 `I01` / `I02` 受理均重新校验 Key 权限、存储域和路径段前缀；目标路径不能等于受管根或前缀自身，也不能越出前缀（如前缀 `/arc/TV` 拒绝 `/arc/TV` 与 `/arc/TV2/Show`）。

### 3.2 提交、批量校验错误定位与查单示例

| 编号与请求 | 成功结果 |
|---|---|
| I01 `POST /issues` | 等待期内终态返回 200；排队/处理中/待内部核处返回 202 与 `Location` 头 |
| I02 `POST /issues/batch` | 提交 `{"items":[...]}`（1–20 项），只读预校验全部条目、原子登记返回 202，批内串行执行；存在坏项时整批回滚并一次性汇总所有条目级错误明细 |
| I03 `GET /issues/{issue_id}` | 200，返回单条当前状态、`is_terminal`、冻结目标与终态 `result` |
| I04 `GET /issues` | 200，支持 `status`、`is_terminal`、`external_issue_id`（含整剧复用别名）、`tmdb_id`、`season_path`（匹配季/剧根）、`updated_after`（微秒对齐）与分页 |

**I02 批量校验错误明细契约（v2.6.48 新增）**

校验严格按三阶段顺序执行：**请求模型校验（422）→ 批次级幂等键校验（409，全局）→ 逐条业务只读预校验（400/403/404/409，全量收集）**。

```json
{
  "error": {
    "code": "PATH_OUT_OF_SANDBOX",
    "message": "批次校验失败，2 个条目不符合受理条件",
    "details": [
      {
        "field": "items.3.target.show_path",
        "reason": "目录路径 (/outside/TV/Show-D) 不在 MediaFlow 受管的 source_root 或 archive_root 子目录范围内",
        "index": 3,
        "code": "PATH_OUT_OF_SANDBOX",
        "external_issue_id": "cd2s-10003"
      },
      {
        "field": "items.7.target.tmdb_id",
        "reason": "未在已建档记录中找到 TMDB ID=99999 的目录，请在 target 中直接提供 season_path",
        "index": 7,
        "code": "TARGET_NOT_FOUND",
        "external_issue_id": "cd2s-10007"
      }
    ]
  },
  "meta": {
    "request_id": "req_example",
    "timestamp": "2026-12-29T04:00:00Z"
  }
}
```

- **调用方推荐拆批重试流程**：
  1. 一次提交 1–20 条工单并保存原始顺序、外部单号和批次 `Idempotency-Key`。
  2. 收到 422 / 400 / 403 / 404 / 409 错误时，若 `error.details[]` 包含带 `index` 的条目级错误，按 `index` 去重定位并暂缓不合格条目（必要时核对 `external_issue_id` 与 `code`）。
  3. 若属于批次级 `Idempotency-Key` 冲突（`details=[]`）、401/403 全局鉴权失败或网络超时等结果不确定场景，**停止自动拆批**，先按原幂等键或 I04 对账确认原请求状态。
  4. 确认本批明确未受理后，使用**新的** `Idempotency-Key` 重新提交剩余合格条目（保留合格条目的原 `external_issue_id`），并为下一阶段可能出现的校验错误设置有限次重试上限。

**示例 A：未修改的 cd2spect 0.6.0 手动请求（配合 `show_tree_compat` Key）**

```json
{
  "external_issue_id": "cds-0001",
  "target": {
    "show_path": "/115/Library_incs/nas.finish/电视剧/欧美剧集/示例剧 (2025) [tmdbid=301]",
    "tmdb_id": 301
  },
  "symptom": {
    "summary": "[Season 1] R_SEASON_EPISODE_NFO: E09 缺 NFO"
  },
  "wait_seconds": 8,
  "notify_webhook": false
}
```

**示例 B：正式整剧协议请求（`show_tree_strict` 或 `show_tree_compat`）**

```json
{
  "external_issue_id": "cds-tree-0001",
  "target": {
    "scope": "show_tree",
    "show_path": "/115/Library_incs/nas.finish/电视剧/欧美剧集/示例剧 (2025) [tmdbid=301]",
    "tmdb_id": 301,
    "expected_directory_id": "cd2_dir_9981"
  },
  "symptom": {
    "category": "unknown",
    "summary": "[剧根] R-17 缺少 tvshow.nfo\n[Season 2] R-27 缺 E02",
    "episodes": []
  },
  "wait_seconds": 0,
  "notify_webhook": false
}
```

**整剧受理不变量**

1. **受理身份冻结**：整剧工单从受理到结案，`target.show_path` 恒为原始规范化剧根，`target.season_path` 恒为 `""`，`target.season_number` 恒为 `null`；即使盘上只有 1 个季也绝不回填覆盖父单目标，分季证据全部落入内部明细表（`external_issue_findings`）。
2. **整剧活动单唯一去重**：同一 `(api_key_id, storage_zone, requested_show_path, requested_scope='show_tree')` 在 `queued / processing / pending_internal` 期间由 SQLite 部分唯一索引保障最多 1 张活动单。复用时保留原 `external_issue_id` 与原 `symptom`，并将新 `external_issue_id` 记入 `external_issue_aliases`（支持 `I04?external_issue_id=<新单号>` 查回原单；同号改写正文或同批内重复单号异参均在预校验阶段定位并返 `409 IDEMPOTENCY_CONFLICT`）。
3. **跨季结果不混淆**：整剧工单终态 `result` 中，单季专用字段 `before_season_status`、`after_season_status`、`local_episode_count`、`total_episodes` 固定为 `null`，`missing_episodes` 与 `duplicate_episodes` 固定为 `[]`；`summary` 写明覆盖季数、核查结论与边界说明，`detected_problems` 给出稳定的去重问题码。

### 3.3 整剧核查规则、受控动作与结案顺序

MediaFlow 收到整剧工单后**自行强读实盘取证**（备注仅展示给人看，不按备注执行命令）：

1. **全树读取与覆盖度**：检查剧根角色（拒绝季目录/文件；含多个不同 TMDB 子目录且无季无视频的疑似分类容器立即停止下钻并转 `pending_internal`），在受管范围内读父目录核对 `R-02` 同容器重复 ID 与 `expected_directory_id`，强制读取全部物理季、特别篇、`extras`/`.actors`/`extrafanart` 等辅助目录（上限 500 项）及非法子目录（深度/预算超限明确记为未覆盖分支，绝不静默通过）。
2. **Emby V1.2 核心规则覆盖**：
   - 剧根独立检验 `R-01`（TMDB 标签）、`R-02`（同容器重 ID）、`R-07`（缺季目录）、`R-08`（非法/非标/同号多季目录）、`R-09`（根散集）、`R-13`（空目录）、`R-17`（剧根 `tvshow.nfo`）、`R-18`（剧根 `poster/folder` 海报）；
   - 逐季独立检验 `R-10`（季内非法子目录）、`R-11`（辅助目录越限/嵌套/非法扩展名）、`R-19`（无有效正片）、`R-20`（每个实体视频逐文件精确比对同名非空 `.nfo`，绝不用 `season.nfo` 或他集 NFO 替代）、`R-21`（网盘冲突副本）、`R-22`（同内容重复版本，支持口径 B1 整季对称多规格豁免与不同配音/剪辑版共存）、`R-23`（孤儿伴生文件）、`R-24`（集号不可解析，支持 `S01E01E02` 无连字符多集）、`R-25`（跨季错放）、`R-26`/`R-27`（起始与连续性，`Season 0` 豁免）、`R-28`（孤立残缺分段剔除）、`R-29`（按期分段综艺双口径核验）、`R-30`（断崖异常集号剥离）、`R-31`（确认 0 字节文件）、`R-32`（`.strm` 虚拟流零容忍且不读取 URL）、`R-33`（刮削临时残留）、`R-34`（<1024B 且无缩略图疑似空壳 NFO）、`R-35`（读取失败或 `size_known=False` 未知大小短路衍生缺项，绝不升级为 0 字节或空目录）。
3. **受控自动动作（默认全关）**：
   - **源端季记录刷新（`allow_source_refresh`）**：仅限 `source_root`、全剧零异常零未覆盖、剧根与季快照未变化且不覆盖终态或人工确认记录，刷新后回读一致才计入 `AUTO_REFRESHED`。
   - **缺失配套补齐（`allow_source_scrape` / `allow_archive_scrape` + 分项资产开关）**：须同时满足七重门禁（无其他异常、无未覆盖、已验证 `mp_path_mapping_verified` 与 `mp_non_overwrite_verified`、逐集缺项走单文件调用、先落唯一 `ExternalIssueAction` 再调 MP 一次、写后只读轮询复验目标文件到位且既有视频/字幕/配套 0 变更、且不产出 R-34 空壳 NFO）。任一既有文件出现非预期变化立即停写、标 `uncertain` 并转人工，绝不自动删新文件。
4. **整剧结案优先级**：
   1. 存在未确认写动作（`dispatching` / `pending_verify` / `uncertain`） → `pending_internal`
   2. 剧根不存在或明确非法目标 → `rejected / INVALID_TARGET`
   3. 严重读取故障无法完成可信核查 → `failed / EXECUTION_ERROR`
   4. 管理员在工作台明确驳回 → `rejected / REJECTED_INTERNAL`
   5. 存在未覆盖分支或任意开放核查明细 → `pending_internal`
   6. 复验或人工处理后全部解决 → `resolved / INTERNAL_HANDLED`
   7. 全部由受控动作解决并复验通过 → `resolved / AUTO_SCRAPED`（优先）或 `resolved / AUTO_REFRESHED`
   8. 覆盖完整、0 发现、0 修改 → `resolved / NO_ISSUE_FOUND`

### 3.4 管理员在工作台如何配置与处置

1. **配置整剧对接策略**：进入 **系统配置 → 开放 API**，点击对应 `issue:submit` Key 的 **工单策略**，选择模式（推荐先选 `show_tree_compat`）、填写允许核查的 TV 路径前缀与存储域，保存后立即生效（受控自动动作默认全关）。
2. **查看与重查整剧待办**：进入 **系统配置 → 接口状态 → 待核处的外部工单**，支持按 **粒度（整剧核查/传统单季）** 与 **存储域（源端/归档库）** 筛选。整剧卡片首屏分栏呈现「外部上报（纯文本线索）」与「MediaFlow 已核实（按剧根与分季）」，折叠区展示覆盖季数、未覆盖分支与动作回执；源端/归档目标仅在核实关联时展示直达与复制路径，未关联明确显示「未关联」。
3. **只读「重新核查」**：在源端/归档库完成补片、清理或补刮后，点击卡片上的 **重新核查**（调用内部 `POST /api/tasks/external-issues/{issue_id}/recheck`），只读重读整剧目录并复算结案；不新建外部工单、不修改媒体文件。源端工作台单季操作也会自动触发对应整剧单的后台复验，但绝不因单季完成就提前关闭仍有其他季缺集的父工单。
4. **登记结论与并发保护**：点击 **填写结论**（内部 `POST /api/tasks/external-issues/{issue_id}/close`），弹窗明示当前剩余未消项数量，并附带 `expected_version` 乐观并发检查；若期间被他人结案或后台复验刷新版本，返回 `409` 并保留草稿供核对；存在未确认写动作时阻止直接选「已处理并核实」结案。

内部工作台端点（均受管理面登录会话或 `MF_AUTH_TOKEN` 保护，不出现在开放契约中）：
- `GET /api/tasks/external-issues/pending?page=1&page_size=20&scope=&storage_zone=`
- `GET /api/tasks/external-issues/{issue_id}`
- `POST /api/tasks/external-issues/{issue_id}/recheck`
- `POST /api/tasks/external-issues/{issue_id}/close`（支持可选 `expected_version`）
- `PATCH /api/system/settings/open-keys/{key_id}/issue-policy`

## 4. 检索 PT 资源与标题裁决（P01–P05）

延续 v2.6.46 完整能力：

| 编号与请求 | 输入与结果 |
|---|---|
| P01 `GET /pt/sites` | 脱敏站点目录、MP 默认索引站点与 MediaFlow 动漫/非动漫规则站点 |
| P02 `POST /pt/search` | 同步返回 200 或超时平滑转后台 202 + `snapshot_id` 翻页（超时范围 5–55 秒） |
| P03 `POST /pt/search/jobs` | 批量 1–20 项串行节流检索作业（固定 202） |
| P04 `GET /pt/search/jobs/{job_id}` | 查询异步批量作业进度与逐项结果 |
| P05 `POST /pt/torrents/analyze` | 纯离线解析 1–200 个种子标题与集号范围，不访问 MP 或站点 |

## 5. 终态通知、重启恢复与错误码

- **终态 Webhook（W01 / W02）**：沿用静态 URL + HMAC-SHA256 签名（`X-MediaFlow-Event`、`X-MediaFlow-Delivery-Id`、`X-MediaFlow-Timestamp`、`X-MediaFlow-Signature`），每项终态最多投递一次、不跟随重定向；未配置签名密钥或投递失败时通过 I03 / I04 轮询兜底。
- **启动重启恢复**：
  - 传统单季在途工单（`requested_scope != 'show_tree'` 且为 `queued`/`processing`）重启仍按 `failed / EXECUTION_ERROR` 收口；
  - 整剧在途工单（`requested_scope == 'show_tree'`）按 `external_issue_jobs` 持久任务续跑；若重启前存在 `dispatching`/`pending_verify` 状态的写动作，强制转入只读 `verify_action` 核验实盘，**绝不重复调用 MP**；
  - 所有 `pending_internal` 工单重启后完整保留。
- **常见错误码**：`400 INVALID_ARGUMENT`（参数组合冲突或 `show_tree_strict` 缺 `scope`）、`401 UNAUTHORIZED`、`403 FORBIDDEN_SCOPE` / `PATH_OUT_OF_SANDBOX`（未启用整剧策略、前缀或存储域越界）、`404 TARGET_NOT_FOUND`、`409 IDEMPOTENCY_CONFLICT`（同幂等键或同外部单号正文不一致） / `TARGET_AMBIGUOUS`、`410 SNAPSHOT_EXPIRED`、`422 VALIDATION_ERROR`（拒绝未声明字段）、`429 RATE_LIMITED`、`503 OPEN_API_DISABLED`。其中 `I02` 条目级错误均通过 `error.details[]` 返回 `index`、`code`、`field`、`reason` 及有效 `external_issue_id`。

## 6. 实现入口与验收

- 契约与鉴权：[open_v1.py](../../app/api/open_v1.py)、[open_v1.py (Schema)](../../app/schemas/open_v1.py)、[open_api_auth.py](../../app/core/open_api_auth.py)、[open_api_key_service.py](../../app/services/open_api_key_service.py)。
- 整剧核查与工单服务：[show_tree_inspector.py](../../app/services/show_tree_inspector.py)、[open_issue_service.py](../../app/services/open_issue_service.py)、[external_issue.py](../../app/models/external_issue.py)、[database.py](../../app/database.py)、[main.py](../../app/main.py)。
- 内部工作台与前端：[tasks.py](../../app/api/tasks.py)、[system.py](../../app/api/system.py)、[index.html](../../frontend/index.html)。
- 离线回归：`python -u tests/run_all_tests.py --jobs 6`。v2.6.48 新增 I02 批量校验专项验收：[test_v2648_i02_batch_validation.py](../../tests/test_v2648_i02_batch_validation.py)，延续 [test_v2647_show_tree_issues.py](../../tests/test_v2647_show_tree_issues.py) 与 [test_v2647_show_tree_ui.js](../../tests/test_v2647_show_tree_ui.js) 及全矩阵离线回归。
