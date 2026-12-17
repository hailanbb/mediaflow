# MediaFlow「资源下载」需求与交互方案 v2.6.36

> **当前基线**　MediaFlow v2.6.36 · 2026-12-17。本文先说明当前行为，再保留原有业务规则与历史案例。相同场景以当前版本说明为准。

## v2.6.36 目标缺集覆盖范围对照与未知字段诚实留空（2026-12-17）

- **目标缺集覆盖对比提示**　升级 `describeResourceCandidate` 与 `executeResourceSearch`：当结合目标待补缺集上下文检索或评估合集/散集候选时，在候选卡片显式对照目标缺口与当前资源的实际覆盖子集（如 `要补 E03、E05，此资源只覆盖 E03`），帮助用户推送前一眼识别“部分覆盖”与“完全覆盖”，避免把仅覆局部的合集误当全缺口补齐；纯站点检索卡片不伪造本地目录直达链接。
- **体积与做种数未知诚实呈现**　当站点未返回体积或做种数字段时保持留空或明确标注未知，严禁补零造假误导做种健康度判断。

| 验收 | 操作与预期 |
|---|---|
| D08 | 目标待补为 `E03、E05`、候选资源仅覆盖 `E03` 时，卡片显式展示覆盖差额对比提示；缺失体积或做种数时不伪造 `0 GB` 或 `0 做种`。 |

关联测试见 [v2.6.36 前端卡片与资源对照契约](tests/test_v2636_cards_and_direct_links_ui.js) 和 [后端下载单元测试](tests/test_moviepilot.py)。升级与恢复步骤见 [恢复手册](RECOVERY.md)。

---

## 明确提交结果和实际覆盖范围

### 适用范围

关键词、媒体 ID、完整媒体资料保留各自的提交路径。MP 确认接收只表示已受理，实际落地由整理与实盘复核确认。

### 操作与反馈

1. 订阅补缺优先使用结构化集号。只有标题时识别 S01E03、E03-E04 和动画常见的“ - 10 [WebRip]”。季号、年份和分辨率不构成集数证据。
2. 结果区分逐条受理、拒绝、结果待确认和已排队。部分成功保留各条回执。手动下载仍需显式勾选清理且指定集号，拒绝或未知时不清历史。

### 验收样例

- 已下载剧集的 Demo.S01.1080p 不触发第二次整季推送。Demo.S01E03 仅提供第 3 集证据。
- 拒绝后换种一条成功、一条无资源时，显示各自去向，禁止对整批再发一次。

关联测试见 [模块回归](tests/test_v2563_subscription_governance.py) 和 [跨模块回归](tests/test_v2631.py)。升级与恢复步骤见 [恢复手册](RECOVERY.md)。

---

本文对应「MoviePilot 运维 → MoviePilot 资源站搜索与下载」（即手动 PT 资源检索与推送下载模块），与《[剧集订阅智能清理需求与交互方案](MediaFlow剧集订阅智能清理需求与交互方案-v2.6.36.md)》《[电影订阅智能清理需求与交互方案](MediaFlow电影订阅智能清理需求与交互方案-v2.6.31.md)》《[媒体整理智能修复需求与交互方案](MediaFlow媒体整理智能修复需求与交互方案-v2.6.36.md)》同属 MoviePilot 运维域，职责严格解耦。本次变更见「v2.6.36 目标缺集覆盖范围对照与未知字段诚实留空」与「v2.6.27 运维交互」，第 0 节记录 v2.6.1 ~ v2.6.27 现行落地能力与实盘依据，第 1 ~ 6 节定义检索模式、媒体识别三层闭环、安全护栏、接口契约与验收场景。

---

## v2.6.27 运维交互

### 关键词搜索手动推送：自动媒体识别与 `/api/v1/download/add` 兜底

2026-12-08 实盘核查发现：在「MoviePilot 资源站搜索与下载」使用默认**关键词**模式搜索电影 `Girls Like Girls` 并点击推送 `Girls Like Girls 2026 2160p Peacock WEB-DL DDP 5.1 Atmos HDR10 H 265-CHDWEB` 时，页面报错：

> `提交下载失败: 下载失败: MoviePilot HTTP 500 (/api/v1/download/): Internal Server Error`

经只读核验实盘 MoviePilot 接口与 MoviePilot v2 `app/api/endpoints/download.py`、`app/core/context.py` 一手源码，定位根因如下：
1. 关键词搜索调用的是 MoviePilot `GET /api/v1/search/title`，该接口为纯站点检索、不做媒体识别，实盘返回的 15 条结果中 `media_info` 全部为 `None`。
2. 原 `POST /api/moviepilot/download` 路由将空 `media_info` 兜底拼凑为 `{"title": body.title}`（缺失 `type` 与媒体 ID），绕过了宽松校验并直接提交至 MoviePilot `POST /api/v1/download/`（添加下载·含媒体信息）。
3. MoviePilot `MediaInfo.from_dict()` 收到 `type=None` 的残缺载荷后，在 `DownloadChain.download_single()` 触发服务端未捕获异常并返回 `HTTP 500`。

v2.6.27 彻底废除 `{"title": body.title}` 假兜底，建立三层提交闭环：

| 输入载荷特征 | 处理策略 | 失败与完成回执 |
| --- | --- | --- |
| 已含完整 `media_info`（`has_recognized_media_info` 为真，含有效 `type`：`电影` / `电视剧` / `合集`；典型如电影/剧集 TMDB ID 模式搜索结果） | 直接提交 `POST /api/v1/download/`，零额外识别请求 | 按 MoviePilot 接收回执展示成功或拒收原因 |
| 缺少 `type`，但带有明确的 `tmdb_id` / `douban_id` / `media_id` | 直接调用 MoviePilot 官方 `POST /api/v1/download/add` 并透传对应 ID，由 MP 服务端按准确 ID 识别后再下发 | 避免标题模糊识别偏片，杜绝 500 |
| 无 `media_info` 或仅有未识别标题（典型如关键词搜索结果） | ① 先带种子 `title` 与副标题（`torrent_info.description` / `meta_info.subtitle`）调用 `GET /api/v1/media/recognize` 实时补齐完整 58 键 `media_info` 后提交 `POST /api/v1/download/`；② 若仍无法识别或识别请求异常，降级调用 `POST /api/v1/download/add` | 实时识别成功时在回执中展示自动识别结果（如 `自动识别：电影《互爱女孩 (2026)》`）；若 MP 明确返回「无法识别媒体信息」，提示用户改用「电影 TMDB ID」或「剧集 TMDB ID」模式搜索后再推送 |

同步升级前端卡片与推送载荷：
- `submitManualDownload()` 新增透传 `subtitle`（取 `torrent_info.description || meta_info.subtitle || ''`），确保中文副标题与类型线索完整送达 `recognize_media`。
- 搜索结果卡片在无季集标记且命中电影类型（`torrent_info.category / media_info.type / meta_info.type === '电影'`）时渲染专属 `电影` 绿色徽标，不再误标为 `散集/单集`。

---

## 0. v2.6.1 ~ v2.6.27 落地记录

> **隔离红线**：本模块收口于 `app/clients/moviepilot.py`（检索、媒体识别与下载客户端方法）、`app/api/moviepilot.py`（`/search-resources` 与 `/download` 路由）及 `frontend/index.html`（`#mpDownloadView`、`executeResourceSearch`、`submitManualDownload`），**不改动**五模块初检/归档/清源与订阅快照状态机。

### 0.1 已落地核心能力

- **三模式实时站点检索（v2.6.1）**：支持「关键词」「电影 TMDB ID」「剧集 TMDB ID」三种搜索方式，按媒体类型严格隔离 TMDB ID 命名空间（同一数字 ID 不会混查电影与剧集），页面最多展示 50 条候选并呈现标题、类型/集数徽标、分辨率、站点、体积与做种健康度。
- **诚实回执与按钮防重入（v2.6.1）**：手动推送仅在 MoviePilot 明确返回 `success: true` 时标记「已推送」；提交期间按钮禁用防重复连点，失败后立即恢复「重试推送」并透出 MoviePilot 真实错误详情。
- **按需清理转移历史护栏（v2.6.1）**：前端页面手动推送固定 `clean_transfer_history: false`，绝不顺带删除整理记录；外部脚本显式传入 `clean_transfer_history: true` 与 `episodes` 时，底层仅在下载被 MoviePilot 确认接收后按剧名 + 季号 + `tmdb_id` 清理指定集号历史，并强制 `deletesrc=False, deletedest=False`（100% 不删实体文件）。
- **关键词自动识别与 `/download/add` 兜底（v2.6.27）**：消除关键词搜索空 `media_info` 触发 MoviePilot `HTTP 500` 的系统性故障，自动通过 `/api/v1/media/recognize` 补齐 58 键 `media_info` 或优雅降级 `/api/v1/download/add`，并补充电影徽标识别。

### 0.2 现行核心代码、接口与测试

- **核心代码**：[app/clients/moviepilot.py](app/clients/moviepilot.py)、[app/api/moviepilot.py](app/api/moviepilot.py)、[frontend/index.html](frontend/index.html)。
- **专项测试**：[tests/test_moviepilot.py](tests/test_moviepilot.py)（`TestMoviePilotManualDownload`）、[tests/test_v261_moviepilot_ui.js](tests/test_v261_moviepilot_ui.js)、[tests/audit_frontend.js](tests/audit_frontend.js)。

---

## 1. 模块定位与设计边界

「MoviePilot 资源站搜索与下载」面向用户需要**临时手动找种、点选特定压制组/画质版本并一键交给 MoviePilot 下载整理**的场景（例如订阅尚未命中、想手动挑 4K HDR10/杜比视界指定发布组、或按 TMDB ID 精确查电影/剧集单种）。

| 相邻模块 | 职责边界 |
| --- | --- |
| **本模块（资源站搜索与下载）** | 用户主动输入关键词或 TMDB ID 实时查站，自行核对后单条推送，不修改订阅状态、不自动清源、不自动删整理历史 |
| **剧集 / 电影订阅智能清理** | 面向 MoviePilot 现有订阅清单的库存核验、批量补缺选种与安全退订 |
| **缺集待补模块** | 面向受控源库中实盘缺集的自动化选种补缺、意图落盘与在途对账 |
| **媒体整理智能修复** | 面向下载完成后 MoviePilot 整理失败记录的诊断、目标核查与重整理 |

---

## 2. 搜索模式与前端交互规范

### 2.1 搜索模式与参数校验

| 搜索模式 | 前端下拉值 | 校验规则 | 后端调用 MoviePilot 接口 | 返回 `media_info` 特征 |
| --- | --- | --- | --- | --- |
| 关键词 | `keyword` | 非空字符串 | `GET /api/v1/search/title?keyword=...` | 恒为 `None`（未识别） |
| 电影 TMDB ID | `movie` | 正整数 | `GET /api/v1/search/media/tmdb:{id}?mtype=电影` | 通常含完整 58 键 `media_info` |
| 剧集 TMDB ID | `tv` | 正整数 | `GET /api/v1/search/media/tmdb:{id}?mtype=电视剧` | 通常含完整 58 键 `media_info` |

- 输入框支持回车直接检索（拦截中文输入法组合态 `event.isComposing`），检索期间禁用「搜索资源」按钮并清空上次结果，单次最多渲染前 50 条。

### 2.2 候选卡片展示与按钮状态

- **类型 / 集数徽标**：
  - 无季集特征且 `torrent_info.category === '电影' || media_info.type === '电影' || meta_info.type === '电影'` → 绿色 `电影` 徽标；
  - 含整季包特征（`Complete`、`全集`、`全N集`、纯 `Sxx`）→ 紫色 `整季包` 徽标；
  - 其余按 `meta_info.episode_list` 或标题 `Exx` 展示集号，缺省展示 `散集/单集`。
- **关键核对信息**：完整种子标题、分辨率标签（`2160p` / `1080p` / `HD`）、站点名称、体积（GB）与做种数（`>= 2` 绿色标注「良好」，`< 2` 琥珀色标注「做种较少」）。
- **按钮状态流转**：`推送下载` → `提交中...`（禁用）→ 成功转为绿色 `已推送`（锁定）；失败弹出明确错误原因并恢复为可点击的 `重试推送`。

---

## 3. 媒体识别与提交下载三层闭环

### 3.1 MoviePilot v2 上游接口实盘事实

1. `GET /api/v1/search/title` 返回纯种子列表，`media_info` 恒为空；但 `torrent_info.description` 与 `meta_info.subtitle` 通常包含中文译名、别名与类型说明。
2. `GET /api/v1/media/recognize?title=...&subtitle=...` 可基于种子标题与副标题实时返回完整 58 键 `media_info`（实盘验证 `Girls Like Girls 2026 2160p Peacock WEB-DL DDP 5.1 Atmos HDR10 H 265-CHDWEB` 返回 `type: '电影'`, `title: '互爱女孩'`, `year: '2026'`, `tmdb_id: 1397485`）；非影视或无法识别内容（如 FLAC 音乐专辑）返回 `media_info: None`。
3. `POST /api/v1/download/`（添加下载·含媒体信息）要求 `media_in` 包含有效的 `type`（`电影` / `电视剧` / `合集`）；传入仅有 `title` 且 `type=None` 的字典会触发 `HTTP 500`。
4. `POST /api/v1/download/add`（添加下载·不含媒体信息）接受 `torrent_in` 与可选的 `tmdbid / doubanid / media_source / media_id`，由 MoviePilot 服务端自行识别后下发；识别失败时优雅返回 `{"success": false, "message": "无法识别媒体信息"}` 而非 500。

### 3.2 提交判定顺序

1. **校验完整识别**：`has_recognized_media_info(raw_media)` 要求 `media_info` 为非空字典、包含 `title / tmdb_id / media_id` 之一，且 `type` 属于 `{"电影", "电视剧", "合集"}`。
2. **分支 1（完整 `media_info`）**：直接调用 `mp.submit_download(raw_media, torrent)` → `POST /api/v1/download/`。
3. **分支 2（显式 ID 但缺 `type`）**：若 `raw_media` 含 `tmdb_id / douban_id / media_id`，直接调用 `mp.submit_download_without_media(torrent, ...)` → `POST /api/v1/download/add`，透传准确 ID 防止标题识别偏片。
4. **分支 3（空或未识别 `media_info`）**：
   - 先用 `torrent.title || body.title` 与 `torrent.description || body.subtitle` 调用 `mp.recognize_media(...)`；
   - 若识别出完整 `media_info`，调用 `mp.submit_download(recognized, torrent)` 并在成功消息中附带 `（自动识别：{类型}《{片名} ({年份})》）`；
   - 若识别返回 `None` 或抛出异常，自动降级调用 `mp.submit_download_without_media(torrent)`；若 MP 返回「无法识别媒体信息」，返回可读错误并引导改用电影/剧集 TMDB ID 搜索。

---

## 4. 接口、数据结构与安全护栏

| 接口或方法 | 路径 / 签名 | 职责与安全护栏 |
| --- | --- | --- |
| 资源检索接口 | `POST /api/moviepilot/search-resources` | 校验非空关键词或正整数 `tmdb_id`，透传 `media_type`（`tv` / `movie`），最多返回 50 条 |
| 手动下载接口 | `POST /api/moviepilot/download` | 接收 `title / subtitle / download_url / media_info / torrent_info` 及可选 `clean_transfer_history`；严禁伪造残缺 `media_info`；仅 `success === True` 返回 `ok=True` |
| 媒体完整识别校验 | `has_recognized_media_info(media_info)` | 严格校验 `type in {"电影", "电视剧", "合集"}` 且含核心标识，拦截缺 `type` 假载荷 |
| 实时媒体识别 | `MoviePilotClient.recognize_media(title, subtitle)` | 封装 `GET /api/v1/media/recognize`，仅当返回完整 `media_info` 时透出 |
| 免媒体信息提交 | `MoviePilotClient.submit_download_without_media(torrent_info, ...)` | 封装 `POST /api/v1/download/add`，校验 `has_valid_torrent_info`，支持按需透传 `tmdbid / doubanid / media_source / media_id` |
| 转移历史联动清理 | `clear_transfer_history_for_episodes(...)` | 仅当外部显式传 `clean_transfer_history=True` 与 `episodes` 且下载已受理时执行，固定 `deletesrc=False, deletedest=False`，绝不删实体文件 |

---

## 5. 验收场景

| 编号 | 输入或场景 | 可观察的通过条件 |
| --- | --- | --- |
| D01 | 关键词模式搜索电影（如 `Girls Like Girls`），返回条目 `media_info` 为空，点击推送 `Girls Like Girls 2026 ...-CHDWEB` | 不再伪造 `{"title": ...}` 触发 MP 500；自动调用 `recognize_media(title, subtitle)` 补齐 58 键 `media_info` 并调用 `POST /api/v1/download/` 成功接收，回执展示 `自动识别：电影《互爱女孩 (2026)》`（已通过） |
| D02 | 关键词模式搜索结果无法被 `recognize_media` 识别（如冷门/非影视资源） | 自动降级调用 `POST /api/v1/download/add`；若 MP 仍返回「无法识别媒体信息」，前端提示明确原因并引导改用「电影/剧集 TMDB ID」模式，按钮恢复「重试推送」（已通过） |
| D03 | 电影/剧集 TMDB ID 模式搜索结果自带完整 `media_info`（含有效 `type`） | 直接调用 `POST /api/v1/download/`，不产生冗余 `recognize_media` 请求，结果与媒体类型严格隔离（已通过） |
| D04 | 外部脚本调用 `/api/moviepilot/download` 仅传 `media_info={"tmdb_id": 1397485}`（缺 `type`） | 自动走 `POST /api/v1/download/add` 透传 `tmdbid=1397485`，不触发 500 也不因标题识别偏片（已通过） |
| D05 | `has_recognized_media_info` 边界输入检验 | `None`、`{}`、仅含 `title`、含 `type="未知"`、含 `tmdb_id` 但缺 `type` 均返回 `False`；含有效 `type`（电影/电视剧/合集）与标识返回 `True`（已通过） |
| D06 | 前端搜索卡片与失败回执交互 | 电影结果渲染 `电影` 徽标而非 `散集/单集`；`submitManualDownload` 透传 `subtitle` 且 `clean_transfer_history=false`；MP 拒收时按钮解锁恢复「重试推送」（已通过） |
| D07 | `clean_transfer_history=True` 联动清理安全红线 | 仅在下载成功受理后按指定集号与 `tmdb_id` 清理整理记录，底层强制 `deletesrc=False, deletedest=False`，实盘文件零删除（已通过） |

---

## 6. 核查范围与依据

- 本地代码与测试：[MP 客户端](app/clients/moviepilot.py)、[MP 代理路由](app/api/moviepilot.py)、[前端页面](frontend/index.html)、[后端单元测试](tests/test_moviepilot.py)、[前端运维页测试](tests/test_v261_moviepilot_ui.js)、[前端静态审计](tests/audit_frontend.js)。
- 相邻方案：[剧集订阅智能清理方案](MediaFlow剧集订阅智能清理需求与交互方案-v2.6.36.md)、[电影订阅智能清理方案](MediaFlow电影订阅智能清理需求与交互方案-v2.6.31.md)、[媒体整理智能修复方案](MediaFlow媒体整理智能修复需求与交互方案-v2.6.36.md)、[缺集待补方案](MediaFlow缺集待补模块需求与交互方案-v2.6.37.md)。
- 外部契约：[MoviePilot v2 download.py](https://github.com/jxxghp/MoviePilot/blob/v2/app/api/endpoints/download.py)、[MoviePilot v2 context.py](https://github.com/jxxghp/MoviePilot/blob/v2/app/core/context.py)。
