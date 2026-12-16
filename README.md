# MediaFlow

**当前版本 v2.6.34** · 2026-12-16 · [版本记录](VERSIONING.md) · [按版本恢复](RECOVERY.md) · [历史源码索引](VERSIONS.md)

MediaFlow 连接 CloudDrive2（CD2）和 MoviePilot（MP），把源库与归档库中同一作品的不同季分开核对。你可以从初检开始，决定哪些文件留在源端、哪些移入归档库、哪些缺集需要补齐。归档目录可供 Emby 或 Jellyfin 扫描。

| 你想做什么 | 从哪里开始 |
|---|---|
| 首次在 Windows 或 Docker 安装 | [快速启动](#快速启动) |
| 还原到指定版本或换机器 | 先查[历史索引](VERSIONS.md)，再按[恢复手册](RECOVERY.md)取源码并核对备份 |
| 升级正在使用的实例 | [先备份再升级](#升级与备份)，保留原应用和数据目录 |
| 了解应用会移动或删除哪些文件 | [五个治理模块](#五个治理模块)及[运维模块](#moviepilot-运维) |
| 排查失联、错季、误报、未收尾 | [操作说明](OPERATIONS.md) |

**仓库与个人数据分开保管。** 主仓 [hailanbb/mediaflow](https://github.com/hailanbb/mediaflow) 的 `master` 维护一套 Windows 和 Docker 共用源码。镜像 [hailanbb/media-tools](https://github.com/hailanbb/media-tools) 的 `main` 分为 `mediaflow-win` 和 `mediaflow-docker` 两个目录。下方命令以主仓为准。Git 只能取回已提交的程序、模板和文档。要恢复某天的任务、人工确认和操作记录，还需要你保存的对应数据快照、私有配置与相同挂载关系。

## v2.6.34 更新要点

- **PT 站点自动签到全天窗口顺延修复与仅展示连续 3 日异常站点**：修复 MoviePilot `AutoSignIn` 排在午后/晚间（如 `23:14`）执行时午后硬截断导致的未执行日误判全红与报错覆盖问题；顶部栏与「PT 站点自动签到 · 连续 3 日健康看板」均精简为**仅展示连续 3 日状态异常的站点**，正常站点与单日偶发波动自动隐藏。
- **顶部状态栏「豆瓣」后新增同款「NeoDB」连接状态**：支持 60 秒缓存轻量连通探测、悬停查看延迟/状态及点击 `scope=neodb` 即时重探。

## v2.6.33 更新要点

- **NeoDB 按需元数据桥接与季集快照兜底**：新增免 Token 的 `NeoDBClient` 与 Pass 3.5 补充层，仅在 TMDB 404/缺季、播期 `evidence_pending` 且豆瓣未命中或本地集数超出 TMDB 残缺集数时介入（常规剧季 0 额外请求）；支持原名检索破解跨译名分裂条目、反查 `douban_id` 直读豆瓣详情、恢复被删 TMDB 历史分季快照，并内置 `202` 异步抓取秒级跳过、`>=1.5x` 口径冲突保护与播期审慎判定；剧季详情页按需展示「NeoDB 补充资料」与外链。

## v2.6.32 更新要点

- **CD2 读接口指数退避与连接池安全重置**：`GetSubFiles` 与 `FindFileByPath` 遇到建连失败（`All connection attempts failed`）、超时或 `429/502/503/504` 时按 `1s → 2s → 4s → 8s` 退避重试，并在连接/协议异常时并发安全切换新连接池，写操作与业务 gRPC 错误不盲目重试。
- **初检末尾网络瞬断目录自动冷却串行补扫**：并发初检完成后，对仍残留的可恢复网络/超时失败目录（含阶段 1 根目录或单季 `Season X` 失败）自动冷却 2 秒并串行补扫 1 轮，同剧仅补扫失败季且去重合并，大幅降低短暂抖动造成的队尾大面积读取失败。

## v2.6.31 更新要点

- 订阅清理保留第 0 季，缺失季号不猜第一季。MP 嵌套整理队列也参与检查。批量改状态仅写回已核实的条目。
- 补缺不再把季号、年份、分辨率当集号。队列读取失败保留在途记录，多次对账不会重置提交时间。
- 实盘分类按真实目录名匹配，汇总待收尾数量独立于分页。实时刷新失败会提示，清理计划只允许认领一次，预览后新增的海报必须重新确认。
- 修复无后台任务的恢复请求、补刮候选被较新记录遮挡、历史 ID 窗口截断和签到日期误判。新增就绪检查、依赖锁定与数据快照工具。

## 快速启动

先取得仓库源码。下面两种部署方式都从仓库根目录执行，已有工作副本可直接进入该目录。

```sh
git clone --branch v2.6.34 https://github.com/hailanbb/mediaflow.git
cd mediaflow
```

### Windows

准备 Python 3.11 或 3.12。在 PowerShell 中创建虚拟环境、安装依赖，并在首次安装时复制配置模板。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

打开 `.env`，将 `MF_DATA_DIR=/app/data` 改为 `MF_DATA_DIR=./data`，再按下表填写服务地址和目录。从仓库根目录启动后，数据库位于 `data/mediaflow.db`。

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 18080
```

在本机浏览器打开 `http://127.0.0.1:18080`，按 `Ctrl+C` 停止服务。需要从局域网访问时，可将启动参数中的 `--host` 改为 `0.0.0.0`。原生启动的监听端口由 `--port` 指定（本地启动脚本默认使用 `18080`，避免与常见本机 `8080` 代理端口冲突）。

### Docker Compose

准备 Docker 和 Compose。在 NAS 或 Linux 终端运行以下命令创建配置文件。

```sh
test -f .env || cp .env.example .env
```

编辑 `.env`，填写服务与媒体目录，保留 `MF_DATA_DIR=/app/data`。Compose 将宿主机的 `./data` 挂载到该容器目录。配置完成后构建并启动服务。

```sh
docker compose up -d --build
docker compose ps
docker compose logs --tail=50 mediaflow
```

浏览器访问 `http://<服务器地址>:8080`。若宿主机的 8080 已被占用，可在 `.env` 中设置 `MF_PORT=18080` 后重新运行启动命令，用新端口访问。容器内部端口仍为 8080。[Compose 配置](docker-compose.yml) · [镜像构建文件](Dockerfile)

## 服务与路径配置

| 用途 | 配置项 | 填写依据 |
| --- | --- | --- |
| 读取云盘文件、执行归档或清理 | `MF_CD2_URL`、`MF_CD2_TOKEN` | CloudDrive2 服务地址及访问令牌。Docker 部署时使用容器可达的地址，容器里的 `localhost` 指向容器自身。 |
| 核对源库和归档库 | `MF_SOURCE_ROOT`、`MF_ARCHIVE_ROOT` | 分别填写下载整理后的源目录和归档目标根目录，使用 CD2 目录浏览器中看到的路径，例如 `/115/Media/Source` 与 `/115/Media/Archive`。 |
| 标识媒体库位置 | `MF_LIBRARY_ROOT` | Emby 或 Jellyfin 扫描的媒体库在 CD2 中对应的根目录。媒体库直接扫描归档库时，两项可填同一路径。 |
| 补缺、订阅与整理修复 | `MF_MP_URL`、`MF_MP_TOKEN` | MoviePilot 服务地址及 API 密钥。使用这些功能前，还需在 MoviePilot 配好相应的索引站点与下载器。 |
| 作品和季集元数据 | `MF_TMDB_API_KEY` | 需要使用自己的 TMDB API 密钥时，在 `.env` 中添加此项。 |
| 保存运行数据 | `MF_DATA_DIR` | SQLite 数据库、任务和操作回执所在的应用数据目录。Windows 和 Docker 的取值见上方启动步骤。 |

首次配置可对照模板，进阶设置（如最低做种数、最低分辨率和豆瓣备用通道）以配置定义为准。[环境变量模板](.env.example) · [配置定义](app/config.py) · [可选豆瓣代理](cloudflare-douban-proxy/README.md)

## 第一次巡检

1. 打开工作台，访问同一服务的 `/api/system/version` 确认运行版本。需要检查外部服务连通性时，查看 `/api/system/health`。
2. 点击 **新建初检任务**，先选择受控源目录下一个已知的分类目录，确认扫描范围后开始。可以先查看分类、集号和文件路径，再决定要执行哪些操作。
3. 打开相应模块的季卡片，核对源端、归档端和待处理清单。归档或副本清理要先预览，再确认执行。若文件已变化或提示 `needs_repreview`，重新预览并核对差异。
4. 执行后查看逐项回执。补缺任务被 MoviePilot 接收后，先进入等待入库状态，后续再按实际文件核对缺集。

## 五个治理模块

| 在工作台看到 | 为什么会进入这里 | 可以怎样处理 |
| --- | --- | --- |
| **待复核清理** | 同内容存在多个副本，同一作品分散在多个目录，或归档完成后源端仍有残留。 | 核对归并范围、保留和删除清单，分别处理目录归并与副本清理。[需求与交互方案](MediaFlow待复核清理模块需求与交互方案-v2.6.31.md) |
| **异常剧集** | 作品身份、季号、集数口径或文件读取证据存在冲突。 | 先重新核对资料与文件，根据证据修正归属或选择后续操作。[需求与交互方案](MediaFlow异常剧集模块需求与交互方案-v2.6.32.md) |
| **缺集待补** | 核对已知正片、分段及现有文件后，仍有缺口。 | 查看待补缺、本轮无合格资源和已推送待入库的条目，按所缺集选择搜索或推送。[需求与交互方案](MediaFlow缺集待补模块需求与交互方案-v2.6.31.md) |
| **齐全可归档** | 已完结，且现有文件覆盖归档所需的集数。 | 预览将移入的目标路径、已存在的文件及保留项，确认后查看逐季回执。[需求与交互方案](MediaFlow齐全可归档模块需求与交互方案-v2.6.34.md) |
| **连载留源** | 已确认仍在连载，或处于待播阶段。 | 保留源目录并跟踪播期和库存变化，在后续巡检中重新判定。[需求与交互方案](MediaFlow连载留源模块需求与交互方案-v2.6.31.md) |

初检区分作品季数、源目录数和文件数。同一作品分散在多个源目录时，可先在「待复核清理」查看目录归并预览。若已在网盘外部移走某季，在提供该操作的卡片上选择「确认源已移删」，等待 CD2 重新核对目录。[五模块分流设计](MediaFlow五模块处理流程重构与智能清理方案-v2.5.44.md)

## MoviePilot 运维

- **剧集订阅清理**按作品和季核对 CD2 库存（含独立占号正片级衍生期与视频文件总数）。站点结果分为可补缺、本轮无合格资源、待核实和已在下载（配备独立二级快速筛选分段工具栏与一键下载队列对账）；活跃连载支持按 TMDB 已播集数按需筛查补缺且锁定禁批量退订，断更/死种/短剧/异常单卡与批量退订删源采用并发删源与实时进度展示，在无其他季时自动连删纯刮削源剧集目录。[剧集方案](MediaFlow剧集订阅智能清理需求与交互方案-v2.6.31.md)
- **电影订阅清理**同时考虑发行状态、入库情况和本轮站点结果。可保留订阅、推送合格资源或取消订阅，电影退订保留本地影片。[电影方案](MediaFlow电影订阅智能清理需求与交互方案-v2.6.31.md)
- **媒体整理修复**从接管基线之后新增的失败记录开始。自动联动 CloudDrive2 归档库识别已完备入库剧集并免重拷结案，针对 `copy 失败` 无目标路径记录主动只读核查预期落盘目标（已落盘自动结案、残缺转冲突），批量执行自动透传目录级刮削配置，先完成全量目标预览再通过异步队列投递，实时对照 MoviePilot 整理队列、后续历史与目标存储自动核验落地、按目标目录去重自动补刮削元数据或回流异常；前端按电影/剧集自适应表单，并支持卡片直达预览/核实、一键整理全部就绪、防误触搁置与批量恢复、「已解决」按近 3/7/30 天筛选与手动/全部清除，以及跳过与搁置记录的勾选批量删除、一键清空与历史 ID 防回灌。[整理修复方案](MediaFlow媒体整理智能修复需求与交互方案-v2.6.31.md)
- **手动资源下载**可按关键词、电影 TMDB ID 或剧集 TMDB ID 搜索（电影结果独立标注「电影」徽标）。核对资源标题、站点、体积和做种数后推送；关键词搜索缺少 `media_info` 时自动调用 MoviePilot 实时识别补齐（识别失败降级 `/api/v1/download/add` 并返回明确指引，杜绝 `HTTP 500`），页面依据 MoviePilot 的接收回执显示结果。[资源下载方案](MediaFlow资源下载需求与交互方案-v2.6.31.md)

## 升级与备份

1. 在正在运行的版本上核对 `/api/system/version`，记录来源提交、运行端口、数据目录、Docker 挂载和媒体根路径。先等写入结束，再停止服务。
2. 按[恢复手册](RECOVERY.md)把数据备份到项目之外。私有配置单独保管，不要放进 Git。保留快照原件，仅对副本试升级。
3. 在新目录安装目标版本。启动时会补充缺少的表和列。旧程序不能保证理解较新数据库，回退要配对旧版快照。
4. 核对版本、就绪、任务数和未完成回执后，重新生成旧的操作预览。不要同时运行两个指向同一数据库或媒体目录的后台实例。

## 开发与验证

后端使用 FastAPI 和 SQLite，工作台页面、样式和图标随仓库提供。修改前端样式时，再到仓库根目录运行 `npm ci --prefix scripts/frontend-assets` 和 `npm run build --prefix scripts/frontend-assets`。[后端入口](app/main.py) · [工作台页面](frontend/index.html) · [前端资源构建](scripts/frontend-assets/package.json)

回归套件同时使用 Python 和 Node.js。在已安装项目依赖、可调用 `node` 的环境中运行以下命令。第一条运行常规离线套件，第二条追加历史专项。`--live` 会连接实际服务，供单独准备的验收环境使用。[测试入口](tests/run_all_tests.py)

```sh
python tests/run_all_tests.py
python tests/run_all_tests.py --extended --jobs 4
node --test cloudflare-douban-proxy/tests/worker.test.mjs
```

## 反馈与许可

欢迎提交 Issue 或 Pull Request。报告问题时可附上运行版本、部署方式、涉及的模块和脱敏回执，便于定位是哪一步产生了差异。

项目声明采用 MIT 许可。当前仓库根目录尚未附上项目级 `LICENSE` 正文。随工作台分发的字体和样式各附许可文本。[Font Awesome 许可](frontend/assets/LICENSE-fontawesome.txt) · [Tailwind CSS 许可](frontend/assets/LICENSE-tailwind.txt)
