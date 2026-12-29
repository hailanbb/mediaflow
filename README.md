# MediaFlow

MediaFlow 帮你整理剧集、核对缺集，也能处理 MoviePilot 的订阅和整理失败记录。它通过 CloudDrive2（CD2）查看网盘文件，通过 MoviePilot（MP）查找和提交下载任务。

**当前应用版本 v2.6.47** · [Windows 或 Docker 安装](docs/INSTALL.md) · [恢复到指定版本](docs/RECOVERY.md) · [全部文档](docs/README.md)

## 第一次使用

1. 按安装说明连接 CD2，确认**源目录**是待整理的位置，**归档目录**是整理后的去处。需要补缺时再配置 MP。
2. 点击 **新建初检任务**，选择一个小分类，核对完整路径后开始。先看[初检怎样判断一季](docs/requirements/MediaFlow初检与分流需求与交互方案-v2.6.38.md)。
3. 在结果中点开一季，核对源端、归档目标和集号。第一次可以只看预览，关闭预览即可结束。

举个例子，一季共 12 集，归档已有 E01–E08，源端有 E08–E12。两边合起来覆盖 12 集，E08 只算一次。先核对这一集有几个版本，再看归档预览会移入哪些文件。

## 我看到的结果是什么意思？

| 初检结果 | 下一步 |
| --- | --- |
| [待复核清理](docs/requirements/MediaFlow待复核清理模块需求与交互方案-v2.6.38.md) | 同一集有多个版本、同剧分在多个目录，或归档后还有文件。先看会保留什么。 |
| [异常剧集](docs/requirements/MediaFlow异常剧集模块需求与交互方案-v2.6.38.md) | 文件读不到，或者作品、季号、集数有疑点。先找冲突发生在哪一步。 |
| [缺集待补](docs/requirements/MediaFlow缺集待补模块需求与交互方案-v2.6.38.md) | 查看缺哪些集、哪些已提交。下载中或回执不明的集先核对进度。 |
| [齐全可归档](docs/requirements/MediaFlow齐全可归档模块需求与交互方案-v2.6.38.md) | 核对目标目录、迁入和保留清单，确认后再移动。 |
| [连载留源](docs/requirements/MediaFlow连载留源模块需求与交互方案-v2.6.38.md) | 还在播、待播或等排期更新。通常可以先放着。 |

要在线热配置五大外部服务、管理补缺站点优先级、签发开放 API Key 或查看接口运行状态，打开 [系统配置](docs/requirements/MediaFlow系统配置与网盘实盘治理下线需求与交互方案-v2.6.40.md)。要处理订阅、修复整理失败或手动找资源，进入 [MoviePilot 操作指南](docs/requirements/README.md#moviepilot)。需要让外部系统（如 `cd2spect`）读取台账、提交整剧目录异常工单或检索 PT 站资源，查看 [外部系统开放 API](docs/requirements/MediaFlow外部系统开放API需求与交互方案-v2.6.47.md)。

## 已经在使用？

- **升级或换机器**　先保存数据、私有配置和挂载关系，再查[版本索引](docs/VERSIONS.md)和[恢复步骤](docs/RECOVERY.md)。GitHub 可以取回程序，无法恢复个人任务记录或撤销网盘操作。
- **操作没有结果**　先查[常见状态与排错](docs/OPERATIONS.md)，遇到超时先确认是否已经执行。
- **了解更新或参与维护**　查看[版本记录](docs/VERSIONING.md)、[需求与交互方案](docs/requirements/README.md)和[项目结构](docs/README.md)。
