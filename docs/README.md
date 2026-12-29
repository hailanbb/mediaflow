# 文档中心

[项目首页](../README.md) · [需求与交互方案](requirements/README.md) · [版本恢复](RECOVERY.md)

| 你要解决的问题 | 看哪一份 |
| --- | --- |
| 手动初检与 cd2spect 自动处理、保留原视频 | [智能处理配置与保护范围](AUTOMATION.md) |
| 第一次装到 Windows 或 NAS | [安装与配置](INSTALL.md) |
| 不懂卡片上的判断，想知道点击后会发生什么 | [12 个模块的操作与验收](requirements/README.md) |
| 数量对不上、操作超时、回执没更新 | [操作与排错](OPERATIONS.md) |
| 换机器、升级或回到旧版 | 按[版本索引](VERSIONS.md)取源码，再按[恢复手册](RECOVERY.md)匹配数据 |
| 想知道某版改了哪些功能 | [按版本查更新](VERSIONING.md) |
| 追查旧方案、测试报告、会话交接或旧验收编号 | [历史资料索引](archive/README.md) |

## 文件放在哪里

| 位置 | 用途 |
| --- | --- |
| [app](../app/) 和 [frontend](../frontend/) | 后端服务与浏览器工作台，Windows 和 Docker 共用 |
| [scripts](../scripts/) 和 [tests](../tests/) | 数据恢复、前端资源构建、回归测试。根目录的 [p0_probe.py](../p0_probe.py) 由测试运行器直接调用 |
| [cloudflare-douban-proxy](../cloudflare-douban-proxy/README.md) | 可选的豆瓣代理，单独维护 |
| [docs/requirements](requirements/README.md) | 现行需求与交互。按用户任务写，包含判断条件、操作、影响和验收 |
| [docs/archive](archive/README.md) | 过去的设计、调查、测试和交接。用于查证历史，不作为当前操作依据 |

安装脚本、依赖清单、容器配置和环境变量模板保留在根目录，便于直接从源码启动。每次运行、测试和恢复命令时先进入相应版本的项目根目录。

## 文档维护清单

1. 以主仓 `master` 为准。修改按钮或流程时，在同一次提交中更新对应方案、示例和验收。模块清单只保留一份现行正文，长篇变更历史放在版本记录里。
2. 核对 [应用版本](../app/config.py)、首页和安装示例。文件名中的版本表示已核对的应用版本。调整文件名要同步更新所有入口，历史资料保持原日期和原版本。
3. 版本发布时补齐更新记录、源码索引和恢复说明。单纯修改文档不移动应用标签。核查本地提交与远端分支、标签指向，确认从 GitHub 首页能打开每一份方案。
4. 在独立副本按[开发者复核](OPERATIONS.md#开发者复核)运行离线测试。修改前端资源时，在根目录依次执行 `npm ci --prefix scripts/frontend-assets` 和 `npm run build --prefix scripts/frontend-assets`。
5. 历史报告仅在有长期查证价值时归档。交流问题时提供应用版本、部署方式、操作步骤与脱敏回执。个人配置、数据目录、备份和本地交接文件不要加入提交。

## 许可说明

早期首页提及 MIT，但当前主仓未附项目级许可证正文。随前端分发的资源分别附有 [Font Awesome 许可](../frontend/assets/LICENSE-fontawesome.txt) 和 [Tailwind CSS 许可](../frontend/assets/LICENSE-tailwind.txt)。
