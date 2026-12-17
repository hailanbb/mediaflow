# 历史资料

[回到文档中心](../README.md) · [当前操作与验收](../requirements/README.md) · [版本恢复](../RECOVERY.md)

这里收录旧设计、检查报告和工作交接。查当前按钮、规则或执行范围，请先看现行方案。若需要引用原文，使用[整理前的固定提交](https://github.com/hailanbb/mediaflow/tree/62373197f4a7a6050d8e9407873265326e48df4b)。历史文件中的失效本地跳转已改成文字，能定位的相对链接已更新。

## 历史设计（16）

了解曾考虑过的方案和取舍。部分提议后来有变化。

- [五模块互斥分流与操作纠错方案-v2.5.23-2026-11-14](design/MediaFlow五模块互斥分流与操作纠错方案-v2.5.23-2026-11-14.md)
- [五模块处理流程重构与智能清理方案-v2.5.44](design/MediaFlow五模块处理流程重构与智能清理方案-v2.5.44.md)
- [初检提速与结果一致性优化方案-v2.5.22-2026-11-14](design/MediaFlow初检提速与结果一致性优化方案-v2.5.22-2026-11-14.md)
- [剧季元数据交叉核对与纠错方案](design/MediaFlow剧季元数据交叉核对与纠错方案.md)
- [外文发行名误报与同一TMDB多目录复核方案-2026-11-12](design/MediaFlow外文发行名误报与同一TMDB多目录复核方案-2026-11-12.md)
- [季号错配与跨条目集数核对方案-2026-11-12](design/MediaFlow季号错配与跨条目集数核对方案-2026-11-12.md)
- [异常误报与连载条目操作修正-v2.5.37](design/MediaFlow异常误报与连载条目操作修正-v2.5.37.md)
- [批量一键归档加速与安全并发方案-2026-11-10](design/MediaFlow批量一键归档加速与安全并发方案-2026-11-10.md)
- [批量冗余清理加速与受控并发方案-2026-11-10](design/MediaFlow批量冗余清理加速与受控并发方案-2026-11-10.md)
- [批量推送MoviePilot补缺加速与优雅中止方案-2026-11-10](design/MediaFlow批量推送MoviePilot补缺加速与优雅中止方案-2026-11-10.md)
- [批量补缺完成刷新与待补清单优化方案-2026-11-12](design/MediaFlow批量补缺完成刷新与待补清单优化方案-2026-11-12.md)
- [批量补缺选种、站点与整季回退优化方案-2026-11-12](design/MediaFlow批量补缺选种、站点与整季回退优化方案-2026-11-12.md)
- [接入NeoDB元数据桥接与兜底方案-v2.6.32-2026-12-16](design/MediaFlow接入NeoDB元数据桥接与兜底方案-v2.6.32-2026-12-16.md)
- [目录组重复展示与待确认归档目标清单改造方案-2026-11-13](design/MediaFlow目录组重复展示与待确认归档目标清单改造方案-2026-11-13.md)
- [综艺分段识别与订阅清理改进方案-2026-11-10](design/MediaFlow综艺分段识别与订阅清理改进方案-2026-11-10.md)
- [综艺编号自动核验与免人工处理方案-v2.5.25-2026-11-14](design/MediaFlow综艺编号自动核验与免人工处理方案-v2.5.25-2026-11-14.md)

## 核查与测试（9）

复查当时的样本、测试范围和结论。环境和版本会影响结果。

- [五模块一致性核查-v2.5.56-2026-11-20](reports/MediaFlow五模块一致性核查-v2.5.56-2026-11-20.md)
- [全面核查与优化方案-2026-11-10](reports/MediaFlow全面核查与优化方案-2026-11-10.md)
- [异常剧集自动核查与多目录逐季覆盖清理方案-2026-11-13](reports/MediaFlow异常剧集自动核查与多目录逐季覆盖清理方案-2026-11-13.md)
- [当前初检核查与识别展示优化报告-v2.5.53](reports/MediaFlow当前初检核查与识别展示优化报告-v2.5.53.md)
- [测试执行报告-2026-11-09-run1](reports/MediaFlow测试执行报告-2026-11-09-run1.md)
- [综艺44季异常核查-v2.6.8](reports/MediaFlow综艺44季异常核查-v2.6.8.md)
- [通用Agent测试用例与执行手册](reports/MediaFlow通用Agent测试用例与执行手册.md)
- [项目修订后复核报告-2026-11-09](reports/MediaFlow项目修订后复核报告-2026-11-09.md)
- [项目审查报告](reports/MediaFlow项目审查报告.md)

## 会话交接（7）

仅在追查早期决策时阅读。旧环境路径和执行记录不要照搬。

- [会话交接摘要-v2.5.55-2026-11-20](handover/MediaFlow会话交接摘要-v2.5.55-2026-11-20.md)
- [会话交接摘要-v2.5.56-2026-11-20](handover/MediaFlow会话交接摘要-v2.5.56-2026-11-20.md)
- [会话交接摘要-v2.5.57-2026-11-20](handover/MediaFlow会话交接摘要-v2.5.57-2026-11-20.md)
- [会话交接摘要-v2.5.58-2026-11-20](handover/MediaFlow会话交接摘要-v2.5.58-2026-11-20.md)
- [会话交接摘要-v2.5.59-2026-11-20](handover/MediaFlow会话交接摘要-v2.5.59-2026-11-20.md)
- [会话交接摘要-v2.5.60-2026-11-20](handover/MediaFlow会话交接摘要-v2.5.60-2026-11-20.md)
- [会话交接摘要-v2.5.61-2026-11-21](handover/MediaFlow会话交接摘要-v2.5.61-2026-11-21.md)

## 重写前的九份需求与交互方案

原始长文保存在主仓固定提交中。需要查旧验收编号、早期接口约定或当时的决策时再打开。下表中的版本是旧文件封面版本。

| 模块 | 原文 | 当前方案 |
| --- | --- | --- |
| 待复核清理 | [v2.6.37](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow待复核清理模块需求与交互方案-v2.6.37.md) | [查看](../requirements/MediaFlow待复核清理模块需求与交互方案-v2.6.38.md) |
| 异常剧集 | [v2.6.37](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow异常剧集模块需求与交互方案-v2.6.37.md) | [查看](../requirements/MediaFlow异常剧集模块需求与交互方案-v2.6.38.md) |
| 缺集待补 | [v2.6.37](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow缺集待补模块需求与交互方案-v2.6.37.md) | [查看](../requirements/MediaFlow缺集待补模块需求与交互方案-v2.6.38.md) |
| 齐全可归档 | [v2.6.37](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow齐全可归档模块需求与交互方案-v2.6.37.md) | [查看](../requirements/MediaFlow齐全可归档模块需求与交互方案-v2.6.38.md) |
| 连载留源 | [v2.6.37](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow连载留源模块需求与交互方案-v2.6.37.md) | [查看](../requirements/MediaFlow连载留源模块需求与交互方案-v2.6.38.md) |
| 剧集订阅智能清理 | [v2.6.36](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow剧集订阅智能清理需求与交互方案-v2.6.36.md) | [查看](../requirements/MediaFlow剧集订阅智能清理需求与交互方案-v2.6.38.md) |
| 电影订阅智能清理 | [v2.6.31](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow电影订阅智能清理需求与交互方案-v2.6.31.md) | [查看](../requirements/MediaFlow电影订阅智能清理需求与交互方案-v2.6.38.md) |
| 媒体整理智能修复 | [v2.6.36](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow媒体整理智能修复需求与交互方案-v2.6.36.md) | [查看](../requirements/MediaFlow媒体整理智能修复需求与交互方案-v2.6.38.md) |
| 资源下载 | [v2.6.36](https://github.com/hailanbb/mediaflow/blob/62373197f4a7a6050d8e9407873265326e48df4b/MediaFlow资源下载需求与交互方案-v2.6.36.md) | [查看](../requirements/MediaFlow资源下载需求与交互方案-v2.6.38.md) |
