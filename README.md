# MediaFlow

MediaFlow 是面向 115 网盘、CloudDrive2 和 MoviePilot 的媒体库整理工作台。它读取源库与归档库中的实际文件，按作品和季核对剧集，再把需要处理的项目分到五个模块。归档后的媒体目录可供 Emby 或 Jellyfin 扫描。

**当前源码 v2.6.18** 全面升级「电视剧订阅治理」：CD2 实盘集数统计对齐初检 `is_slot_eligible_derivative` 口径（纳入独立占号的 `会员Plus / 加更 / 纯享 / 超前` 等正片级衍生期并展示实盘视频文件总数，消除综艺集数漏算与重复搜种）；打通四类待清理剧集单卡「取消订阅+删源」、同季衍生视频兼容与删空唯一季后源端纯刮削剧集根目录（含 `tvshow.nfo`、海报及 `.actors` 等附属图目录）自动连删及 CD2 强刷闭环（`全季完结` 与电影严格保持仅退订）；并为「🔵 活跃连载」补齐严格按 TMDB 已播日期过滤的按需缺集资源筛查、单卡即时查源与一键补缺下载能力（锁定禁批量退订）。v2.6.17 全面加固「MoviePilot 媒体整理修复」：兼容上游未创建子目录触发的 `storage/list` `HTTP 500` 父目录溯源探活，打通 CloudDrive2 归档库（`MF_ARCHIVE_ROOT`）跨库完备核验免重拷自动结案（杜绝已归档做种剧回写源库与 FUSE 脏缓存 `copy 失败`），补齐异步投递后后台新失败即时回流待处理，并将全流程交互升级为非阻塞 Toast 轻提示与「一键整理全部就绪 / 立即核验全部 / 一键退回空闲项 / 全部恢复待处理」批量快捷操作。v2.6.16 精简任务顶栏重复按钮（收拢为「重新核算 · 重新初检 · 删除任务」，低频实盘账本保留在侧边栏与对账条明细入口），并将归档未收尾处理重构为按需展示的独立上下文操作卡片（`<details>` 默认折叠明细 + 内联非阻塞状态反馈）。v2.6.15 修复后续新归档批次遮蔽前序未收尾回执的问题（`historical_pending` 跨批次常驻透出）。v2.6.14 升级符合归档条件剧集的全量移入归档库与源剧根自动清除闭环（兼容 `background.jpg`、`show4kbackground.jpg`、4K 背景海报、主题音乐与 `.actors`/`extrafanart` 等刮削附属图目录，归档已有同名刮削保持原件零覆盖并自动清源，仅在含其它未满足归档条件的季目录时留源）。v2.6.12 打通分段保留版本归档与同剧多季同批归档的源剧根自动收尾闭环，治理同 `[tmdbid]` 祖孙目录嵌套，新增独立于任务的 CD2 实盘顶层目录账本与外层收尾独立预览接口，严格分列实盘目录数与作品季数并永久保留收尾审计回执。v2.6.11 保护《萌娃当家》等带 Kids 发行标记的衍生视频，清理回执单列部分执行。v2.6.10 修复综艺缺号口径与尾项识别，缺集提示附上具体编号区间。v2.6.9 将核对结果改为逐季分组回执，明确移出异常的去向和仍需核实的原因。v2.6.8 新增异常剧集智能核对所选，修复期数与流水集号混用及已核实连载的附件季分流。详见 [44 季核查报告](MediaFlow综艺44季异常核查-v2.6.8.md)。v2.6.7 新增整期文件与完整 Part 分段混合覆盖核验，修复综艺已收齐分段却仍报期号待核对的问题，运行验收待完成。v2.6.6 修复了详情与手动复核弹窗「直达源目录／直达归档目录」按钮对齐 CloudDrive2 Web UI 真实路由参数（`/?page=files&path=`），并对未创建归档季与已清理源季子目录提供上级目录智能降级，延续归档分段覆盖核验与整理修复自动补刮削优化。首次安装可从下方快速启动开始，已有部署可直接查看升级说明。[版本记录](VERSIONING.md)

[快速启动](#快速启动) · [服务与路径配置](#服务与路径配置) · [第一次巡检](#第一次巡检) · [五个治理模块](#五个治理模块) · [MoviePilot 运维](#moviepilot-运维) · [升级与备份](#升级与备份)

## 快速启动

先取得仓库源码。下面两种部署方式都从仓库根目录执行，已有工作副本可直接进入该目录。

```sh
git clone https://github.com/hailanbb/mediaflow.git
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
| **待复核清理** | 同内容存在多个副本，同一作品分散在多个目录，或归档完成后源端仍有残留。 | 核对归并范围、保留和删除清单，分别处理目录归并与副本清理。[需求与交互方案](MediaFlow待复核清理模块需求与交互方案-v2.6.12.md) |
| **异常剧集** | 作品身份、季号、集数口径或文件读取证据存在冲突。 | 先重新核对资料与文件，根据证据修正归属或选择后续操作。[需求与交互方案](MediaFlow异常剧集模块需求与交互方案-v2.6.12.md) |
| **缺集待补** | 核对已知正片、分段及现有文件后，仍有缺口。 | 查看待补缺、本轮无合格资源和已推送待入库的条目，按所缺集选择搜索或推送。[需求与交互方案](MediaFlow缺集待补模块需求与交互方案-v2.6.12.md) |
| **齐全可归档** | 已完结，且现有文件覆盖归档所需的集数。 | 预览将移入的目标路径、已存在的文件及保留项，确认后查看逐季回执。[需求与交互方案](MediaFlow齐全可归档模块需求与交互方案-v2.6.16.md) |
| **连载留源** | 已确认仍在连载，或处于待播阶段。 | 保留源目录并跟踪播期和库存变化，在后续巡检中重新判定。[需求与交互方案](MediaFlow连载留源模块需求与交互方案-v2.6.12.md) |

初检区分作品季数、源目录数和文件数。同一作品分散在多个源目录时，可先在「待复核清理」查看目录归并预览。若已在网盘外部移走某季，在提供该操作的卡片上选择「确认源已移删」，等待 CD2 重新核对目录。[五模块分流设计](MediaFlow五模块处理流程重构与智能清理方案-v2.5.44.md)

## MoviePilot 运维

- **剧集订阅清理**按作品和季核对 CD2 库存（含独立占号正片级衍生期与视频文件总数）。站点结果分为可补缺、本轮无合格资源、待核实和已在下载；活跃连载支持按 TMDB 已播集数按需筛查补缺且锁定禁批量退订，断更/死种/短剧/异常单卡与批量退订删源在无其他季时自动连删纯刮削源剧集目录。[剧集方案](MediaFlow剧集订阅智能清理需求与交互方案-v2.6.18.md)
- **电影订阅清理**同时考虑发行状态、入库情况和本轮站点结果。可保留订阅、推送合格资源或取消订阅，电影退订保留本地影片。[电影方案](MediaFlow电影订阅智能清理需求与交互方案-v2.6.2.md)
- **媒体整理修复**从接管基线之后新增的失败记录开始。自动联动 CloudDrive2 归档库识别已完备入库剧集并免重拷结案，批量执行自动透传目录级刮削配置，先完成全量目标预览再通过异步队列投递，实时对照 MoviePilot 整理队列、后续历史与目标存储自动核验落地或回流异常，并支持一键整理全部就绪、补刮削已入库季目录及批量恢复搁置记录。[整理修复方案](MediaFlow媒体整理智能修复需求与交互方案-v2.6.17.md)
- **手动资源下载**可按关键词、电影 TMDB ID 或剧集 TMDB ID 搜索。核对资源标题、站点、体积和做种数后推送，页面依据 MoviePilot 的接收回执显示结果。

## 升级与备份

升级前停止 MediaFlow，备份当前的 `.env` 和整个应用数据目录，保留原目录及挂载关系。SQLite 使用 WAL 模式，停服后备份整个目录可一并保留数据库相关文件。

- **Docker Compose** 部署在本地 `master` 分支时，先运行 `docker compose stop mediaflow`，完成备份后运行 `git pull --ff-only` 和 `docker compose up -d --build`。
- **Windows** 在运行窗口按 `Ctrl+C`，完成备份后更新代码，用项目虚拟环境重新安装 `requirements.txt`，再按上方命令启动。
- 从 v2.5.x 升级后刷新浏览器，重新打开归档或副本清理预览。自编脚本执行这两类操作时，使用本次预览返回的 `plan_id`。v2.6.1 的手动下载接口若需联动清理旧整理记录，须显式指定 `clean_transfer_history=true` 和集号。[版本与接口变更](VERSIONING.md)

## 开发与验证

后端使用 FastAPI 和 SQLite，工作台页面、样式和图标随仓库提供。修改前端样式时，再到仓库根目录运行 `npm ci --prefix scripts/frontend-assets` 和 `npm run build --prefix scripts/frontend-assets`。[后端入口](app/main.py) · [工作台页面](frontend/index.html) · [前端资源构建](scripts/frontend-assets/package.json)

回归套件同时使用 Python 和 Node.js。在已安装项目依赖、可调用 `node` 的环境中运行以下命令。第一条运行常规离线套件，第二条追加历史专项。`--live` 会连接实际服务，供单独准备的验收环境使用。[测试入口](tests/run_all_tests.py)

```sh
python tests/run_all_tests.py
python tests/run_all_tests.py --extended
```

## 反馈与许可

欢迎提交 Issue 或 Pull Request。报告问题时可附上运行版本、部署方式、涉及的模块和脱敏回执，便于定位是哪一步产生了差异。

项目声明采用 MIT 许可。当前仓库根目录尚未附上项目级 `LICENSE` 正文。随工作台分发的字体和样式各附许可文本。[Font Awesome 许可](frontend/assets/LICENSE-fontawesome.txt) · [Tailwind CSS 许可](frontend/assets/LICENSE-tailwind.txt)
