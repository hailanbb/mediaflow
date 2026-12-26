# MediaFlow 外部系统开放 API 需求与交互方案

**适用版本 v2.6.46** · [全部模块](README.md) · [安装](../INSTALL.md) · [恢复](../RECOVERY.md) · [版本记录](../VERSIONING.md)

外部巡检系统可以查阅台账、提交剧集目录异常和获取最终结论。检索客户端可以找影视资源、比较版本和分析集号。涉及清理、移动、映射或下载的决策留在 MediaFlow 内部。开放接口没有执行这些动作的端点。

## 1. 从一个请求开始

1. 管理员打开 **系统配置 → 开放 API**，按用途为每个调用方分配独立 Key。只做巡检提单时勾选 `issue:submit`，不用同时授予查看全库的权限。妥善保存首次展示的明文，管理列表不会再次显示它。
2. 调用方在自己的密钥管理工具中配置 `MEDIAFLOW_OPEN_KEY`，将下例域名替换为实际实例。使用 UTF-8、JSON 和 HTTPS。Key 放请求头，勿写入 URL、日志、截图或代码仓库。
3. 先获取契约，再按获授权的功能调用。未设置或未启用 Key 时，业务接口与契约都会返回 `503 OPEN_API_DISABLED`。交互文档默认关闭，可用 `MF_OPEN_API_DOCS_ENABLED=true` 启用受保护的 `/api/open/v1/docs`。

```sh
BASE='https://mediaflow.example/api/open/v1'
curl -fsS -H "X-API-Key: $MEDIAFLOW_OPEN_KEY" "$BASE/openapi.json"
```

契约采用 OpenAPI 3.1，包含 18 项业务操作和两种终态事件。每个操作的 `x-any-of-scopes` 给出可用权限，具备其中一项即可。以下路径均省略 `/api/open/v1`。同一 Key 支持 `X-API-Key` 或 `Authorization: Bearer <key>`，每个请求只选一种。

| 权限 | 可用操作 | 数据范围 |
|---|---|---|
| `read:all` | R01–R09、I03、I04、P01、P04、P05 | 可读取所有调用方的工单与检索作业，不能单凭该权限提单或回源检索 |
| `issue:submit` | I01–I04 | 可创建工单、读取本 Key 的工单，不参与内部审批 |
| `pt:search` | P01–P05 | 可检索、翻页、查本 Key 作业、离线分析标题，无下载权限 |

**管理面沿用 v2.6.45 的访问方式。** 创建首把 Key 不触发来源网段限制。`MF_OPEN_API_STRICT_ISOLATION` 和 `MF_INTERNAL_ADMIN_CIDRS` 保留兼容，不启用内部 IP 拦截。单把开放 Key 的 `allowed_cidrs` 只约束该 Key。开放 API 鉴权不会自动保护其他路径。对外只发布开放接口时，将反向代理放行范围限定到 `/api/open/v1/`。若同时对外提供管理面，请为内部接口设置管理令牌 `MF_AUTH_TOKEN` 或独立代理认证。

### 1.1 升级前要核对的行为

| v2.6.46 变化 | 调用方应做什么 |
|---|---|
| 同名幂等键按调用方和操作隔离。单独的提单、检索权限只能查看自己创建的记录 | 对账平台确需全库读取时使用有 `read:all` 的专用 Key。找不到别人的记录返回 404 |
| 工单和在线检索请求严格校验字段。同步检索超时范围为 5–55 秒 | 去掉未声明字段，特别是自定义执行策略、回调 URL。曾用 1–4 秒的客户端须调整超时 |
| 仅发送签名回调，每项终态最多尝试一次 | 原来只配 URL 的接收端要补签名密钥。未配置、签名未就绪或投递失败时可轮询 |
| R07 的目录与审计合并计算总条数，旧证据和规则按白名单返回 | 同时处理 `ledgers` 与 `audits`，依据 `has_next` 翻页。允许未知或缺失字段 |
| 批量提单在同一 SQLite 事务内受理 | 目标校验失败时整批未受理。修正后重新提交，不必逐项找已写入的半批工单 |

### 1.2 请求追踪、返回格式和分页

可用 `X-Request-Id` 传最多 128 个可打印 ASCII 字符。普通标识随响应头和 `meta.request_id` 返回。省略或非法时生成新标识。记录追踪号与业务单号即可定位调用，避免记录认证头。

```json
{
  "data": [],
  "meta": {
    "request_id": "check-20261226-01",
    "timestamp": "2026-12-26T03:20:00Z",
    "pagination": {
      "page": 1, "page_size": 50, "total": 0, "total_pages": 0, "has_next": false
    }
  }
}
```

业务成功返回 `data` 和 `meta`。错误以 HTTP 状态码和 `error.code` 判断。契约 JSON 和交互文档直接返回原生内容。集合默认从第 1 页开始，每页 50 条，上限 200。R03、R06、R07、I04 支持 `updated_after`，建议传带 `Z` 的 UTC 时间。记录本轮开始时间，翻完所有页再保存进度，下轮向前重叠 2 秒，按稳定标识覆盖。普通分页期间数据仍会变化，异常项离开列表时，可查 R04 或周期性全量对账。

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "请求参数校验未通过",
    "details": [{"field": "tmdb_id", "reason": "Input should be greater than or equal to 1"}]
  },
  "meta": {"request_id": "check-02", "timestamp": "2026-12-26T03:20:01Z"}
}
```

## 2. 读取系统与媒体状态

查询读取已有记录。系统概览读取最近的探测结果，不会因为轮询反复探测外部服务。路径值使用 CD2 中以 `/` 开头的绝对路径，请把中文、空格、方括号等作为单个查询参数编码。列表仅按受管目录返回对应记录。

| 编号与请求 | 参数和读取方法 |
|---|---|
| R01 `GET /system/overview` | `version`、运行态、当前 Key 与权限、受管根路径和服务配置。用 `service_health` 区分最近探测与未探测的 `unknown`，已配置不等于在线 |
| R02 `GET /tasks` | 任务 ID、名称、扫描根、类型、运行状态、五模块汇总和时间。尚未汇总时允许空对象 |
| R03 `GET /seasons` | 支持 `tmdb_id`、`status`、`path_prefix`、`latest_only`、增量及分页。默认同一规范化季路径只保留最新一条，再按状态筛选。显式传 `latest_only=false` 查历史 |
| R04 `GET /seasons/by-path` | `season_path`、`show_path` 或旧参数 `path` 三选一，结果为数组。剧根可能返回多季。读取集号覆盖、核查证据、冲突、生效映射与人工确认 |
| R05 `GET /works/{tmdb_id}` | 以作品 ID 汇总各季、来源与归档目录、多目录组、季映射与确认记录。同作品的多个物理副本各自保留 |
| R06 `GET /anomalies` | 可按 `kind` 选 `season_anomaly`、`review_needed`、`directory_group`、`empty_shell`，支持增量及分页。按物理剧季和目录统计，与首页按作品合并的数量可不同 |
| R07 `GET /directory-ledger` | 支持 `scope_root`、`ledger_status`、增量及分页。历史盘点行在 `data.ledgers`，清理审计行在 `data.audits`，合用一页。限定账本状态时仅包含关联目录的审计。不会启动实盘盘点，内部已下线的账本页面保持下线 |
| R08 `GET /directory-groups` | 按 `tmdb_id` 或 `status` 查多目录成员、候选目标、确认目标及当前状态 |
| R09 `GET /governance-rules` | 返回生效的跨条目季映射、人工确认、当前 MP 实例保存的补缺站点规则和整理复用规则 |

```sh
curl -fsSG -H "X-API-Key: $MEDIAFLOW_OPEN_KEY" "$BASE/seasons/by-path" \
  --data-urlencode 'season_path=/source/示例剧 (2026) [tmdbid=12345]/Season 2'
```

例如一个旧任务记作缺集，新任务已核实该路径完整。此时 R03 筛选缺集不应从旧任务中再取出该季。若同一作品有两个实际目录，R05 返回两份记录，调用方应先定位正确的季目录再提单。

## 3. 剧集目录异常工单

### 3.1 提交和查单

| 编号与请求 | 成功结果 |
|---|---|
| I01 `POST /issues` | 等待期内结案返回 200。新建且 `wait_seconds=0` 或正在处理、待内部核处时返回 202，响应头 `Location` 是本站查询路径 |
| I02 `POST /issues/batch` | 提交 `{"items":[单个工单请求]}`，1–20 项，固定 202。读取 `accepted_count`、`deduplicated_count`、按原顺序返回的 `items[].issue_id` |
| I03 `GET /issues/{issue_id}` | 200，读取 `status`、`is_terminal`、`target`、`storage_zone` 和 `result` |
| I04 `GET /issues` | 可筛选 `status`、`is_terminal`、`external_issue_id`、`tmdb_id`、`season_path`、`updated_after` 并分页 |

以下示例只使用虚构路径。实际提单时替换为 R04、R05 查到的路径。工单会启动内部体检，在满足条件时还会补刮元数据。只想查询时使用第 2 节的 GET 接口。

```json
{
  "external_issue_id": "patrol-20261226-001",
  "target": {
    "season_path": "/source/示例剧 (2026) [tmdbid=12345]/Season 2",
    "tmdb_id": 12345,
    "season_number": 2
  },
  "symptom": {
    "category": "duplicate_files",
    "summary": "发现两个标为 S02E03 的文件",
    "episodes": [3]
  },
  "wait_seconds": 0,
  "notify_webhook": true
}
```

- `target` 至少提供 `season_path`、`show_path`、`tmdb_id` 之一。推荐先传准确季目录。支持特别季 0。只给作品 ID 且有多个目录时会返回 409。路径不能越出受管目录，也不能是根目录本身。多个根存在嵌套时按更具体的范围判定。
- `external_issue_id` 最长 128 字符，用于外部对账。`symptom` 可省略，分类可选 `unknown`、`episode_count`、`duplicate_files`、`wrong_match`、`missing_metadata`、`redundant_dir`。说明最多 1000 字符，疑似集号最多 500 项。线索仅供诊断参考。
- `wait_seconds` 默认 10，取值 0–15。批量固定后台串行处理，不逐项等待。`notify_webhook` 默认开启，只有预先配置的接收端能收到通知。
- I01、I02、P03 可带 `Idempotency-Key`，最长 128 字符。24 小时内同一调用方、同一操作、相同请求重用原记录，同键改内容或更换批次顺序返回 409。传输中断重试要保持原键与正文不变。需要重新体检时使用新键。
- 即使更换幂等键，同一调用方同一物理季仍有活动工单时会复用原单，`deduplicated=true`。以返回的工单号为准。不同 Key 分开登记和回调。同剧的实际核查会互斥执行。

### 3.2 什么时候算处理完成

```text
queued → processing → resolved / rejected / failed
                    ↘ pending_internal → resolved / rejected
```

排队中与处理中可以间隔数秒轮询。看到 `pending_internal` 表示已交给内部工作台，此时降低轮询频率，等待人工或内部动作完成。只在 `is_terminal=true` 后读取最终结论。HTTP 200 表示查到了工单，业务结果以工单状态为准。

| 实际核验结果 | 处理与回执 |
|---|---|
| 盘上未发现问题 | `resolved / NO_ISSUE_FOUND`。缺少官方总集数时只说明观察范围，不据此宣称季末齐全 |
| 源季漏扫或旧状态错误，强刷和复核后正常 | `resolved / AUTO_REFRESHED`。记录检查时间，必要时为未建档源季建立托管记录 |
| 视频正常但缺少 NFO 或海报 | 满足条件时由 MP 补刮，再强刷目录。文件到位且视频清单未变化才返回 `resolved / AUTO_SCRAPED`。仅收到 MP 接受回执不足以判成功 |
| 缺集、分段不完整、多版本、零字节、身份冲突、多目录争议、视频清单变化或未核实刮削完成 | `pending_internal`，不自动删除、重命名或移动视频。归档库不创建源端清理任务 |
| 实盘确认目标不存在 | `rejected / INVALID_TARGET`。受理前发现目录越界直接返回 403 |
| 内部对应问题处理完成，或管理员明确核实、驳回 | `resolved / INTERNAL_HANDLED` 或 `rejected / REJECTED_INTERNAL`。不因其他季、其他问题的操作提前结案 |
| 上游失败、服务重启导致在途工单中断 | `failed / EXECUTION_ERROR`。核实原因后按需发起新一轮。重启不会将等待内部核处的记录判为失败 |

结果包含 `resolution_code`、`summary`、`detected_problems`、核处前后状态、可取得的本地与总集数、缺集和重复集号及完成时间。未知数值可为空。示例为结果对象节选。

```json
{
  "resolution_code": "INTERNAL_HANDLED",
  "detected_problems": ["duplicate_episode_versions"],
  "summary": "已核实第 3 集仅保留一个版本",
  "before_season_status": "review_needed",
  "after_season_status": "archive_ready",
  "missing_episodes": [],
  "duplicate_episodes": []
}
```

### 3.3 管理员如何处理

1. 打开 **系统配置 → 接口状态 → 待核处的外部工单 → 查看或刷新工单**。逐条查看源端或归档库、季号、系统诊断、原提单说明、集号、工单号与位置。CD2 网页地址可用时点 **查看目录**。
2. 源端需要处理副本、迁特别季或核对归属时，到对应工作台预览和执行。成功动作按实际范围与问题类型联动。仍有其他待核实问题时保留待办。归档库视频异常需由管理员核实。
3. 在其他系统核实完毕，或需要驳回时，点击 **填写结论**。检查工单号与目录，明确选 **已处理并核实** 或 **驳回，说明原因**，填写 1–500 字给提单方的说明，再点 **确认结案**。此操作只登记结果，说明会对外可见。
4. 若另一个管理员已结案，当前提交返回 409。先刷新查看状态。接口状态的定时刷新不覆盖正在填写的结论。

管理员列表与核处接口在内部 `/api/tasks/external-issues/` 下，沿用管理面认证，不出现在开放契约中。

## 4. 检索 PT 资源和分析标题

| 编号与请求 | 输入与结果 |
|---|---|
| P01 `GET /pt/sites` | 读取脱敏站点、MP 默认索引站点、MediaFlow 动漫与非动漫站点 ID。URL 仅保留协议及主机和端口 |
| P02 `POST /pt/search` | 同步结果返回 200。等待超时且允许转后台时返回 202、`data.job_id` 和 `Location`，用 P04 跟踪 |
| P03 `POST /pt/search/jobs` | 提交 1–20 个查询，形如 `{"queries":[{"keyword":"示例剧","season":2}],"notify_webhook":false}`。固定返回 202，批内串行执行，生产环境相邻项间隔 2 秒。不能传快照 |
| P04 `GET /pt/search/jobs/{job_id}` | 获取作业状态、进度和逐项结果。`queued`、`running` 为在途，`completed` 或 `failed` 为终态。部分成功时仍为 `completed`，检查 `failed_queries` 及每条 `results[].ok` |
| P05 `POST /pt/torrents/analyze` | 纯离线解析 1–200 个标题，不访问 MP 或站点。支持目标片名、别名、年份、TMDB、季号、预期集数和 `torrents` 数组 |

### 4.1 示例与参数

在 P02 中检索一部剧的第二季。示例使用 MP 默认站点，优先匹配 TMDB。MP 无结果且另给了片名时才允许回退。

```json
{
  "media_type": "tv",
  "tmdb_id": 12345,
  "keyword": "示例剧",
  "season": 2,
  "year": "2026",
  "expected_total_episodes": 10,
  "site_policy": "mp_default",
  "keyword_fallback": true,
  "min_resolution": "1080p",
  "min_seeders": 1,
  "dedup_cross_site": true,
  "page_size": 20
}
```

| 参数 | 约束和默认行为 |
|---|---|
| `media_type`、`season` | 默认 `tv`，季号 0–999，0 是特别季。`movie` 忽略季号 |
| `tmdb_id`、`keyword`、`aliases`、`year` | 除快照外至少提供正整数 ID 或非空片名。有 ID 时片名作为辅助。别名最多 20 个，年份是四位字符串 |
| `site_policy` | 默认 `mp_default`。`explicit` 需提供非空正整数 `site_ids`。`mediaflow_rule` 需指定 `category=anime` 或 `non_anime`，只在当前实例已保存的有效规则和仍启用站点的交集中检索。无可用站点应先修正规则 |
| `keyword_fallback`、`verify_identity` | 前者默认关，后者默认开。回退必须通过身份校验。关闭一般身份过滤仅影响列表，错片、错季等候选仍不得用于裁决 |
| `min_seeders`、`min_resolution`、`require_chinese` | 默认不限制做种数、清晰度和语言。分辨率门槛用空串、480p、720p、1080p 或 2160p。保留来源标注的 1012p、2025p 等实际高度，不将其冒充标准档位 |
| `scope_filter`、`dedup_cross_site` | 可按范围类别数组过滤。跨站合并默认关闭，开启后在 `site_sources` 中列出来源。指纹用于辨认候选，不包含下载凭据 |
| `sort_by` | 默认 `seeders_desc`。还支持 `mp_order`、`size_asc`、`size_desc`、`resolution_desc`、`score_desc` |
| `include_arbiter`、`expected_total_episodes` | 默认剧集返回裁决，电影不返回。预期总数为 1–2000，用于核对整季包声明 |
| `cache_mode`、`timeout_seconds`、`fallback_to_async` | 默认 `prefer_cache`、25 秒、允许转后台。用 `bypass_cache` 跳过已有缓存，同参在途查询仍会合并。禁止转后台且等待超时返回 504 |

### 4.2 读懂候选与翻页

每条 `data.items[]` 中，`torrent` 提供标题、来源、体积、做种、详情页和 `has_download_enclosure` 布尔值。`media_tags` 提供实际清晰度、编码、音轨及语言线索。`recognized_media` 描述识别到的作品。`identity_check` 给出核验结果。`episode_scope` 描述季号、集号、范围、证据来源与冲突。单项字段损坏时可标记 `data_incomplete`。客户端不要将不完整记录作为自动决策的依据。

范围包括电影 `movie`、单集 `single_episode`、多集 `multi_episode`、核实整季 `verified_season_pack`、仅声明整季 `claimed_pack`、多季 `multi_season`、只有季号 `season_only`、冲突 `conflict` 和未知 `unknown`。

剧集的 `arbiter_summary` 汇总整季包共识、最高观察集号、覆盖集号并集和统计。最高集号为 10 只能证明观察到了第 10 集的线索，不能据此断定全季 10 集、前 9 集已齐或作品已完结。年份、分辨率、音轨数字、特别篇和其他季号不应推高本季结果。

若 `meta.pagination.has_next=true`，将首页返回的快照 ID 原样带给同一 P02。只传页码时沿用该快照的筛选、排序、去重和页大小。翻页不触发 MP 搜索。异步作业使用对应 `results[i].snapshot_id` 和 `results[i].pagination`。

```json
{"snapshot_id":"snap_example","page":2}
```

快照默认在当前服务进程内保存 20 分钟。过期、重启或找不到该调用方的快照时返回 410，请从原始查询的第 1 页重建。使用 P05 可以在不产生站点访问的情况下检验标题解析。

```json
{
  "media_type": "tv",
  "show_title": "示例剧",
  "season": 2,
  "expected_total_episodes": 10,
  "torrents": [
    {"title":"示例剧.S02E03.1080p.WEB-DL","site_name":"示例站"},
    {"title":"示例剧.S02E04.2160p.WEB-DL","site_name":"示例站"}
  ]
}
```

### 4.3 回源限制

默认同时允许两路实时检索，每个 Key 默认每分钟 10 次检索回源，关键词回退另计。缓存命中、加入已有请求和快照翻页不额外消耗该检索配额。常规 API 请求仍受 Key 的每秒请求配额限制。调用端中断不会取消其他调用方正在等待的同一检索。批量作业逐项报告超限和失败，调用端不要因一条失败重发整批。

## 5. 终态通知与恢复

### 5.1 接收通知

在 **系统配置 → 开放 API** 为相应 Key 配置固定 URL 和签名密钥。轮询模式可完全留空。请求正文不能指定新地址。配置变化时，已建单记录保留受理时的目标，投递前复核 Key 是否有效、权限是否保留和地址是否一致。停用、过期、目标改变或缺少签名密钥时不会投递到新地址。

| 请求头 | 用途 |
|---|---|
| `X-MediaFlow-Event` | `issue.terminal` 或 `pt_search_job.terminal` |
| `X-MediaFlow-Delivery-Id` | 本次投递标识。业务方仍应用工单号或作业号去重 |
| `X-MediaFlow-Timestamp` | Unix 秒数字符串 |
| `X-MediaFlow-Signature` | `sha256=` 加 HMAC-SHA256 的十六进制结果 |

签名输入依次为时间戳、一个英文句点、原始 HTTP 请求体字节。请在解析 JSON 前验签。以下 Python 函数只验证签名。接收方还应校验时间窗口、事件名、业务标识和重复投递。

```python
import hashlib
import hmac

def verify_mediaflow(secret: str, timestamp: str, raw_body: bytes, signature: str) -> bool:
    if not timestamp.isascii() or not timestamp.isdigit() or not signature.isascii():
        return False
    message = timestamp.encode("ascii") + b"." + raw_body
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)
```

服务端在数据库里认领通知后释放连接，再以 POST 发送与查询结果一致的 `data`、`meta` 信封，超时配置为 5 秒，不跟随重定向。接收端应尽快返回 2xx。投递失败不会把已处理的业务改成失败。服务重启会处理仍处于待投递状态的终态记录。若在发送过程中中断，无法判定是否送达，记录为投递失败，避免重复推送。调用方应保留轮询兜底。

### 5.2 数据与版本恢复

- `MF_OPEN_API_KEYS` 和 `MF_OPEN_API_KEYS_FILE` 均可配置，默认文件在 `MF_DATA_DIR/open_api_keys.json`。同 ID 环境变量优先。页面签发的 API Key 只保存 SHA-256 摘要。回调签名密钥是另一项配置，须作为敏感数据保管。不要将配置、数据库或真实密钥文件提交至仓库。
- 工单和 PT 作业分别保存在 `external_directory_issues` 与 `open_pt_search_jobs`。新版本自动创建 `open_issue_submissions`，只保存幂等索引摘要、请求摘要、工单号列表和创建时间。它能在同一工单被多次归并后仍找回原受理结果。升级前已有的工单和作业不必清空。
- 运行中的工单或异步检索中断后，重启按失败收口，不自动重复操作源端。待内部核处记录保留。快照、并发合并和速率统计都在进程内，按项目默认的单进程部署使用。
- 升级前保存本地配置和数据快照。回退时按 [恢复手册](../RECOVERY.md) 取回对应标签和匹配的数据。Git 标签只保存程序源码，无法还原用户数据或撤销已经发生的网盘操作。

## 6. 出错时怎样处理

| HTTP 和业务码 | 调用方处理 |
|---|---|
| 400 `INVALID_ARGUMENT` | 检查定位条件、路径组合、空站点或缺少分类 |
| 401 `UNAUTHORIZED` | 确认 Key 未缺失、停用或过期 |
| 403 `FORBIDDEN_SCOPE` 或 `PATH_OUT_OF_SANDBOX` | 检查 Key 权限、该 Key 允许的调用地址和受管路径 |
| 404 `TARGET_NOT_FOUND` | 检查目标、调用方以及交互文档开关 |
| 409 `TARGET_AMBIGUOUS` 或 `IDEMPOTENCY_CONFLICT` | 前者补充具体路径，后者检查原请求体及幂等键 |
| 410 `SNAPSHOT_EXPIRED` | 原查询重新请求第 1 页 |
| 422 `VALIDATION_ERROR` | 读取 `error.details`，检查字段、取值、枚举、类型及批量上限 |
| 429 `RATE_LIMITED` | 按 `Retry-After` 秒数退避。批量作业中查看每条错误 |
| 500 `INTERNAL_ERROR` | 保存请求 ID、发生时间和操作名，交管理员核查 |
| 502 `UPSTREAM_ERROR` | 上游失败或结构不符。正常无资源为 200 和空数组 |
| 503 `OPEN_API_DISABLED` 或 `UPSTREAM_NOT_CONFIGURED` | 分别检查开放 Key 或上游服务配置 |
| 504 `UPSTREAM_TIMEOUT` | 检查上游耗时及是否允许异步降级 |

## 7. 实现入口与验收

- [网关和事件契约](../../app/api/open_v1.py)、[端点权限与限流](../../app/core/open_api_auth.py)、[请求与返回模型](../../app/schemas/open_v1.py)、[只读查询](../../app/api/open_reads.py) 共同定义外部可见字段与行为。
- [工单服务](../../app/services/open_issue_service.py) 负责路径定位、受理、核查和回写。[任务工作台](../../app/api/tasks.py) 与 [归档清理](../../app/api/archive.py) 根据内部处理结果联动。外部不能越过内部预览、确认和实盘核验。
- [检索与通知](../../app/services/open_pt_search_service.py) 管理检索、作业、通知及快照。[标题裁决](../../app/services/open_torrent_arbiter.py) 负责身份、范围和共识。
- 离线回归使用 `python -u tests/run_all_tests.py --jobs 4`。新增专项覆盖 [网关和受理](../../tests/test_v2646_open_gateway.py)、[查询](../../tests/test_v2646_open_reads.py)、[工单](../../tests/test_v2646_open_issues.py)、[检索](../../tests/test_v2646_open_pt.py)、[核处交互](../../tests/test_v2646_open_ui.js)。使用临时数据库和模拟上游，不需要运行中的生产服务。

建议接入验收依次进行只读查询、P05 标题分析、测试目录工单和静态回调。每一步同时核对 HTTP 状态、业务状态和目标 ID。回调接收端单独在自己的测试环境确认验签和去重。
