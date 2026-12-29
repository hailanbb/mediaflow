# 第一次安装 MediaFlow

[首页](../README.md) · [已有实例的备份与恢复](RECOVERY.md) · [第一次初检](requirements/MediaFlow初检与分流需求与交互方案-v2.6.38.md)

Windows 和 Docker 共用主仓源码。选一种方式即可。已有服务时先查版本并备份，下面的示例适用于新目录。

## 取得程序

v2.6.50 首次启动会重新核查尚未完成的任务。请先阅读[智能处理与视频保护](AUTOMATION.md)，确认挂载和上游保留能力。

准备 Git。运行以下命令可固定到 v2.6.50。也可以从 [v2.6.50 源码页](https://github.com/hailanbb/mediaflow/tree/v2.6.50) 下载 ZIP，解压后进入包含 `app/` 和 `docker-compose.yml` 的目录。固定标签中的说明沿用发布当时的布局，本文档在主仓默认分支更新。

```sh
git clone --branch v2.6.50 --single-branch https://github.com/hailanbb/mediaflow.git MediaFlow-2.6.50
cd MediaFlow-2.6.50
```

## Windows

安装 Python 3.11 或 3.12。在源码目录打开 PowerShell，依次执行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

用文本编辑器打开 `.env`，把 `MF_DATA_DIR` 设为 `./data`，按下方配置表核对路径和服务。保存后启动。

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 18080
```

打开 `http://127.0.0.1:18080`。保持此窗口运行，停止时按 Ctrl+C。端口被占用时更换命令里的 `--port` 和访问地址。数据库默认位于当前目录的 `data/mediaflow.db`。

## Docker 或 NAS

需要能执行 `docker compose` 的终端。在 Linux 或 NAS 的源码目录中运行。

```sh
test -f .env || cp .env.example .env
```

编辑 `.env`，按下表填写配置，保留 `MF_DATA_DIR=/app/data`。宿主机的 `./data` 挂载到容器的 `/app/data`。保存后运行。

```sh
docker compose up -d --build
docker compose ps
```

使用浏览器打开服务器地址，默认端口为 8080。例如在服务器本机可以访问 `http://127.0.0.1:8080`。端口冲突时修改 `.env` 的 `MF_PORT`，再执行启动命令。容器内端口保持 8080。需要停服时在同一目录运行 `docker compose stop mediaflow`。

[Compose 配置](../docker-compose.yml) · [镜像构建](../Dockerfile) · [Ubuntu 一键管理脚本](../scripts/mf.sh) · [离线镜像和数据恢复](RECOVERY.md)

### Ubuntu 一键管理面板（Docker）

在 Ubuntu（root）下可使用交互式管理脚本安装、升级、备份与回滚（安装目录 `/root/docker/mediaflow`，直接拉取公开主仓 `master` 分支，无需 GitHub 登录；已有旧仓 `media-tools` 实例在菜单选 `2` 升级时会自动保留 `data/` 与 `.env` 并切换至公开主仓）：

```sh
mkdir -p /root/docker/mediaflow
curl -fsSL https://raw.githubusercontent.com/hailanbb/mediaflow/master/scripts/mf.sh -o /root/docker/mediaflow/mf.sh
chmod +x /root/docker/mediaflow/mf.sh
/root/docker/mediaflow/mf.sh
```

## 配置表

| 想完成的事 | 在 `.env` 中核对 | 怎样判断填对了 |
| --- | --- | --- |
| 读取和整理网盘 | `MF_CD2_URL`、`MF_CD2_TOKEN`（外网直达跳转可选配 `MF_CD2_WEB_URL`） | 工作台能浏览 CD2 目录。容器里的 localhost 指向容器自身；若内网连接口、外网打开 CD2 目录链接，可在 `.env` 或「系统配置 → CloudDrive2」填写 `CD2 网页直达地址 (cd2_web_url)`。 |
| 指定来源和去向 | `MF_SOURCE_ROOT`、`MF_ARCHIVE_ROOT` | 使用 CD2 里可见的路径，例如 `/Media/Incoming` 和 `/Media/Archive`。把源端和归档放在互不包含的目录。 |
| 对照媒体库 | `MF_LIBRARY_ROOT` | 对应播放器扫描的 CD2 根路径。直接扫描归档时可与归档根一致。 |
| 补缺、订阅、整理修复 | `MF_MP_URL`、`MF_MP_TOKEN` | 查询能返回 MP 的结果。提交资源前还需在 MP 配置站点和下载器。 |
| 使用自己的 TMDB 配置 | `MF_TMDB_API_KEY` | 能查到对应作品和季的资料。 |
| 保存任务和回执 | `MF_DATA_DIR` | 重启后仍看到原任务。Windows 和容器的取值见上文。 |
| 开放外部系统接口（可选） | `MF_OPEN_API_KEYS` 或 `data/open_api_keys.json` | 默认未配置即返回 `503` 关闭。可在网页端「系统配置 → 开放 API」在线生成、启停、配置整剧工单策略与终态回调或删除，或通过环境变量只读注入。详见 [外部 API 接入指南](requirements/MediaFlow外部系统开放API需求与交互方案-v2.6.48.md)。 |
| 管理员登录与改密（内置） | `data/admin_auth.json`（极端 HTTP 反代按需配 `MF_TRUSTED_ORIGINS`） | 首次打开网页会引导为唯一管理员账号 `admin` 设置登录密码（无默认弱口令；默认保持 24 小时，勾选“记住我”保持 30 天）；原生兼容各类 HTTPS/非标准端口反向代理；登录后可在右上角或「系统配置」随时修改密码，忘记密码可在服务器运行 `mf` 选择 `10` 一键重置。 |
| 网页端热配置服务（可选） | `data/service_overrides.json` | 启动后可在侧边栏「系统配置 → 外部服务」在线测试并热保存 CD2、MP、TMDB、豆瓣、NeoDB 连接，无需重启；业务根路径仍在 `.env` 管理。 |

[环境变量模板](../.env.example) · [配置定义](../app/config.py) · [可选的豆瓣代理](../cloudflare-douban-proxy/README.md)

## 启动后检查

1. 在工作台地址末尾加上 `/api/system/version`，确认版本。再看 `/api/system/ready`，确认本地数据库已就绪。
2. 若能打开工作台却读不到目录，再看 `/api/system/health` 的外部服务状态。不要把实际凭据、完整配置或私有路径贴到公开问题中。
3. 先选一小批剧集做[初检](requirements/MediaFlow初检与分流需求与交互方案-v2.6.38.md)。确认源端和归档目标都正确，再决定是否处理文件。
