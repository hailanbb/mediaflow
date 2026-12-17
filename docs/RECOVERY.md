# MediaFlow 版本恢复手册

适用于主仓 [hailanbb/mediaflow](https://github.com/hailanbb/mediaflow)。[版本索引](VERSIONS.md) · [操作说明](OPERATIONS.md) · [首页](../README.md) · [首次安装](INSTALL.md)

**恢复的基本单位是一份源码、一份匹配的数据快照、一套私有配置和原来的挂载关系。** 例如要回到 2.6.30，请使用 2.6.30 的源码和升级前的 2.6.30 数据。下载旧程序不会自动得到那天的任务记录，也不会撤销已经执行的网盘删除、移动、MP 退订和下载。

## 1. 先确定手上有什么

| 当前情况 | 处理方式 |
|---|---|
| 只有 GitHub 仓库 | 取回目标源码，按首次安装重新配置，用新空库启动。历史人工确认和任务无法从 Git 重建 |
| 有旧版完整 data 和私有配置 | 保持原件不动，在新目录还原副本。确认版本、路径和数据后再切换 |
| 只有新版数据库，想用旧程序 | 先保存现状。找回旧备份或用旧版新库独立试运行。不要把新版数据库直接交给旧程序 |
| 只想撤回刚刚的程序升级 | 先停新服务，切回此前保留的旧部署及旧数据副本。检查升级后外部系统发生了哪些变化 |
| 换电脑、换 NAS、Windows 改 Docker | 同一版本复制应用数据并转换路径配置。SQLite 和快照中已有的媒体逻辑路径须能在新环境下命中同一目录 |
| 需要多年后还能离线恢复 | 除数据和配置外，保留源码归档、Python 安装器和对应平台的 wheel，或保存经过验证的容器镜像。GitHub 标签不保证外部包和基础镜像永久可用 |

### 哪些东西需要另外保管

- **配置**　将现用 `.env` 按自己的私密备份方式单独保存，记录对应主机、端口和版本。不要提交到 GitHub、贴进 Issue 或放进 `data`。模板 `.env.example` 不包含你的实际连接信息。
- **应用数据**　以实际 `MF_DATA_DIR` 为准，包括 `mediaflow.db`、推荐批次 JSON、其余应用文件。不要在服务运行中只复制一个数据库文件。Docker 默认宿主机目录是 Compose 文件旁的 `./data`，自定义挂载请先核对。
- **外部状态**　记录 CD2 源目录、归档目录、媒体库根、MP 实例、下载器和存储挂载对应关系。应用备份不包含这些服务的数据或视频。应用数据也可能带有私密路径和站点信息，应限制访问并放在项目外。
- **版本信息**　访问正在运行实例的 `/api/system/version`，记录显示的版本。在源码目录执行 `git rev-parse HEAD` 和 `git status --short`。有未提交改动时另存修改文件。脚本读取所指目录的版本，不能判断旧进程是否已经重启。

## 2. 取回指定版本，不覆盖现用目录

以下示例使用 Windows PowerShell 7。把目录改成你自己的位置。目标目录应当不存在，示例故意把工具、旧部署、恢复目录和备份分开。克隆后核对提交和源码版本。不要在当前工作目录执行强制重置。

```powershell
$Repo = 'https://github.com/hailanbb/mediaflow.git'
$Version = 'v2.6.30'
$Target = 'E:\MediaFlow-Recovery\restore-v2.6.30'
git ls-remote --tags $Repo "refs/tags/$Version" "refs/tags/$Version^{}"
git clone --branch $Version --single-branch $Repo $Target
if ($LASTEXITCODE -ne 0) { throw '未成功获取目标版本' }
git -C $Target rev-parse HEAD
git -C $Target describe --tags --exact-match
Get-Content -LiteralPath (Join-Path $Target 'app\config.py') -Encoding utf8 | Select-String '^VERSION'
```

附注标签查询会有两行，带 `^{}` 的那行才是目标提交。按标签检出时出现 `detached HEAD` 属正常现象。要长期固定版本就留在这里，不要再执行 `git pull`。详见 [Git clone 说明](https://git-scm.com/docs/git-clone)。

**没有标签时**，在[版本索引](VERSIONS.md)查“提交”行。以下演示检查 2.6.26。请使用另一个新目录，不要对前面的目标目录重复执行。

```powershell
$Target = 'E:\MediaFlow-Recovery\restore-v2.6.26'
git clone https://github.com/hailanbb/mediaflow.git $Target
if ($LASTEXITCODE -ne 0) { throw '克隆未完成' }
git -C $Target switch --detach e1bd925
if ($LASTEXITCODE -ne 0) { throw '提交不存在或短哈希不唯一，请改用完整哈希' }
git -C $Target rev-parse HEAD
git -C $Target show HEAD:app/config.py | Select-String '^VERSION'
```

**早期双目录标签**，在克隆后把 Windows 的 `$Target` 改成 `Join-Path $Target 'mediaflow-win'`，Docker 则进入 `mediaflow-docker`。若使用 ZIP 下载，请从对应标签的代码页面下载，解压后定位包含 `app/config.py` 的目录。ZIP 没有 Git 元信息，需另记来源 URL 与完整提交号。

## 3. 停服与备份

1. 停止发起新的归档、清源、补缺和退订。等写任务收尾，记录异常、进行中和待核实项目。
2. Windows 前台运行时在对应服务窗口按 Ctrl+C，等待退出。Docker 在旧部署目录执行 `docker compose stop mediaflow` 后用 `docker compose ps -a` 确认。不要删除旧容器、卷、镜像或数据目录。
3. 使用下方工具对**旧目录**备份。老版本没有脚本时，单独克隆 v2.6.31 作为工具目录，`--source` 仍指向老版本。脚本需要 Python 3.11 或 3.12，仅用标准库。
4. 将一份校验通过的备份另存至另一存储位置。首次使用工具前可以先复制完整停服数据目录留底。

```powershell
$Old = 'E:\GoogleAI\emby\mediaflow'
$Tools = 'E:\MediaFlow-Recovery\tools-v2.6.31'
git clone --branch v2.6.31 --single-branch https://github.com/hailanbb/mediaflow.git $Tools
if ($LASTEXITCODE -ne 0) { throw '未取得工具版本' }
$Tool = Join-Path $Tools 'scripts\recovery.py'
$Backup = 'E:\MediaFlow-Backups\before-upgrade-20261212-01'
$OldData = Join-Path $Old 'data'
python -X utf8 $Tool backup --source $Old --data $OldData --out $Backup
if ($LASTEXITCODE -ne 0) { throw '备份未完成，保留原目录并停止升级' }
python -X utf8 $Tool verify $Backup
if ($LASTEXITCODE -ne 0) { throw '校验失败，禁止使用这份备份' }
```

上例假定 `$Old` 的源码与正在运行的版本一致。如果已经更新 Git 却还没重启，请先取回原版本源码，将 `--source` 指向原版本，`--data` 仍指实际旧数据。不要把数据按错误版本标记。备份目录示例名只是标识，每次使用新的名称。

工具生成 `manifest.json` 和 `data/`。数据库使用 [SQLite Backup API](https://www.sqlite.org/backup.html)，其余文件逐个复制并校验 SHA-256。完整性校验包括 SQLite 快速检查和关键表检查。校验防止意外损坏，不能证明不可信来源的备份安全。工具不读取或复制项目 `.env`，不自动停服，不覆盖已有目录，不会发送网络请求。

## 4. Windows 还原与验证

以下示例恢复旧版。假定 `$Target` 是第 2 节新取回的 2.6.30 目录，`$Backup` 的清单也显示 v2.6.30，`$Tool` 指向 2.6.31 或兼容工具。不要先启动应用，否则会生成新库。

```powershell
python -X utf8 $Tool verify $Backup
if ($LASTEXITCODE -ne 0) { throw '备份不可用' }
python -X utf8 $Tool restore $Backup --source $Target --data (Join-Path $Target 'data')
if ($LASTEXITCODE -ne 0) { throw '请检查软件版本与目标目录，勿覆盖现有 data' }
Set-Location -LiteralPath $Target
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败' }
.\.venv\Scripts\python.exe -m pip check
```

将个人保管的配置放到目标根目录。确保 `MF_DATA_DIR=./data` 指向刚才恢复的副本，不能仍指向原库。先在副本中不连接真实外部服务，核对本地状态。旧版若缺少 `requirements.lock`，按该版自己的 requirements.txt 安装，遇兼容问题优先使用该版本曾验证的 Python 环境或原有 wheel。

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 18081
```

另开一个 PowerShell 观察版本。2.6.31 及以后可另外检查就绪接口。旧版就绪接口返回 404 不代表恢复失败。

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:18081/api/system/version'
# 仅 2.6.31 及支持该接口的后续版本
Invoke-RestMethod -Uri 'http://127.0.0.1:18081/api/system/ready'
```

打开 `http://127.0.0.1:18081` 核查第 7 节清单。服务从当前目录读取配置，双击旧目录的启动脚本可能启动另一份程序。

## 5. Docker / NAS 还原与验证

以下示例使用 Linux shell、Git、Python 3.11+ 和 Docker Compose v2。NAS 也可以在电脑完成备份校验与恢复，将得到的完整数据目录复制到 NAS。Windows Docker Desktop 的路径写法见第 4 节。先看旧容器的实际挂载，输出只包含路径，不打印环境变量。

```sh
docker inspect mediaflow --format '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}'
```

### 同版本代码与数据恢复

假设旧程序已停止，目标为 v2.6.31，且已有匹配版本的工具备份。更早版本请另用工具目录里的 `scripts/recovery.py` 并调整 `--source`。下面每个代码块在同一终端执行。

```sh
set -eu
VERSION=v2.6.31
TARGET=/srv/mediaflow-restore-2631
BACKUP=/srv/backups/mediaflow-2631
git clone --branch "$VERSION" --single-branch https://github.com/hailanbb/mediaflow.git "$TARGET"
cd "$TARGET"
git rev-parse HEAD
python3 scripts/recovery.py verify "$BACKUP"
python3 scripts/recovery.py restore "$BACKUP" --source "$TARGET" --data "$TARGET/data"
```

在目标目录准备个人配置，容器内固定 `MF_DATA_DIR=/app/data`，Compose 默认把 `./data` 挂载到此处。Windows 路径不能直接写入 Linux 容器配置。CD2 和 MP 地址必须是容器可到达的地址。若旧挂载不同，以实际旧部署为准。核查宿主机用户对副本目录的读写权限，不要以放开整个数据目录权限解决启动问题。

```sh
export MF_PORT=18082
export MF_CONTAINER_NAME=mediaflow-restore-2631
docker compose -p mfrestore2631 config --quiet
docker compose -p mfrestore2631 build mediaflow
docker compose -p mfrestore2631 up -d --no-build mediaflow
docker compose -p mfrestore2631 ps
curl -fsS http://127.0.0.1:18082/api/system/version
curl -fsS http://127.0.0.1:18082/api/system/ready
```

- `MF_PORT` 是宿主机端口，容器内部保持 8080。调试和停服都使用同一目录、同一项目名。启动初期接口尚未就绪时，等容器完成初始化后重试。
- v2.6.30 等旧版写死了容器名 `mediaflow`，仅改变项目名仍会冲突。在新副本的 Compose 中给容器单独取名或移除固定名称。不要删除原容器解决冲突。新旧两套服务不能同时连接同一真实媒体目录或同一 MP 实例。
- 可在首次验证后保留镜像。以下命令仅适用于已按上方名称启动的新副本。另存文件时使用新的文件名，避免覆盖旧备份。

```sh
IMAGE_ID=$(docker inspect --format '{{.Image}}' "$MF_CONTAINER_NAME")
docker image tag "$IMAGE_ID" local/mediaflow:v2.6.31
docker image save -o /srv/backups/mediaflow-image-v2.6.31.tar local/mediaflow:v2.6.31
docker compose -p mfrestore2631 stop mediaflow
```

离线机器执行 `docker image load -i /srv/backups/mediaflow-image-v2.6.31.tar`。在同平台的恢复目录添加下列 `compose.offline.yml`，再执行 `docker compose -p mfrestore2631 -f docker-compose.yml -f compose.offline.yml up -d --no-build --pull never`。平台架构要匹配。镜像不含挂载数据和私有配置，仍须恢复两者。参见 [Compose up 参数](https://docs.docker.com/reference/cli/docker/compose/up/)。

```yaml
services:
  mediaflow:
    image: local/mediaflow:v2.6.31
```

## 6. 从旧版升级，或把升级退回去

- **从 2.6.30 升到 2.6.31**　用 2.6.30 源码目录执行版本匹配校验，将备份恢复到新 2.6.31 部署的空数据目录。例如 `python -X utf8 $Tool restore $Backup --source $Old --data (Join-Path $Target 'data')`。这里 `$Old` 必须是和快照匹配的旧源码，`$Target` 是尚未运行的新程序。先保留旧服务原件，再让新应用对这份副本迁移。不要在旧目录直接拉取新代码后继续把它当作旧源码。
- **迁移内容**　新增提交时间列和已移除 MP 历史 ID 标记表，不会追溯恢复之前丢失的去重信息。升级后重新盘点订阅 CD2 索引，旧预览作废并重新确认。更老版本先在副本测试，不能据此推断所有跨版本升级都兼容。
- **回退**　暂停外部操作，停止新服务，另存升级后的数据。使用旧版本源码与升级前的未改动快照恢复到另一新目录，或重新启用一直保留的旧部署。先只读确认版本、任务和挂载，再恢复常规使用。升级期间的新记录不会自动合并回旧库。
- **外部操作核对**　若升级后已有推送、移动或退订，按 MP 队列、下载器和 CD2 当前目录重新盘点。旧库可能仍保留操作前的计划，禁止直接重新执行旧清单。

## 7. 恢复验收与排错

| 检查点 | 合格表现 | 异常时怎么处理 |
|---|---|---|
| 版本 | 实际端口的版本接口、页面和目标源码一致 | 检查端口、容器 ID、启动目录、代理及浏览器缓存 |
| 数据 | 任务数、代表性中文任务名、人工映射和历史回执与快照对应 | 如果像全新安装，立即停服，先核对 MF_DATA_DIR 与挂载位置 |
| 本地数据库 | 就绪接口正常，重复启动无缺表、缺列或锁错误 | 核对是否仍有另一个进程使用该数据库，勿手工删 WAL 或改库 |
| 外部依赖 | 单独核实 CD2 和 MP 在线，选择一个小目录只读核对 | 先排查连接地址及挂载，不能用超时推断文件已不存在 |
| 业务 | 已归档、待收尾、连载和缺集的代表样本与实际相符 | 检查路径映射，未确认前不批量清源、不重新推送 |
| 备份 | 原服务目录、原快照、校验清单和应急镜像均可找到 | 保留原件，直到新环境通过业务验证 |

本版在 Windows 的临时数据上验证了 2.6.30 → 2.6.31 → 2.6.30，包含中文任务、重复初始化、接口检查和恢复原快照。未在真实网盘进行写操作。发布环境没有 Docker 引擎，容器构建与实际挂载仍需在目标机器验证。
