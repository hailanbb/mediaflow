# MediaFlow 版本管理

## v2.6.50 智能处理与视频保护（2026-12-30）

- 手动初检和 cd2spect 整剧工单共用核查、受控执行和复验。新增智能处理面板、持久队列、逐对象清单、暂停恢复和原件变化告警。
- 保留全部视频版本。禁用 CD2 路径删除、无法证明安全的移动与改名、退订联动删源和整理历史联动删文件。旧版清理操作可能直接返回保护提示。
- 支持同版配套恢复、合并剧根补刮、已播集补缺、逐集预算与在途对账、受保护的复制归档。补缺提交不清空整季历史。
- 升级前请看[智能处理指南](AUTOMATION.md)，尤其是下载器保留、整理策略、挂载和原有只读 Key 的适用边界。

## v2.6.49 反向代理与非标准端口同源 CSRF 兼容修复及 CORS 收紧（2026-12-29）

- **修复经 HTTPS/HTTP 反向代理与非标准端口访问时首次设密/登录/写接口误报「跨站请求来源校验失败」（`app/services/admin_auth_service.py`、`app/api/auth.py`、`app/config.py`、`.env.example`）**　重构 `check_request_csrf_origin()` 校验逻辑：优先采用浏览器内核强制发送、不可由脚本伪造的 Fetch Metadata `Sec-Fetch-Site` 头（`same-origin` / `none` 直接放行，`cross-site` / `same-site` 与 `Origin: null` 严格拦截），彻底兼容各类反向代理（Nginx / Lucky / NPM / 群晖 / 飞牛 / Caddy）改写上游 `Host` 或丢失非标准端口（如 `:8920`）的访问场景；无 `Sec-Fetch-Site` 的明文 HTTP 场景按规范化纯主机名比对 `Host`、`X-Forwarded-Host`、`X-Original-Host`、`X-Host` 及 RFC 7239 `Forwarded` (`host=...`)，支持端口映射与 IPv6；同步扩展 HTTPS 判定（`X-Forwarded-Proto` / `Forwarded: proto=https` / `X-Forwarded-Ssl` / `X-Url-Scheme`）确保 `Secure` Cookie 正确下发，新增可选兜底白名单 `MF_TRUSTED_ORIGINS` 与脱敏诊断日志。
- **收紧根应用 CORS 边界并补充全场景离线验收（`app/main.py`、`tests/test_v2648_admin_auth.py`）**　移除根应用对任意外部域开放的通配 `CORSMiddleware(*)`（仅在显式配置 `MF_TRUSTED_ORIGINS` 时限域放行），消除跨站预检探测及伪造代理头隐患；新增 `test_06_reverse_proxy_nonstandard_port_csrf_and_cors_hardening` 专项用例并通过全量 110 套离线回归测试。

## v2.6.48 单管理员 (admin) 登录改密与 Open API I02 批量工单结构化校验全量汇总（2026-12-29）

- **Open API v1 · I02 批量工单方案 B：向后兼容扩展 `error.details[]` 与只读预校验全量收集（`app/schemas/open_v1.py`、`app/core/open_api_auth.py`、`app/api/open_v1.py`、`app/services/open_issue_service.py`、`tests/test_v2648_i02_batch_validation.py`）**　在 `OpenApiErrorDetail` 保留原有 `field`/`reason` 基础上向后兼容新增可选字段 `index`（items 原始 0 起始下标）、`code`（条目级机器错误码）与 `external_issue_id`（仅原始输入存在且合法有效时脱敏返回，未设置时省略）。同步升级 `422 RequestValidationError` 处理器与业务受理三段式架构（**只读预校验 → 统一错误汇总 → `BEGIN IMMEDIATE` 并发复验与原子登记**）：单次请求一次性收集全部可独立判断的业务坏项（覆盖 400/403/404/409、单条目多字段错误、整剧模式已落库及同批内重复 `external_issue_id` 异参冲突），顶层 HTTP 状态与 `error.code` 沿用数组顺序首个业务错误；批次级幂等冲突、空白 `Idempotency-Key`、401/403 鉴权与 `items` 空数组等全局错误绝不伪造下标；全程保留整批原子回滚（存在坏项时零工单/零别名/零任务/零回执落盘）。同步交付 [开放 API 需求与交互方案（v2.6.48）](requirements/MediaFlow外部系统开放API需求与交互方案-v2.6.48.md)。
- **内置唯一管理员 `admin` 认证引擎与会话安全隔离（`app/services/admin_auth_service.py`、`app/api/auth.py`、`app/main.py`、`app/config.py`）**　新增无默认弱口令的单管理员登录体系：用户名固定为 `admin`，首次打开网页自动引导初始化密码；密码采用 `scrypt` 随机盐哈希独立持久化于 `${MF_DATA_DIR}/admin_auth.json`（原子替换 + `0600` 权限 + 文件签名热感知，不受业务 SQLite 回滚影响）。签发 `HttpOnly; SameSite=Lax`（HTTPS 自动附加 `Secure`）签名会话 Cookie，默认保持 **24 小时**、勾选“记住我”保持 **30 天**；内嵌 `session_epoch` 代次与 `jti` 吊销表，修改或重置密码后其他设备会话立即失效，主动退出登录防止旧 Cookie 重放；写接口内置同源 `Origin` / `Sec-Fetch-Site` CSRF 校验，登录接口内置滑动窗口防爆破限流（`429 + Retry-After`），并收紧动态 API 路径静态后缀绕过风险；同时完整保持 `/api/open/v1/*` 独立多 Key 鉴权、第三方站点图标免鉴权抓取及 `MF_AUTH_TOKEN` 脚本 Bearer 兼容。
- **前端首次设密页、登录页、会话过期平滑拦截与双入口修改密码（`frontend/index.html`）**　遵循 Modern Web Guidance 表单与原生 `<dialog>` 规范，新增全屏认证门禁页（自动识别未初始化设密态与常规登录态，支持密码管理器 `autocomplete`、粘贴、密码显隐切换与交互后延迟校验）；顶部导航栏右上角与「系统配置」页新增 `admin` 修改密码弹窗与一键退出登录；全局 `api()` 捕获会话过期 `401` 时自动停止后台轮询并平滑切回登录界面。
- **Ubuntu 管理面板 `mf.sh` 一键重置密码与全量离线验收（`scripts/mf.sh`、`tests/test_v2648_admin_auth.py`、`tests/test_v2648_admin_auth_ui.js`、`tests/test_v2648_i02_batch_validation.py`）**　`scripts/mf.sh` 新增菜单项 `10. 🔑 重置 admin 登录密码`（支持免重启直接设置新密码或重置回首次打开网页设密态，并在状态面板显示登录保护状态）；新增 I02 批量校验与前后端登录专项验收套件并通过全量 110 套离线回归测试。

## v2.6.47 cd2spect 整剧异常工单兼容与全树核查、逐文件 NFO 校验、受控复验及重启恢复（2026-12-29）

- **按开放 Key 绑定的整剧核查策略与现版 cd2spect 零改动兼容（`app/core/open_api_auth.py`、`app/services/open_api_key_service.py`、`app/api/system.py`、`app/schemas/open_v1.py`、`app/api/open_v1.py`）**　在开放 API Key 上新增可选 `issue_policy` 配置（支持 `legacy` / `show_tree_compat` / `show_tree_strict`、受管 TV 路径前缀、存储域及默认全关的受控自动动作开关）与在线配置接口 `PATCH /api/system/settings/open-keys/{key_id}/issue-policy`。已启用 `show_tree_compat` 的专用 Key 可直接兼容当前未修改的 `cd2spect 0.6.0`（仅传 `show_path` + 可选 `tmdb_id`、无 `scope`）并按整剧只读模式核查；同步在 `IssueTargetInput` 声明正式字段 `scope="show_tree"` 与 `expected_directory_id`，在 `I04` 仅对获准整剧提交的 Key 输出响应头 `X-MediaFlow-Issue-Capability: show_tree_v1`，并保持缺省字段的 24 小时幂等哈希与 v2.6.46 字节级兼容。
- **整剧目录树核查引擎与 Emby V1.2 核心规则对齐（`app/services/show_tree_inspector.py`、`app/clients/clouddrive2.py`）**　彻底根治“按剧根接单却被旧台账单季收窄漏查 S02”“任意 NFO/海报误放行单集缺 NFO”“extras 含 `.strm` 漏检反触发补刮”及“剧根散集被忽略”问题：整剧工单从剧根出发强制读取全部物理季、特别篇、辅助/花絮目录（500 项上限）与非法子目录；逐视频文件精确比对同名非空 `.nfo`（R-20），独立核验剧根 `tvshow.nfo`（R-17）与海报（R-18）；CD2 条目解析新增 `size_known` 标记，严格区分目录不存在（`INVALID_TARGET`）、读取故障（`EXECUTION_ERROR`）、未知大小（`R-35` 短路）与真实 0 字节损坏（`R-31`）；完整支持 `R-02` 同容器重复 TMDB、`R-21` 冲突副本、`R-22` 整季对称多规格豁免（口径 B1）与配音/剪辑版共存、`R-23` 孤儿伴生、`R-24` 无连字符多集 `S01E01E02`、`R-28` 孤立残段剔除、`R-29` 按期分段综艺双口径、`R-30` 断崖异常集号剥离、`R-32` `.strm` 零容忍、`R-33` 残留临时文件、`R-34` 疑似空壳 NFO、`Season 0` 连续性豁免及疑似分类容器止钻。
- **整剧身份冻结、持久化明细/任务/动作/别名表与 SQLite 时间精度修复（`app/models/external_issue.py`、`app/database.py`、`app/services/open_issue_service.py`、`app/main.py`）**　新增 `external_issue_aliases`、`external_issue_findings`、`external_issue_jobs`、`external_issue_actions` 四张表及 `external_directory_issues` 增量列与整剧活动单部分唯一索引 `uq_active_show_tree_issue`（不触碰历史 `legacy` 数据）。整剧工单永久冻结剧根身份（不回填 `season_path`/`season_number`，外部 `result` 单季字段置空不混并跨季集号），复用活动单时保留原单号与原备注并持久化别名供 `I04?external_issue_id=...` 反查；统一 SQLite `updated_at` 微秒 UTC 精度并归一化历史 19 位秒级文本，根治 `I04?updated_after=` 同秒边界漏单。源端工作台单季操作与整剧工单彻底解耦（仅登记 `reverify` 复验，不因 S01 清理提前关闭 S02 仍缺集的父工单，且绝不影响归档库）；受控源端刷新与单文件补齐须全部通过七重门禁及写后只读复验（遇既有资产非预期变化立即停写标 `uncertain`）；服务启动自愈支持整剧持久任务续跑与重启前已发写动作的只读后验（绝不重复调用 MP）。
- **内部工作台与开放 API 策略交互升级及全量验收（`app/api/tasks.py`、`frontend/index.html`、`frontend/assets/mediaflow.css`、`tests/test_v2647_show_tree_issues.py`、`tests/test_v2647_show_tree_ui.js`）**　新增内部 `GET /api/tasks/external-issues/{id}` 详情与只读 `POST .../recheck` 重查接口，结案接口支持 `expected_version` 乐观并发防覆盖与未确认写动作拦截；前端「系统配置 → 开放 API」新增原生 `<dialog>` 工单策略弹窗，「接口状态 → 待核处的外部工单」支持粒度/存储域筛选、外部上报与 MediaFlow 分季核实双栏展示、折叠核查证据、核实双端路径直达与只读「重新核查」。同步交付 [开放 API 需求与交互方案（v2.6.47）](requirements/MediaFlow外部系统开放API需求与交互方案-v2.6.47.md)，新增 11 组后端与前端专项验收用例并通过全量离线回归。

## v2.6.46 外部系统接入、工单核处和 PT 检索（2026-12-27）

- [开放 API 接入指南](requirements/MediaFlow外部系统开放API需求与交互方案-v2.6.46.md) 包含 18 个业务操作、两种终态事件、升级注意事项和排错示例。内部管理面延续 v2.6.45 的来源设置，不恢复网段限制。
- 查询按物理路径先取最新记录再筛选。剧季明细补充生效规则，实盘历史与审计统一分页。概览展示最近探测状态。响应字段按契约筛选，业务数据和错误信息统一脱敏。
- 工单批次全部校验通过后才入队，24 小时内可按原请求找回受理结果。工单和检索作业按调用方区分，拥有 `read:all` 的调用方可跨 Key 查看。新增 `open_issue_submissions` 幂等回执表，启动时自动建表。
- 补刮后重新核查视频和附件。需要人工判断时，在 **系统配置 → 接口状态** 查看诊断并填写结论。处理失败、范围不符和有其他待核实问题时保留待办。
- PT 检索对齐实际生效的站点规则，保留快照分页条件，支持从异步结果继续翻页。超时范围调整为 5–55 秒。在线检索与工单请求拒绝未声明字段。
- 终态推送要求固定地址和签名密钥，最多发送一次。旧接收端若只设置了 URL，请补签名密钥或改用轮询。回调故障不修改业务结果。

## v2.6.45 CD2 外网网页直达地址解耦、全站外网自适应跳转与品牌系统图标对外抓取（2026-12-22）

- **解耦 CD2 后端 gRPC 接口地址 (`cd2_url`) 与浏览器跳转网页地址 (`cd2_web_url`)（`app/config.py`、`app/services/service_config_service.py`、`app/api/system.py`、`frontend/index.html`）**　修复内网部署、外网使用 MediaFlow 时全站 7 处 CD2 目录链接（剧集卡片「源端」「归档目标 · 打开分类」、详情/手动复核弹窗「直达源目录」「打开归档分类目录」、复核清理预览、归档预检、订阅卡片与媒体整理修复详情）均指向局域网 IP 打不开的问题。新增可选热配置项 `cd2_web_url`（环境变量 `MF_CD2_WEB_URL`），支持在「系统配置 → 外部服务 → CloudDrive2」随时热修改、清空、恢复继承或一键回滚，并附「试开网页端 ↗」浏览器直测按钮；仅改 `cd2_web_url` 不触及后端 gRPC 连接、无需重填 `cd2_token` 且不因任务运行被 `409` 拦截；保存/回滚后即时同步 `configRoots` 并重绘已加载卡片。
- **未单独配置 `cd2_web_url` 时的外网与容器内网自适应推断及首屏竞态修复（`frontend/index.html`）**　当外网（公网域名、公网 IPv4/IPv6、Tailscale `100.64.0.0/10`）访问且 `cd2_url` 为局域网地址，或 `cd2_url` 为 `127.0.0.1` / `172.17.0.1` / 无点容器名（如 `clouddrive2`）时，自动将不可达主机替换为当前访问主机名（保留端口/子路径，HTTPS 页面自动对齐 `https:`），并在顶部展示可关闭引导条一键直达配置（局域网多机互访保持原样不改动）；同步修复 `init()` 并发拉取 `/api/system/config/roots` 与任务列表导致的偶发空链接竞态。
- **全新 MediaFlow 品牌系统图标与第三方工具全兼容抓取端点（`frontend/assets/*`、`app/main.py`、`frontend/index.html`）**　设计矢量主图标 `icon.svg` 并渲染生成复合 `favicon.ico`（16/32/48）、`favicon-32x32.png`、`apple-touch-icon.png`（180×180）、`icon-192.png`、`icon-512.png` 与 `site.webmanifest`，同步替换首页 `<head>` 图标声明（含 `og:image`、`manifest`、`theme-color`）与左上角导航栏 Logo；在 `app/main.py` 暴露 `/favicon.ico`、`/favicon.svg`、`/favicon.png`、`/icon.png`、`/logo.png`、`/apple-touch-icon.png`、`/apple-touch-icon-precomposed.png`、`/site.webmanifest`、`/manifest.json` 并全部纳入免鉴权白名单（即使开启 `MF_AUTH_TOKEN`，Sun-Panel / Homepage / Homarr / 1Panel / 浏览器等第三方工具也可通过网页链接直接获取图标）。新增 `tests/test_v2645_cd2_web_url_and_brand_icon.py`，全量 100 套离线回归 100% 通过。

## v2.6.44 待复核清理极简两步闭环与带刮削附件同名交换误拦根治（2026-12-21）

- **根治含 Emby 单集刮削文件（`.nfo` / `-thumb.jpg`）时 CD2 同名 `(1)` 交换触发假暂缓（`app/core/review_engine.py`、`app/api/archive.py`、`app/core/directory_governance.py`）**　针对实盘目录已存在标准名 `.nfo` / `-thumb.jpg` 时，若预览与确认之间 CloudDrive2 动态交换同名视频 `(1)` 后缀（保留视频暂居 `Foo(1).mkv`、待删视频暂居 `Foo.mkv`），原伴生归属重算会将 `Foo.nfo` 误判为新归属待删视频并触发 `attachment_changed` 假暂缓的痛点：现统一识别保留视频剥离 `(N)` 收缩后的标准基础名予以保护，并在删后复验中排除已留存同基础名正片的历史文件名干扰，确保一步点击「确认清理」直接完成且完整保留单集刮削元数据；同时对齐只读预检目录组门禁与 25s 读盘超时保护。
- **界面回归极简「预览清理 → 确认清理」两步闭环（`frontend/index.html`、`frontend/assets/mediaflow.css`）**　移除预览弹窗中增加操作步骤的「仅核对差异」按钮、冗余差异诊断面板及候选行裸文件 ID/时间戳噪音；完整保留后台无感稳定 ID 对齐、确定性排序、防误删门禁与快选防抖竞态保护，仅在真正无法继续执行时以一两句简明白话提示具体集号与原因。补充真实 Emby 刮削 + 6 组 `(1)` 交换（含即时收缩与延迟收缩）端到端回归测试，全量 99 套离线回归 100% 通过。

## v2.6.43 待复核清理反复暂缓根治：确定性排序、对象对齐、只读差异核对与诚实写前核验（2026-12-21）

- **确定性平分排序、不可辨认副本零删除防线与确认对象快照升级（`app/core/review_engine.py`、`app/config.py`）**　升级清理规则常量 `REVIEW_RULES_VERSION = "v2.6.43"` 与计划结构版本 `CLEAN_PLAN_SCHEMA_VERSION = 2`（拒绝消费缺少新字段的旧预览计划与未完成推荐批次）。补齐普通正片、多完整版本组、分段与独立剪辑的同分确定性排序（仅在业务评分完全相等时按可复现版本键、基础名、稳定文件 ID、路径决胜，消除目录列表顺序波动）；新增身份核验门禁：凡同名 `(N)` 副本簇缺少稳定文件 ID、存在重复 ID/路径或无 ID 同分不可区分对象，均稳定展示决策组并强制禁止自动删除（零删除）。在 `clean_preview` 与推荐批次 `clean_items` 中持久化结构化 `confirmed_objects` 与 `confirmed_group_keeps`，显式区分「预览固定去留」与「用户人工覆盖」，并提供独立回退开关 `MF_CLEAN_OBJECT_BINDING_ENABLED`（默认 `true`）。
- **集中式只读对象对齐、逐集差异诊断与 `POST /api/archive/clean-check`（`app/core/review_engine.py`、`app/api/archive.py`）**　在 `review_engine.py` 集中实现 `verify_confirmed_clean_plan`，普通清理、只读核对与推荐批处理共用同一校验标准与连载保护口径：支持 7 类结构化原因码（`selection_flipped` / `identity_unverified` / `metadata_incomplete` / `object_changed` / `attachment_changed` / `protection_changed` / `plan_expired`）、最多一次有限只读复查（缺 ID/修改时间空值绝不视作相等）、伴生文件按当前路径严格重算所属主视频（任何附件增删或改挂一律整季暂缓并展示差异，不静默扩大或缩减删除范围）；拦截诊断独立记入脱敏 `OperationLog(action="clean_diagnostic")`（与 `clean_duplicate` 分离，不输出原始令牌、完整路径或整份文件清单）。新增只读端点 `POST /api/archive/clean-check`，严禁删除或状态流转。
- **写前易变同名组首删复核与诚实删除回执（`app/api/archive.py`）**　所有易变同名 `(N)` 组在首次删除前及同组每次变更后均强制重读并核验稳定 ID、最新路径、属性、路径范围及保留对象仍在；修正原 `delete_planned_file` 目标 ID 消失直接 `return` 仍累加删除数与触发附件删除的缺陷，严格区分「收到删除回执」「目标已不在」「失败或未知」；写入开始后一旦发现并发写入、属性漂移或目标异常立即停下剩余项，返回诚实 `partial` 统计（已确认删除、目标已不在、失败、未开始），绝不将部分执行描述成「未删除」。
- **前端预览文案纠偏、快选竞态防护与逐集差异对照交互（`frontend/index.html`、`frontend/assets/mediaflow.css`）**　单季预览标题明确展示实际季号、集数齐全态与重复集数，待删清单分开统计视频与伴生数量，确认按钮单季显示「确认清理 S02 的副本」、多季显示「确认清理所选 N 个剧季」并单列同步状态；修复快速勾选在 220ms 防抖窗口内被晚到旧响应重新激活提交的竞态缺陷（勾选当下立即递增序号、废弃 `confirmedCleanPlan`、禁用提交，关闭弹窗取消防抖计时器，确认前再次核对且防重复提交）；新增「仅核对差异」只读按钮、默认仅展开差异集的「刚才确认 / 当前复核」前后对照面板、仅回填未变化稳定组人工选择的「重新预览」、部分执行「核对剩余文件」以及源端/归档目标直达与复制路径入口。新增 `tests/test_v2643_review_clean_stability.py`（16 组主测试 + 2 组补充 + 128 种真实模拟删除矩阵 + 推荐批处理与写前核验）与 `tests/test_v2643_review_clean_ui.js`，全量离线回归 99/99 通过。

## v2.6.42 移除开放 API 来源白名单严格隔离与首把 Key 防自锁拦截限制（2026-12-21）

- **移除内部管理接口的来源 IP 白名单严格隔离与 `409 ADMIN_LOCKOUT_RISK` 拦截（`app/main.py`、`app/core/open_api_auth.py`、`app/services/open_api_key_service.py`、`app/config.py`、`app/api/system.py`）**　针对 Docker / 局域网 / 反代部署下访问源 IP（如 `192.168.0.1`）不在默认 `127.0.0.1/32,::1/128` 白名单导致无法从网页端生成首把开放 API Key 或启用后被拦截 `403` 的痛点，彻底取消启用开放 API Key 后对内部管理路由 `/api/*` 的来源 IP 白名单拦截与首把 Key `409 ADMIN_LOCKOUT_RISK` 阻断；`MF_OPEN_API_STRICT_ISOLATION` 与 `MF_INTERNAL_ADMIN_CIDRS` 保留为无害兼容配置项（防止旧 `.env` 启动报错）。`/api/open/v1/*` 的 Fail-Closed SHA-256 API Key、Scope、单 Key `allowed_cidrs` 限流鉴权，以及可选的内部全局 `MF_AUTH_TOKEN` Bearer 鉴权（拒绝开放 Key 访问内部接口）保持完整不变。
- **精简前端「开放 API」页签与创建弹窗状态提示（`frontend/index.html`、`frontend/assets/mediaflow.css`）**　移除创建弹窗中的红色「高风险防自锁拦截提醒」横幅与列表顶部的白名单/严格隔离提示，改为简洁展示当前已启用 Key 数量、`/api/open/v1` 启停状态及存储文件路径；同步更新 `.env.example`、文档与离线回归测试并通过全量回归。

## v2.6.41 系统配置「外部服务」默认收起、编辑状态纠偏与开放 API 回调说明补齐（2026-12-20）

- **「外部服务」默认收起与按钮状态语义纠偏（`frontend/index.html`、`frontend/assets/mediaflow.css`）**　修正首次进入「系统配置 → 外部服务」时默认选中 CloudDrive2 并在未修改状态下误显「编辑中」按钮的问题：初始化与常规侧栏进入时默认收起下方编辑面板（5 项外部服务统一显示「配置」）；点击某项「配置」展开后且未改动时按钮显示「收起」（支持再次点击或点卡片右上角「收起」折叠），仅当产生实际未保存草稿时按钮切换为「编辑中」并同步展示「未保存」徽标与「放弃草稿」按钮；同步修复切换凭据动作未刷新列表态以及输入豆瓣测试剧名误标草稿为脏状态两处细节；从顶栏服务状态详情点「配置 XX」仍直达并展开对应服务表单，退出系统配置后自动复位收起状态。
- **开放 API 终态回调（Webhook）弹窗内联用途说明补齐（`frontend/index.html`）**　在创建开放 API Key 与编辑回调弹窗中补充简明提示，明确仅需外部接收端自动收取异常工单或异步批量 PT 检索完成推送时填写，普通主动调用接口直接留空即可。同步扩充 `tests/test_v2640_system_settings_ui.js` 验收覆盖并全量离线回归通过。

## v2.6.40 系统配置中心（五大外部服务热配置 · 补缺站点收口 · 开放 API Key 与防自锁 · 接口状态）与网盘实盘治理下线（2026-12-20）

- **网盘实盘治理彻底下线与独立外层收尾解耦（`app/api/tasks.py`、`app/api/archive.py`、`frontend/index.html`）**　下线原侧边栏「网盘实盘治理」分组、旧实盘目录账本弹窗、旧任务对账条及 8 条内部实盘账本 HTTP 路由（均返回 `404`，保留只读 `GET /api/tasks/audit/orphan-directory-groups`、共享账本模型及开放 API `/api/open/v1/directory-ledger` 与 `/anomalies` 契约零破坏）；将剧季卡片的「预览外层收尾」独立为原生 `<dialog id="showRootCleanupDialog">`，后端 `POST /api/archive/show-root-cleanup/preview` 严格限制仅接受当前业务剧季记录或任务范围（拒绝任意越界路径），前端强化预览失败作废、断网防自动重发与重新预览核对保护。
- **五大外部服务统一热配置、隔离只读草稿测试与运行时安全门禁（`app/config.py`、`app/core/runtime_locks.py`、`app/services/service_config_service.py`、`app/clients/*`、`app/api/system.py`）**　新增白名单本地覆盖文件 `${MF_DATA_DIR}/service_overrides.json`（覆盖 `cd2_url / cd2_token / mp_url / mp_token / tmdb_api_key / neodb_enabled / neodb_base_url / neodb_timeout_seconds`，禁止改写业务根路径与内部鉴权变量），支持显式清空覆盖内置默认值（如清空 `tmdb_api_key` 切为 MP 代查且跨重启保持）、恢复继承环境变量/默认值、跨进程文件变更自动重载、写入失败自动回滚及受控「一键恢复上一版」。新增 `GET /api/system/settings/services`、`POST .../test` 与 `PATCH ...`：五项服务均支持隔离限时只读草稿测试（CD2 逐项测试 `source_root / archive_root / library_root` 只读可读性且绝不返回文件列表，TMDB 直连失败绝不冒充 MP 代查成功，NeoDB 草稿测试不污染全局限流状态）；引入跨进程文件锁、地址变更防旧令牌泄漏守卫、任务运行临界区（初检运行中仅阻断归一化后实际变化的 CD2/MP 地址修改，返 `409 TASKS_RUNNING`，单改令牌及其他服务放行）、服务代次防晚到探测覆盖以及全链路响应/报错/审计日志敏感值擦洗。
- **补缺站点配置收口与实例碰撞加固（`app/models/gap_fill_site_rule.py`、`app/database.py`、`app/services/download_service.py`、`app/api/moviepilot.py`、`frontend/index.html`）**　移除旧补缺站点独立弹窗，将其作为唯一编辑入口收口至「系统配置 → 补缺站点」，工具栏保留快捷跳转按钮（排在「核对入库」之后）并支持返回原任务位置且不自动触发搜索。数据库新增 `mp_origin` 字段（幂等自动迁移），支持 64 字符截断 `instance_key` 碰撞检测与人工确认重绑、首存与并发乐观锁 `409`、独立区分数据库异常与 MP 离线（离线目录不可验证时阻止覆盖 `active` 规则但允许切换为 `paused`）。
- **开放 API Key 页面管理、首把防自锁门禁与终态 Webhook 实时复核（`app/core/open_api_auth.py`、`app/services/open_api_key_service.py`、`app/models/external_issue.py`、`app/services/open_pt_search_service.py`、`app/services/open_issue_service.py`、`app/api/system.py`）**　新增 `GET/POST /api/system/settings/open-keys`、`PATCH .../{key_id}/state`、`PATCH .../{key_id}/webhook` 与 `DELETE .../{key_id}`：兼容数组与对象结构及自定义 `MF_OPEN_API_KEYS_FILE`，环境变量 Key 标记只读并检测遮蔽冲突，落盘前固定存量缺 ID 条目防止删除重排编号，32 字节安全随机 Key 仅创建时返回一次（`Cache-Control: no-store`，本地仅存 SHA-256 摘要，支持 `request_id` 断网查重恢复）。内置**防自锁守卫**：`0 → >=1` 启用首把 Key 时若无 `MF_AUTH_TOKEN`、开启严格隔离且来源 IP 不在 `MF_INTERNAL_ADMIN_CIDRS`，一律拦截 `409 ADMIN_LOCKOUT_RISK` 且不落盘。终态 Webhook 每次投递及重试前重新核验 Key 启用态、有效期与目标 URL 一致性，停用/删除/变更目标立即止发。
- **接口状态监控、15 分钟定长进程统计与系统配置前端中心（`app/core/open_api_metrics.py`、`app/api/open_v1.py`、`app/api/system.py`、`frontend/index.html`）**　新增 `OpenApiMetricsCollector` 纯内存定长 15 槽滑动窗口（固定 18 模板 + `UNMATCHED` 桶，零动态基数、零写盘、排除 `/openapi.json` 与 `/docs`，空窗口成功率返回 `null` 而非 `100%`）及 `GET /api/system/settings/api-status`（分离展示外部服务连通态、开放 API 进程窗口总览与分接口 P95，以及外部异常工单 6 态与异步 PT 检索作业 4 态 + 独立部分失败计数的全库只读快照）。前端新增无任务即可进入的「系统配置」视图（无障碍 4 分区 Tab、键盘导航、未保存草稿提醒与内存防落盘、顶栏服务状态详情直达配置、接口状态 30 秒可见性/失焦自动停启轮询）。新增 `tests/test_v2640_system_settings_and_decommission.py`、`tests/test_v2640_system_settings_ui.js` 并同步更新 9 套受影响既有回归，全量离线回归 100% 通过。

## v2.6.39 外部系统开放 API（OpenAPI 3.1 · 标准 data-meta 信封 · 黑盒异常工单 · PT 站脱敏检索与标题裁决）（2026-12-19）

- **开放 API 独立子应用网关与安全底座（`app/api/open_v1.py`、`app/core/open_api_auth.py`、`app/schemas/open_v1.py`、`app/main.py`、`app/config.py`）**　新增物理隔离挂载的 `/api/open/v1` 子应用，契约（`GET /api/open/v1/openapi.json`）严格遵循 **OpenAPI `3.1.0`（JSON Schema 2020-12）** 规范且零内部路由混入，成功与异常响应统一采用标准 **`data-meta` / `error-meta` 信封**（子应用独立接管 `422` 等异常，不影响主应用前端错误格式）。支持 `X-API-Key` 与 `Authorization: Bearer` 等价认证、仅校验 SHA-256 哈希、Fail-Closed 默认关闭（未配置 `MF_OPEN_API_KEYS` 返 `503`）、`read:all / pt:search / issue:submit` 三域最小权限 Scope、CIDR 来源白名单、按 Key 分桶滑动窗口限流以及 `MF_OPEN_API_STRICT_ISOLATION` 内部无 Token 路由隔离保护；实施强类型白名单 Schema 投影 + URL/报错文本敏感参数正则擦洗双保险，永久剥离 `mp_token`、`cd2_token`、站点 `cookie/rss/apikey` 及带 `passkey/downhash` 的种子 `enclosure`。同步开放 `R01–R09` 共 9 个只读查询端点（系统概览、任务、最新有效剧季分页、按路径反查、作品聚合、异常池、实盘目录台账、多目录组与治理规则，支持 SQLite `rowid` 同秒保序与 `updated_after` 增量过滤）。
- **剧集目录黑盒异常工单与内部工作台结案联动（`app/models/external_issue.py`、`app/services/open_issue_service.py`、`app/api/archive.py`、`app/api/tasks.py`、`app/services/directory_ledger_service.py`）**　开放 `I01–I04`（单个/批量提单、单条/分页查结果）：外部系统仅负责按自然键（`season_path / show_path / tmdb_id + season_number`）提交异常线索与获取处理结果，**不参与内部处理过程，开放 API 零网盘物理删改入口**。MediaFlow 内部按 `source_root` / `archive_root` 严格分层与短事务三段式执行：核实无异常（`NO_ISSUE_FOUND`）、漏扫/缓存过期重核（`AUTO_REFRESHED`）、缺 `.nfo` 自动补刮削（`AUTO_SCRAPED`）全自动自愈结案；涉及删多版本副本、超范围番外迁 `Season 0`、花絮归位、清冗余/空壳、多目录冲突或成品库视频异常时，自动挂入 `[OpenAPI托管初检]` 与对应内部工作台并置为 `pending_internal`（同路径未结案重复提单自动归并），待内部工作台处置完成后由 `resolve_linked_external_issues` 结案钩子自动推进至终态 `resolved (INTERNAL_HANDLED)` 并支持按 Key 静态绑定的终态 HMAC-SHA256 Webhook（`follow_redirects=False` 防 SSRF）与 `lifespan` 重启孤儿自愈。
- **PT 站影视剧资源脱敏检索与 4 层防噪声标题裁决器（`app/services/open_pt_search_service.py`、`app/services/open_torrent_arbiter.py`）**　开放 `P01–P05`（脱敏站点目录、实时/快照检索、异步批量串行检索作业创建与查询、纯离线种子标题解析器）：纯只读不触发下载，以无状态确定性 `torrent_fingerprint` 替代原始私密载荷驻留；支持 `mp_default / explicit / mediaflow_rule` 三种站点策略（显式空数组硬拦截防退化全站扫）、防同名异片身份校验、跨站同种去重、非标分辨率（如 `2025p / 1012p`）精准保留、`R01–R12` 分集覆盖范围分类、完结整季包共识（`complete_pack_consensus`）及 4 层防噪声最高观察正片集号（`max_observed_episode`）；内置 20 分钟本地快照、`snapshot_id` 零回源翻页、`asyncio.shield` Singleflight 取消隔离与慢查询超时平滑转 `202` 异步作业。新增 `tests/test_v2639_open_api_v1.py` 与《MediaFlow外部系统开放API需求与交互方案-v2.6.39.md》，全套离线回归 100% 通过。

## v2.6.38 实盘空壳清理全局范围参数校验与通用 API 错误格式化修复（2026-12-17）

- **修复全局「全部已登记分类」下空壳清理预览/执行、剧根收尾执行及回执清除触发 `HTTP 422`（`app/api/tasks.py`、`app/api/archive.py`、`frontend/index.html`）**　在全局空范围下，前端原先对 `scope_root` / `expected_audit_version` 发送 JSON `null`，触发 Pydantic 非可选 `str = ""` 的 `422 Unprocessable Entity` 校验失败。现双端加固：前端 4 处请求统一传空字符串 `""`，后端 `DirectoryLedgerRefreshRequest`、`EmptyShellPreviewRequest`、`EmptyShellExecuteRequest`、`ClearCleanupAuditsRequest` 与 `ShowRootCleanupExecuteRequest` 同步放宽为 `str | None = ""` 并在路由层归一化，兼顾旧前端缓存兼容。
- **修复通用 `api()` 遭遇 FastAPI `422` 数组报错渲染为 `[object Object]` 与空壳预览体积显示对齐（`frontend/index.html`、`app/services/directory_ledger_service.py`）**　在自包含的 `api()` 内置 `fmtDetail` 格式化 FastAPI 校验错误数组与结构化对象为可读字段提示，彻底消除全站 `[object Object]` 报错；同时对齐空壳预览单项 `total_bytes` / `estimated_bytes` 字段，消除预估释放体积误显「大小未知」；补充前后端专项回归用例并全量回归通过。

## v2.6.37 单季核对故障修复、卡片按钮按概率排序与双入口实盘目录审计重构（2026-12-17）

- **根治「核对本季」提交后构卡双连续故障、复用统一构卡器与分离提交/展示态（`app/api/tasks.py`、`frontend/index.html`）**　修复 `_serialize_single_work_record` 调用 `prefetch_gap_fill_state` 漏传 `task_id` 与读取 `target_plan["best_rec"]`（实际为 `primary_rec`）两处连续程序错误；抽离 `_load_task_work_plans` / `_materialize_work_plans` 与前端 `mapRawSeasonToCardItem`，使单卡复核、只读重载与完整列表共用同一套分组、主记录选择、补缺视图与映射逻辑（清理失效路径不回填旧值，消除 `{**ser, **work}` 拼合漂移）。引入 `commit_state`（`not_committed / saved / superseded`）、`view_state`（`pending / ready / reload_required / closed`）、`record_disposition` 及脱敏诊断（隐藏 Python 堆栈与内部枚举），新增只读单卡端点 `GET /api/tasks/{task_id}/seasons/card`：提交后构卡失败时先静默只读重载一次，仍失败则明确告知「本季核对结果已保存，卡片未能更新。无需再次核对」并提供「重新加载卡片」与「查看诊断」（禁用重复提交）；修复轮询 90 次上限误把在途卡片从页面移除的缺陷（非终态保留原卡并支持按 `job_id` 续查及切回前台恢复，仅明确 `closed` 才移卡），统一 `deep` 模式 `first_result_ms` 字段与五模块顶栏计数原子同步，跨模块移动原位提示并指向新主记录 ID。
- **剧集卡片按钮按场景操作概率排序、克制单主题实色强调与 S06 文案/原因码纠偏（`frontend/index.html`）**　在动作去重后新增场景预设顺序与概率排序器（`CARD_ACTION_PRESETS`、`rankCardActions`），覆盖播期待核实、S06 核对前后、S08 排期观察、待复核多版本（业务主语义保留，「预览清理」独立单列风险行不借首位强调）、缺集待补/待回执、齐全可归档与明确冲突等 10 类场景，「源端已删核对」固定靠后。严格收紧实色强调门槛：仅当同类场景具备 `>=50` 次可比查看、首项低风险动作占比 `>=40%`、领先第二名 `>=15` 个百分点且高于未操作占比时，仅该首项采用蓝紫主题实色（无额外放大、阴影或自动聚焦；样本不足、接近、禁用、高影响或已保存待重载时一律统一主题色描边，绝不递补低频项、不在正式卡片显示百分比）。重构 S06 副标题提取 `extractFileIdentityClue`（优先方括号中文副标题如 `[花儿与少年 好友记]` → `好友记`，彻底消除 `文件名含“Divas”` 误导），建立 `localizeSecondaryReasons` 汉化原因码并对主卡已展示的双源集数去重（消除 `source_total_conflict` 裸码，补充「归档季尚未定位」），同时加固异常批量按钮零选禁用与筛选切换清除隐藏选择。完整保留平铺操作（零「更多」菜单）与底部源端/归档目标 CD2 双端直达栏。
- **双入口「实盘目录与清理审计」宽屏工作台、完整计数分页、分池保护与安全回执治理（`app/services/directory_ledger_service.py`、`app/services/show_root_cleanup_service.py`、`app/models/directory_audit.py`、`app/services/gap_fill_tracker.py`、`app/api/tasks.py`、`app/api/archive.py`、`frontend/index.html`）**　① `inspect_directory_contents` 改为全量计数分类后再分页（支持 `child_offset / child_limit / subdir_path`），根除 80 项截断漏算第 81 项视频与伪造 `truncated` 行，显式返回 `read_complete / completeness / failed_subdirs / deeper_uninspected`；② `query_directory_ledger_and_audits` 补齐 `filter_status`（含 `incomplete = read_failed ∪ unscanned`）、搜索、排序、稳定分页、任务-账本对账差异（`task_ledger_diff` 精确拆分顶层目录/物理季/文件/视频差额与变化分组）及成功空盘标记（`ledger_verified_empty`，区分合法 0 目录与未盘点；按 `cd2_id` 改名不重复计删除）；③ 剧根收尾执行前升级为全层级（含嵌套内层季目录）文件/子目录快照比对与归档目标季视频重验，空壳与剧根执行均拒绝显式空数组与越界范围；④ 清理回执模型在 `detail_json["events"]` 追加操作事件时间线（旧库明示 `latest_only` 最新状态），安全清除回执改为预览先行（`dry_run=true`）+ `expected_audit_version` 版本校验 + 服务端硬白名单保护待收尾/失败/未知/在途（默认保留「预期保留」）；⑤ 前端重构宽屏双页签（「目录」与「清理回执」）工作区，锁定任务范围（草稿输入点「应用范围」才切换）、支持 596+ 目录与 512+ 回执全量搜索分页、桌面左右分栏/手机全宽详情切换、空壳与剧根双选择池隔离（本页全选与全筛选分开）、现场发现视频自动撤销旧空壳判断、空壳待处理不误报「季已归档」、严格请求版本号防竞态及弹窗内置可见状态条。
- **全项回归与多断点真实浏览器核验（`tests/test_v2637_recheck_and_ledger_backend.py`、`tests/test_v2637_cards_buttons_and_ledger_ui.js`）**　新增 `v2.6.37` 前后端专项验收套件覆盖 `R01–R07 / U01–U06 / L01–L09 / P01–P07`，经真实无头 Chrome 完成 `360–1440px` 7 断点、暗色模式、`200%` 文字放大与键盘导航/焦点回退实测，全量离线回归 94/94 全部通过，同步升级 5 份受影响核心治理模块《需求与交互方案》至 `v2.6.37`。

## v2.6.36 综艺排期观察分流、单季异步分层复核、剧集卡片平铺专题与双端直达目录升级（2026-12-17）

- **连载留源「排期观察」分流、跨模块保护守卫与多源集数证据透明化（`app/core/season_classifier.py`、`app/core/inspector.py`、`app/services/gap_fill_tracker.py`、`app/api/archive.py`、`app/api/source_discard.py`、`app/services/download_service.py`、`app/core/directory_merge.py`、`app/services/task_service.py`）**　针对在播综艺（如 S08 仅公布前 3 期排播、后续 10 期尚无日期）误落异常待核实的问题，新增 `airing_schedule_watch`（支持环境变量 `MF_DISABLE_SCHEDULE_WATCH=1` 紧急回退）：严格限定最近已播在 `0–28 天`（或 `29–90 天` 且存在 TMDB/MP 活跃连载信号）且后端仍有无日期未知尾段时安全进入「连载留源 · 排期观察」，同步补齐当日带未来时刻判定（不把当日未到播出时刻误判已播）、`partial_listing` 不完整季表识别、Emby 仅索引不冒充双端物理覆盖、反复制造/点击不延长观察期，并在归档预览/执行、强制归档、删源清源、补缺提交（新增 `submittable_missing_episodes` / `submit_blocked_reason`）及目录归并全链路加装一致保护门禁；同时输出具名多源集数 `counts_by_source` 与 `count_decision`（彻底消除“另一来源”黑盒文案），并将 S06 身份/残缺分段（`file_identity_and_segment_review`）优先级提升至双源总数冲突之前。
- **单季异步分层复核、乐观并发防晚到覆盖与 4 态源端已删核对（`app/api/tasks.py`）**　新增 `POST /api/tasks/{task_id}/season-rechecks`（HTTP `202`）与 `GET /api/tasks/{task_id}/season-rechecks/{job_id}` 分层异步复核任务，按阶段汇报本地复查 → 补查远端 → 落盘结果并支持自动去重复用及落盘前版本守卫（若期间被人工确认或新版扫描修改则标为 `superseded` 绝不覆盖新事实）；`POST /api/tasks/{task_id}/recalculate` 支持 `mode`；`reconcile-source` 明确区分 `source_deleted_confirmed` / `source_still_exists` / `source_check_failed` / `invalid_state` 四种结果；核查时间戳统一输出显式 UTC（`+00:00`），前端按本地时区安全转换并隔离纯日期防止跨时区偏移。
- **剧集卡片彻底去除「更多」溢出菜单、9 主题内联子卡与双端直达目录底栏（`frontend/index.html`）**　移除 `.season-card__more` 折叠菜单，改用容器查询自适应平铺动作行（`actions[]`）+ 独立危险操作行（`risk_actions[]`），零可点击 `aria-disabled` 执行假按钮；全模块统一标准化短按钮命名（`核对本季`、`源端已删核对`、`刷新文件`、`对比集数`、`确认播期/集数/归属`、`预览强制归档`、`预览删源`、`查看清源结果`、`查看拦截原因`）并收口为 9 主题内联可折叠子卡（支持 `Escape` 关闭并恢复焦点，详情弹窗去重绝不提供自打开入口）；卡片底部常驻 `.season-card__paths` 双端直达栏，完整保留并强化**源端目录**与**归档目标目录**的 CD2 一键直达与一键复制能力（修复路径前缀按目录段匹配避免误判，暗色模式对比度达 `11.10:1` 无切换闪烁）；连载留源新增「全部 / 正常连载 / 排期观察 / 今日待确认」子筛选。
- **关联弹窗与运维模块全链路增强及回归验收（`frontend/index.html`、`tests/test_v2636_variety_routing_and_recheck.py`、`tests/test_v2636_cards_and_direct_links_ui.js`）**　① 归档预览报错时强制锁定确认按钮并展示重试按钮，超 30 移入 / 超 20 清理文件支持就地展开查全；② 人工确认弹窗支持按 `focusField` 直达对应字段并带双端直达链接与离散集号；③ 目录归并预览头明确标示组内季数与未改动季；④ 剧集订阅支持全部 `cd2_paths` 直达复制（超 3 路径可展开）与筛查全集号展开（超 8 集）；⑤ 媒体整理修复离散集号改用顿号分列、当前阻塞置顶并将已解决原报错折叠进历史；⑥ 资源搜索支持对比目标缺集覆盖范围、实盘账本补齐三段式首屏摘要与双端直达；⑦ 新增 `v2.6.36` 前后端专项测试并经真实无头 Chrome 完成 D08 8 宽度（`360–1440px`）+ `200%` 文本缩放 + 深浅双色对比度 + 键盘焦点回退实测，全量离线回归 92/92 全部通过，同步升级 8 份受影响模块《需求与交互方案》至 `v2.6.36`。

## v2.6.35 剧集卡片统一视图模型、容器查询自适应布局与全模块语义交互闭环（2026-12-16）

- **前端剧集卡片统一视图模型与 `@container` 容器查询自适应布局（`frontend/index.html`）**　新增纯视图映射层 `buildSeasonCardView`，把五模块（齐全可归档、缺集待补、连载留源、待复核清理、异常剧集）与详情抽屉统一收口为「标识区 → 第一句直接结论 → 第二句解释依据 → 精简事实行 → 右侧唯一主动作 + 最多 1 个辅助动作 + `⋯` 溢出菜单」结构；以 `#episodeItemContainer { container-type: inline-size; }` 与 `@container (min-width: 760px)` 按卡片实际可用宽度自动切换堆叠/左右分栏（附 `@supports` + `@media (min-width: 1180px)` 安全回退），操作区限宽 `248px`、彻底移除占位图标并修复窄屏（360px）溢出菜单越界、暗色模式主结论低对比度、`:focus-visible` 焦点环、触控目标最小尺寸及弹窗关闭焦点回退；同步修正顶部状态栏 NeoDB 未检测兜底展示（灰点 `NeoDB (未检测)` 而非误报绿灯在线）。
- **后端只读结构化字段零漂移补齐（`app/core/inspector.py`、`app/core/season_classifier.py`、`app/services/gap_fill_tracker.py`、`app/api/tasks.py`）**　不改数据库结构、不改分类分流与保护门禁、不改动既有 NeoDB 180 天播毕业务规则，仅增量补齐前端必需的结构化证据字段：新增 `unit_kind`（严格区分「集/期」，禁止按 `period_review` 猜单位）、`coverage_breakdown`（精确区分 `S - A` 增量与 `S ∩ A` 重叠，旧记录不伪造增量）、`evidence_provenance`（匹配依据/总数来源/播期依据）、`is_outer_root_followup`、`gap_scope`、`cross_dir_gap_conflict` / `cross_dir_gap_diff`、`card_reason_code` 与 `last_successful_checked_at`；补缺追踪补齐 `submitting_episodes` / `receipt_unknown_episodes` / `in_queue_episodes` / `transfer_pending_episodes` / `has_unsearched_new_gap` 细粒度阶段集号；NeoDB 历史日期推定播毕增加显式推定标记并在前端透明提示「系统按历史日期推定播毕，未取得逐集排期」；修复 `completed_source_cleaned` 提前写过去式「源端已清理」及连载文案重复拼接「待播」的缺陷。
- **全模块语义纠偏与交互边界对齐（`frontend/index.html`）**　① 五模块与任务/批次卡：拆分 `review_pending` 零在途与提交各阶段去重提示，统一异常页签为「全部 / 需你确认 / 待核实 / 已跳过本轮」，顶栏核对按钮明确标示任务级范围「核对本任务入库」，修正中途失败按 `last_successful_checked_at` 展示，补齐归档后续批次卡对 `partial_archived` / `archive_unverified` / `archived_pending_cleanup` 的真实分流与混合批次防误导（绝不对含未核实/部分归档批次显示「一键全部收尾」）；② 详情抽屉共享 `buildSeasonCardView` 结论，新增「已确认 / 仍缺证据 / 所以暂缓」首屏摘要、3 行证据出处与修复后的 NeoDB 6 态展示；③ 剧集订阅与 MoviePilot 实盘对齐 `R`/`P`/`S`/`N` 状态契约（修正原 `P`/`S` 对调误标），明确「仅退订，保留文件」与「退订并清理源端」范围；④ 媒体整理修复区分组内就绪与受阻计数、非连续集号以顿号分列并折叠历史报错；⑤ 资源搜索恢复单集优先于整季正则、拦截区间冲突、缺失体积/做种/画质显式留空不造假，并区分提交接收/拒收/超时不确定回执；⑥ 实盘账本补齐 8 态明确语义并将归档匹配标注为候选提示。
- **全项回归与 V09 实测浏览器多宽度验收（`tests/test_v2635_season_card_view_ui.js`、`tests/test_v2635_season_card_backend.py`）**　新增前后端专项套件覆盖 V01–V10，并经无头 Chromium 实测验证 360 / 390 / 640 / 768 / 820 / 1024 / 1280 / 1440px 与 200% 文本缩放、深浅双色对比度及键盘 `:focus-visible` 焦点环全通过，全量离线回归 90/90 通过。

## v2.6.34 顶部栏豆瓣后 NeoDB 连接状态、PT 签到全天窗口顺延修复与仅展示连续 3 日异常站点（2026-12-16）

- **修复午后至晚间定时签到触发前 PT 看板全员误报红灯与数据失真（`app/services/pt_signin_service.py`、`app/api/system.py`）**　定位 MoviePilot `AutoSignIn` 默认随机调度落在午后/晚间（如 `23:14`）时，`v2.6.31` 引入的 `clock.hour < 12` 硬截断导致每天 `12:00` 至定时执行前不再顺延核验窗口、进而把全站误标为红灯且以「今日未记录」掩盖真实登录/签到报错的根因。现改为：当首列对应今日且全站均为 `none` 时，只要次列（昨日）已有实际执行记录（证明每日定时调度活跃、今日批次待执行）或处于午前，全天自动顺延取最近已执行的连续 3 日窗口（同时若今日与昨日连续两日全站无记录且已过午后，则不顺延以如实暴露调度停摆）；同步加固 `check_pt_signin_health` 对空配置字典兼容与瞬态单项失败快速补拉，并将失败/离线状态缓存缩短为 5 秒（MP 恢复在线后即时重探）。
- **精简 PT 签到展示为「仅展示连续 3 日状态异常站点」（`app/services/pt_signin_service.py`、`frontend/index.html`）**　升级异常判定与看板降噪策略：仅当纳管私有 PT 站点在连续 3 日核验窗口内**连续 3 日均处于异常状态**（登录失败、签到失败、签到未确认或连续无记录）时判定为红灯异常站点并对外返回与展示，提取连续异常总天数（`abnormal_streak_days`）并优先透出明确错误/未确认详情；运行正常站点与单日/双日偶发波动站点不触发告警、不在顶部栏铺开胶囊，也不在 `<dialog id="ptSigninDetailDialog">` 看板列表中罗列（零异常时顶部仅保留绿底 `签到 N/N` 汇总胶囊，看板内展示零异常确认提示）。
- **顶部全局状态栏「豆瓣」后新增同款「NeoDB」连接状态与一键重探（`app/clients/neodb.py`、`app/api/system.py`、`frontend/index.html`）**　在 `NeoDBClient` 新增轻量 `check_health()`（探测 `/api/catalog/fetch` 外链索引，`follow_redirects=False`，响应仅数十字节，60 秒缓存），在 `GET /api/system/health` 并发接入 `services.neodb`、`neodb_status` 与 `scope=neodb` 专项极速重探；前端顶部状态栏紧接「豆瓣」右侧以同款圆点按钮样式渲染「NeoDB」（绿灯在线、琥珀色限流退避、灰灯已禁用、红灯异常），悬停展示延迟与通道状态，点击即时重探并弹出状态提示。扩充 `tests/test_pt_signin_health.py` 与 `tests/test_pt_signin_ui.js`，升级《MediaFlow齐全可归档模块需求与交互方案》至 `v2.6.34`。

## v2.6.33 NeoDB 按需元数据桥接与季集快照兜底（2026-12-16）

- **新增 NeoDB 公开只读客户端与配置项（`app/clients/neodb.py`、`app/config.py`）**　新增 `MF_NEODB_ENABLED`（默认开启）、`MF_NEODB_BASE_URL`（默认 `https://neodb.social`）与 `MF_NEODB_TIMEOUT_SECONDS`（默认 `6.0`）三项免 Token 配置。`NeoDBClient` 严格执行外链快取红线：`GET /api/catalog/fetch` 强制 `follow_redirects=False` 与 `<=5s` 短超时，仅消费已收录的 `302 Found`（校验指向本站 `/api/tv/...`）或 `200`，遇到 `202 Accepted`（异步现抓）、`404`/`422`、`429` 或超时立即跳过不阻塞；`search_tv` 禁止 URL 形式关键词；内置进程内 TTL 缓存与 HTTP 429 冷却退避（默认 120 秒），任何网络或客户端异常均完全隔离降级。
- **元数据解析 Pass 3.5 与自愈校准接入（`app/core/inspector.py`）**　在 `_resolve_show_metadata` 的豆瓣检索（Pass 3）与 MoviePilot 整季包探针（Pass 5）之间按需插入 Pass 3.5，常规 TMDB 与豆瓣已核实剧季零请求，仅在季集数缺失（`total` 为空/0）、豆瓣未采纳且播期 `evidence_pending`、或本地最大正片集号超出 TMDB `total` 时介入；优先以 TMDB `original_name` 联合主标题检索破解分裂条目与跨译名断层，执行 4 道严格身份/季号/年份核验（绑定不同 `tmdb_id` 100% 拒绝）与三级采信策略：① **策略 A** 反查 `douban_id` 免搜索直读豆瓣详情并标准融合；② **策略 B1/B2** 对 TMDB 404 历史快照或残缺词条补齐集数，播期严格按首播日/年末 >180 天审慎判定，近期新剧绝不盲判完结；③ **策略 C** 对无同 TMDB 绑定且集数差距 `>=1.5x` 的拆分/短剧口径仅记为 `reference_only` 严禁覆写主源；同步在 `auto_recalibrate_season` 末尾补齐同源兜底，结果写入 `source_fusion.neodb_lookup` 并持久化。
- **前端详情按需展示与 N01–N06 离线验收（`frontend/index.html`、`tests/test_neodb_fallback.py`）**　在剧季详情弹窗「豆瓣资料」下方新增 `renderNeodbLookup`：未触发 NeoDB 时不渲染任何元素，触发时按状态简洁展示接通豆瓣、季集快照、无集数反查豆瓣 ID、口径差异参考或折叠诊断及直达外链；新增 `tests/test_neodb_fallback.py`（覆盖 N01–N06 全场景）并纳入 `tests/run_all_tests.py`，全量离线回归通过。

## v2.6.32 CD2 读接口指数退避与连接池安全重置、初检末尾瞬断目录自动串行补扫（2026-12-13）

- **CloudDrive2 读接口抗瞬断升级（`app/clients/clouddrive2.py`）**　定位初检大分类末尾连续出现 `All connection attempts failed`（`httpx.ConnectError`）时，原有只读 RPC 仅固定 `sleep(1.0)` 重试 3 次（总容忍窗口仅 3 秒）且不重置连接池、导致短暂抖动被 3 并发迅速放大为整批目录失败的根因。现将只读接口 `GetSubFiles` 与 `FindFileByPath` 升级为 **4 次指数退避重试（`1s → 2s → 4s → 8s`，共 5 次尝试、覆盖 15 秒+ 瞬断窗口）**，覆盖 `ConnectError` / `TimeoutException` / `RemoteProtocolError` / `ReadError` / `WriteError` / `PoolTimeout`、HTTP `429/502/503/504` 与帧截断；遇到连接/协议层异常时通过 `_reset_client_if_same` 加锁切换全新 `httpx.AsyncClient` 连接池（旧实例延后至 `close()` 统一关闭，避免打断其他并发协程正在飞行的请求）；`GrpcError`、非 gRPC 响应与全部写接口（`DeleteFile`/`MoveFile`/`RenameFile`/`CreateFolder`）仍立即抛出不盲目重试。
- **初检末尾疑似网络瞬断目录自动冷却 + 串行补扫 1 轮（`app/core/inspector.py`）**　并发初检完成后，若 `failed_directories` 存在可恢复的网络/连接/超时瞬断目录且任务未被停止，自动冷却 2 秒后以串行方式补扫 1 轮（完整响应暂停/停止信号）：同剧部分季失败时通过 `target_season_paths` 仅补扫失败的季目录，不重读已成功季并按 `season_path` 与 `(side, norm_path)` 去重合并；阶段 1 根目录或分类子目录发现失败亦可自动补扫恢复并刷新 `root_read_failed` 与 `discovered_show_dirs`；确定性错误（如 `GrpcError NOT_FOUND`）不触发无谓补扫，补扫后仍失败则保留干净且不重复的失败记录与顶栏「重试此目录」入口。
- **验证与文档**　新增 `tests/test_cd2_transient_retry.py`（5 项专项用例）并纳入 `tests/run_all_tests.py`，执行离线全量回归测试通过；升级《MediaFlow异常剧集模块需求与交互方案》至 `v2.6.32` 并同步全仓跨链。

## v2.6.31 订阅保护、账本校验与按版本恢复（2026-12-12）

- **订阅和补缺**　保留 S00，拒绝不明季号的联动清源。校验嵌套队列和受理回执，按成功 ID 写回订阅。发布名与集数字段分别解析，未知队列保留在途。部分成功时结合 `partial_success` 与逐项明细处理。
- **实盘账本**　按路径首段分组，侧栏用 `summary_only=true`。审计支持 `audit_offset` 和 `audit_state`，每页 200 条，待收尾独立计数。实时扫描失败保留已有记录。空壳、剧根收尾计划先认领再执行，省略选择仍执行已确认范围，显式空数组拒绝执行。旧预览请重做。
- **状态与修复**　初检恢复需要活跃协程。PT 签到按 UTC+8 自然日核对，午前全站未执行才顺延。自动补刮先选可重试项。新增 `gap_fill_episodes.submitted_at` 与 `dismissed_repair_history`，首次启动自动补齐，历史已丢失的 ID 无法追溯重建。
- **运维**　增加 /api/system/ready、requirements.lock、离线回归入口与备份工具。新版本与历史恢复步骤见 [恢复手册](RECOVERY.md)。九份需求与交互方案同步至本版。
- **验证范围**　Windows Python 3.11 使用新建虚拟环境与锁定依赖运行默认和扩展共 106 个套件，全部通过。豆瓣代理另有 8 项通过。模拟数据完成 2.6.30 → 2.6.31 → 2.6.30 恢复演练。合成 2,000 个剧根及 4,000 个目录状态，账本构建预热后 10 次中位数约 12 毫秒，不含网盘 I/O。Docker 只完成构建文件与 Compose 静态检查，未验证容器启动或真实网盘操作。

## v2.6.30 顶部栏豆瓣后 PT 站点自动签到连续 3 日红绿灯看板与实盘账本 CD2 直达降级优化（2026-12-09）

- **顶部状态栏「豆瓣」后新增 PT 站点自动签到连续 3 日健康红绿灯与 7 日双轨看板**　新增 `app/services/pt_signin_service.py`，并在 `MoviePilotClient` 补齐 `get_plugin_config` / `get_plugin_page`，联动 `GET /api/system/health`（支持 `scope=pt_signin` 专项极速重探与 60 秒缓存）：自动采集 MoviePilot「站点自动签到」插件（`AutoSignIn`）的「签到状态」与「登录状态」矩阵及脱敏站点目录，自动过滤剔除公开 BT 站点（`public=True`，如 `Nyaa`、`动漫花园`），仅纳管私有 PT 站点；严格按最近连续 3 日所有启用轨道均成功判定为**绿灯**（`lamp="green"`），任一日失败（如 Token 登录态失效）、签到未确认（`warning`）或未满 3 日记录均判定为**红灯**（`lamp="red"`），并在凌晨定时签到尚未触发（首列全站 `none`）时自动顺延取最近已执行连续 3 日窗口防误报全红。前端在顶部栏「豆瓣」右侧以单行微胶囊条展示「签到 G/T」汇总标签与各 PT 站点红绿灯（红灯异常置顶 + 玫红微光胶囊 + `!` 非纯色警示符，适配暗色、减弱动效与高对比度模式），点击任意站点即打开原生 `<dialog id="ptSigninDetailDialog">` 7 日签/登双轨看板（聚焦所点站点、提供脱敏站点直达与一键同步）。
- **实盘账本对齐五大模块「直达 CD2」智能降级、快照时间提醒与侧边栏位置对调**　将左侧边栏分区顺序对调为「初检任务列表 → MoviePilot 运维 → 网盘实盘治理」；实盘账本弹窗顶部新增账本来源与上次盘点时间提示条（快照超过 24 小时自动高亮提醒刷新），打开弹窗时兜底补拉 `/api/system/config/roots`；新增 `resolveCd2LedgerJumpTargets` 对齐五大模块跳转规则——正常目录直达源目录，已删除/读取失败或实时「查看内容」确认不存在（`not found`）时自动降级为「打开源分类目录」，已匹配归档目录时同步追加「直达归档目录」。新增 `tests/test_pt_signin_health.py` 与 `tests/test_pt_signin_ui.js` 并纳入 `tests/run_all_tests.py`，全套前后端回归通过；升级《MediaFlow齐全可归档模块需求与交互方案》至 `v2.6.30`。

## v2.6.29 网盘实盘目录与清理审计实用化升级：全局聚合、空壳安全清理、目录透视与独立侧边栏治理（2026-12-09）

- **修复侧边栏打开实盘账本永远显示 0 条的核心缺陷并防误扫总根**　定位全局入口自动填入总根 `/115/Library_incs/nas` 后与 `SourceDirectoryLedger.scope_root` 子分类记录做严格等值匹配导致查出 0 条的根因：升级 `query_directory_ledger_and_audits` 支持精确路径与子路径前缀聚合，返回已登记分类清单 `available_scopes` 及 `actionable_count`；`POST /api/tasks/audit/directory-ledger/refresh` 新增 `refresh_all_known`，聚合视图刷新自动逐个强读已登记子分类（`refresh_all_known_directory_ledgers`），避免直接递归总根导致超时或仅出现分类容器。
- **补齐目录实时透视、零视频空壳/纯空目录两阶段安全清理与历史回执清理闭环**　新增 `GET /api/tasks/audit/directory-ledger/inspect` 只读透视单目录及直接子目录的视频/字幕/刮削/下载临时文件构成及归档库对照；新增 `POST /api/tasks/audit/directory-ledger/empty-shell/preview` 与 `/execute` 为 `empty_dir`、`season_attachment_only` 与未匹配归档纯刮削残壳提供零视频硬保护两阶段清理（发现任何视频、字幕、活跃下载临时文件、未知非刮削文件或总根/一级分类均硬阻断，执行前强读复查防并发漂移，严格由内到外逐层清理并更新账本为 `deleted_verified` 且写入 `empty_shell_cleanup` 审计回执）；新增 `POST /api/tasks/audit/directory-ledger/audits/clear` 支持清除本地已完成历史审计回执（默认保留 `root_cleanup_pending`，绝不触碰网盘）。
- **独立侧边栏「网盘实盘治理」分区与动态状态徽标**　将「实盘目录与清理审计」移出「MoviePilot 运维」，归入独立的「网盘实盘治理（CD2 实盘）」分区，右侧徽标实时展示待处理残壳/异常数（无异常显示目录正常）；弹窗默认聚合全部已盘点分类并提供分类快捷切换、异常存在时自动直达「待处理异常」筛选，补齐「纯空目录」筛选、行内「查看内容 / 预览清残壳 / 直达 CD2」操作及审计回执状态筛选与清理按钮（遵循无障碍 `<dialog>` 与 `role="toolbar"` 键盘漫游焦点规范）。新增 `tests/test_directory_ledger_audit_upgrade.py` 与 `tests/test_directory_ledger_audit_ui.js` 并注册至 `tests/run_all_tests.py`，7 套关联回归全量通过；升级《MediaFlow齐全可归档模块需求与交互方案》至 `v2.6.29`。

## v2.6.28 媒体整理修复「已解决」自动补刮削、近 3/7/30 天筛选与批量清除防回灌（2026-12-09）

- **落地结案自动补刮削与同季目录去重（免手动点击）**　在 `app/services/transfer_repair_service.py` 新增 `_resolve_scrape_target`、`_inspect_dir_metadata` 与 `_auto_scrape_resolved_items`，贯通单条落地核验（`verify_repair_item`）、批量入队初检（`execute_repair_plans` 阶段 C）、批量在途核验（`verify_inflight_items`）及后台心跳（`run_transfer_repair_tick`）：新落地结案条目按 `(storage, scrape_path, scrape_type)` 自动去重调用 MoviePilot 补刮削（同季多集仅刮 1 次季目录，平铺电影严格降级为单文件），先只读检查同名 `.nfo` 与图片已齐全时零远程调用直接标为 `already_complete`，自动跳过归档库结案项与 `scrape=False` 目录；补刮瞬态失败不阻塞结案并由后台心跳在 24 小时内自动兜底重试（每轮上限 3 目录），手动「补刮削本组目录」退居次要重刮入口并同步刷新同目录其他已解决条目状态。
- **「已解决」近 3/7/30 天时间筛选、勾选清除与一键全部清除**　扩展 `GET /api/moviepilot/transfer-repair/items` 支持 `days` 参数并按 `coalesce(resolved_at, updated_at)` 筛选降序返回 `resolved_at`，`GET /api/moviepilot/transfer-repair/summary` 零额外查询补齐 `resolved_3d / resolved_7d / resolved_30d` 计数；扩展 `POST /api/moviepilot/transfer-repair/delete-batch` 支持 `days` 与 `scope: "resolved_selected" | "resolved_all"`，按状态白名单严格隔离并沉淀已删 MP 历史 ID 至 `scan_cursor.seen_history_ids` 防下次扫描回灌（绝不触碰 MP 历史或任何媒体文件）。前端在「已解决」页签顶部新增无障碍筛选与批量清理工具栏（全部 / 近 3 天 / 近 7 天 / 近 30 天、全选当前、删除所选、清除近 N 天、全部清除，支持单条与按组勾选），分组头展示自动补刮削状态徽章与 NFO/图片实盘计数。新增 `tests/test_transfer_repair_resolved_auto_scrape_and_cleanup.py` 与 `tests/test_transfer_repair_resolved_ui.js` 并纳入 `tests/run_all_tests.py`，12 套前后端回归全部通过；升级《MediaFlow媒体整理智能修复需求与交互方案》至 `v2.6.28`。

## v2.6.27 MoviePilot 资源站关键词搜索自动媒体识别与 `/download/add` 兜底修复（2026-12-08）

- **修复资源站关键词搜索手动推送下载触发 MoviePilot `HTTP 500 (/api/v1/download/)`**　定位在「MoviePilot 运维 → MoviePilot 资源站搜索与下载」使用关键词模式（`GET /api/v1/search/title`）检索结果点击「推送下载」必报 `HTTP 500 Internal Server Error` 的根因：MP 关键词搜索不做媒体识别，返回的 `media_info` 恒为 `None`，原 `app/api/moviepilot.py` 路由以 `media = body.media_info or {"title": body.title}` 捏造缺少 `type` 字段的残缺字典发往 `POST /api/v1/download/`，导致 MP 内部 `MediaInfo.from_dict()` 形成 `type=None` 并触发服务端异常。现于 `app/clients/moviepilot.py` 新增 `has_recognized_media_info()`、`recognize_media()`（`GET /api/v1/media/recognize`）与 `submit_download_without_media()`（`POST /api/v1/download/add`），将 `POST /api/moviepilot/download` 重构为三层闭环：① 已含完整 `media_info`（含有效 `type`）直接提交 `/api/v1/download/`；② 仅含明确 `tmdb_id / douban_id / media_id` 但缺 `type` 时走 `/api/v1/download/add` 透传 ID 由 MP 精准识别；③ 关键词搜索无 `media_info` 时先按种子标题与副标题实时调用 `recognize_media()` 补齐完整 58 键 `media_info` 后提交（成功提示附带自动识别出的片名与年份），若仍无法识别则降级走 `/api/v1/download/add`，被 MP 拒收时返回清晰提示并引导改用电影/剧集 TMDB ID 搜索，彻底杜绝伪造 `{"title": ...}` 触发 500。
- **前端副标题透传、电影徽标识别与回归覆盖**　更新 `frontend/index.html` 在 `submitManualDownload` 中透传 `subtitle`（取 `torrent_info.description || meta_info.subtitle`），并为无季集特征的电影搜索结果渲染专属「电影」徽标而非「散集/单集」。扩充 `tests/test_moviepilot.py`（新增 `TestMoviePilotManualDownload` 5 组全分支单测）与 `tests/test_v261_moviepilot_ui.js`，全量 79 套离线回归套件 100% 通过；新建独立文档《MediaFlow资源下载需求与交互方案-v2.6.27.md》。

## v2.6.26 媒体整理修复「跳过与搁置记录」勾选批量删除、一键清空与历史 ID 防回灌沉淀（2026-12-08）

- **新增跳过与搁置记录批量删除接口与防回灌沉淀（`POST /api/moviepilot/transfer-repair/delete-batch`）**　在 `app/services/transfer_repair_service.py` 新增 `delete_repair_items_batch`（支持传入 `item_ids` 按勾选删除，或 `scope: "skipped_and_protected" | "skipped_only" | "protected_only"` 按范围清理）：后端强制白名单限定仅删 `status in ('skipped', 'protected')` 条目（误传活跃或已解决 ID 自动忽略并汇报 `ignored`）；删除前将关联的全部 MP 历史 ID 沉淀写入基线 `scan_cursor.seen_history_ids` 并同步对齐 `last_scanned_history_id`，确保下次「立即检查」绝不把已清理的旧失败重新拉回（未来新产生的更大失败 ID 仍按 R33 正常识别），且严守绝不删除 MoviePilot 历史或任何本地/网盘媒体文件的安全底线。
- **前端真实总数展示、列表勾选与防误触批量删除交互**　将「规则与记录 → 跳过与搁置记录」拉取上限由 `50` 提升至 `200` 并透出真实总数 `total`（超页时显示 `共 N 条 · 当前显示 M 条`）；每行左侧新增显式 `<label for>` 关联的原生勾选框，标题右侧补齐「全选当前 / 取消全选」「批量删除所选 (N)」「清空全部 (总数)」三个操作入口（全量二次 `confirm()` 确认 + 非阻塞 Toast 反馈与计数即时刷新）。新增 `tests/test_transfer_repair_skipped_batch_delete.py` 与 `tests/test_transfer_repair_skipped_delete_ui.js` 并纳入 `tests/run_all_tests.py`，11 套相关回归全部通过；升级《MediaFlow媒体整理智能修复需求与交互方案》至 `v2.6.26`。

## v2.6.25 同集多版本一致优先与手工干预、外部处理后状态刷新、TMDB 剧集分组取证与尾集番外处置（2026-12-08）

- **响应 GitHub Issue #2：同集多版本「与他集一致优先」策略、副本标记误判修复与按组手工干预闭环**　修复 `review_engine.py` 仅替换 `SxxE{集}` 导致单集标题拆散整季版本组、退化为逐集只比最高画质，以及 `rank_copy` 副本标记正则把 `DDP5.1 / AAC2.0 / Atmos 7.1` 误判为 `(1)` 副本的缺陷；升级 `REVIEW_RULES_VERSION = "v2.6.25"`，新增剥离单集标题的 `extract_release_profile` 发行特征画像与全季锚点多数基准（占比 `>= 50%` 确立主导版本），默认启用 `consistency_first`（与他集一致优先）并支持在清理预览弹窗一键切换为 `quality_first`（最高画质优先）。保留列表全量覆盖目录内保留视频（含超出官方总集数的集号，标注 `超范围，另行处置`）。扩展 `/api/archive/clean-preview` 与 `/api/archive/clean` 支持 `strategy` 与按同内容等价组手工覆盖 `manual_keep_overrides`（优先按稳定 CD2 `file_id` 匹配，前后端双重强制每组至少保留 1 个有效视频，支持全保留与一键「只保留此版」，伴生 `.nfo/.jpg` 随人工选择联动重算，严禁跨组删除加长版/花絮/外挂字幕，并保留 G24 指纹防漂移校验）。
- **响应 GitHub Issue #2：外部手动处理后的即时刷新与零副本状态同步闭环**　在「待复核清理」单季卡片与详情弹窗正式挂载「重新核查目录」按钮（调用 `POST /api/tasks/{id}/refresh-modified`），明确区分「核对源目录是否还在」（整目录移删）与目录内文件变化；当用户在外部删完副本后再点「清理预览」且实盘确认为 `clean_done` 时，预览返回 `already_resolved_on_disk=true`，主按钮自动切换为「同步最新状态」一键重算流转（支持与待清理季混合批量）。同步修复 `_clean_duplicates_impl` 中 `clean_done` 快捷分支沿用陈旧 `recognized_episodes_json` 的漏洞，改为基于实时 `all_files` 完整重解析集号与缺集，杜绝外部误删正片产生假齐全。
- **响应 GitHub Issue #1：超范围尾集按需直连 TMDB 复核、剧集分组（Episode Groups）口径判定与 Season 0 / DVD 重编号处置**　针对《无职转生》`[tmdbid=94664]` S01 等“TMDB 默认季表 23 集 vs 剧集分组 Crunchyroll/DVD Order 24 集”场景，新增 `TMDBClient.fetch_tv_episode_groups` / `fetch_episode_group_detail` 与 `app/core/overflow_order.py`：仅在 `max(recognized) > total_episodes` 时按需先直连 TMDB 纠偏可能滞后的 MoviePilot 缓存，再拉取 `Season 0` 与匹配剧集分组提取番外插入位置与偏移起点 `shift_from_position`，结合标题重合与实盘刮削占位特征判定本地口径（`tail_special` / `dvd` / `unknown`）；统一初检、预分析与副本清理后四处 `diagnose_season(..., allow_bonus_specials=False)` 及 `supplemental_coverage_preserved` 守卫，未处置前绝不越级放行归档。详情页新增「TMDB 排序口径与番外对照」卡片与原生 `<dialog id="overflowSpecialDialog">`，新增 `POST /api/archive/overflow-special/preview` 与 `/execute` 支持零覆盖预览将尾部番外迁入 `Season 0/S00E01`（自动清理 `<1KB` 占位 `.nfo`）或对 DVD 中间插入偏移执行两阶段无碰撞重编号。同步透明化 `NON_REGULAR_EP_PATTERN`（对有播期的 `standard` 正片不再因含“番外/Special”误剔除）。新增 `tests/test_v2625_github_issues.py` 与 `tests/test_v2625_clean_override_ui.js` 并注册至 `tests/run_all_tests.py`，全量离线回归通过；升级《MediaFlow待复核清理模块需求与交互方案》与《MediaFlow异常剧集模块需求与交互方案》至 `v2.6.25`。

## v2.6.24 媒体整理修复 `copy 失败` 主动目标核查、电影参数表单按类型简繁适配与卡片预览/搁置体验升级（2026-12-08）

- **全链路主动目标核查与防重拷去重（扫描 / 重诊断 / 预览 / 执行前）**　定位电影《逃出布迪秀》（`#110203`，14.17 GB）等 `copy 失败` 且 MoviePilot 历史未写入 `dest_fileitem`、实际视频已完整落盘目标库却被误挂为「可自动修复」等待下次重试才识破的根因：新增 `_StorageProbeCache.is_work_in_mp_queue` 与 `resolve_expected_target_path`（单轮缓存 `get_manual_target_path` 与只读 `preview=true`，当同作品/同季处于 MP 活跃整理队列时自动跳过远程预览严防 `JobManager._job_view` 并发锁）。现于增量扫描/单条重诊断（`_diagnose_record_with_probe`）、单条预览（`preview_repair_item`）及批量执行阶段 A（`execute_repair_plans`）全链路核查预期目标文件路径：目标已完备落盘直接结案为 `resolved / already_present_verified`（零重复拷贝）；目标存在但残缺偏小立即拦截转为 `conflict`（严防静默覆盖）；目标尚未落盘则提前写入 `expected_target_path` 供详情直视预期落盘路径。
- **电影参数表单按媒体类型动态显隐与卡片预览/核实/防误触搁置闭环**　修复电影条目打开「补充选择/修改参数」弹窗仍展示并默认填 `1` 季号、集号偏移、目标集号、特辑归属与剧集复用作用域的问题：新增 `syncRepairChoiceFormByMediaType`，电影模式下自动隐藏并禁用全部电视剧专属字段、展示电影专属指引且提交时不携带季集或规则复用（兼容切回 `tv` 恢复全部字段），同步补齐 `<label for>`、`role="status"` 预览回执与字符串安全转换。重构 `renderTransferRepairItemCard` 操作区：在 `ready` 卡片补齐「预览」「重新核实」「修改参数」直达按钮（与“待预览并整理”提示对齐），在 `needs_confirmation` / `conflict` 卡片补齐「重新核实」；保持卡片行尾零易误触盾牌，并在「详情」与「修改参数」弹窗内提供带二次确认的「暂不处理(搁置)」按钮（移入「规则与记录 → 跳过与搁置记录」随时无损恢复）。新增 `tests/test_v2624_transfer_repair_copy_probe_and_movie_ux.py` 与 `tests/test_v2624_transfer_repair_ui.js` 并注册至 `tests/run_all_tests.py`，10 套前后端回归全部通过；升级《MediaFlow媒体整理智能修复需求与交互方案》至 `v2.6.24`。

## v2.6.23 批量退订增量落盘快照、MP已不存在陈旧项自动核销与失败/跳过明细透出（2026-12-08）

- **批量退订每 5 项增量落盘与同步快照**　定位上一轮批量退订中途重启导致已删条目仍残留在 `sub_unified_snapshot_v1`、下一轮批量提交时误报 `退订失败` 的根因：`batch_delete_subscriptions` 原本只在整批循环末尾才统一提交 `OperationLog` 并调用 `mutate_unified_snapshot_on_delete`。现改为每满 5 项触发一次短事务检查点（写入操作日志、同步更新 `sub_cd2_inventory_v1` 并从 `sub_unified_snapshot_v1` 增量剔除已完成项），既避免中途重启遗留幽灵快照，又杜绝长循环持有 SQLite 写锁。
- **自动核销 MoviePilot 已不存在的陈旧快照项并透出真实失败/跳过明细**　批量退订命中 `current_sub is None` 时不再误抛出 `退订失败`，改为单列统计为「已在 MoviePilot 中不存在，已同步移出本地列表」并立即从快照移除；结果摘要同步附带最多 10 条「退订失败明细」（如队列阻塞、保护状态）与「删源跳过明细（已成功退订）」（如多候选目录跳过），一眼定位原因。扩充 `tests/test_v2622_quick_filter_fast_cleanup_and_push_reconcile.py`（新增 `test_05` 全量通过）并升级《MediaFlow剧集订阅智能清理需求与交互方案》至 `v2.6.23`。

## v2.6.22 订阅二级快速筛选独立分段栏、退订删源并发提速与实时进度弹窗、补缺推送假失败队列对账与免锁库（2026-12-08）

- **重构独立二级「快速筛选」分段胶囊工具栏（`#subSecondaryFilterBar`）**　将 `🟡 部分已下·断更`、`🔵 活跃连载` 与电影 `🟠 往年老片死种` 中原本挤在彩色提示横幅说明文字下方的紧凑小按钮剥离，升格为提示横幅下方、订阅卡片列表正上方的独立二级工具栏：遵循无障碍 `role="toolbar"` 与 `[aria-pressed="true"]` 样式驱动规范（带 `focusgroup` 键盘漫游焦点回退、标准触控高度 `>=34px`、独立数字胶囊徽标及右侧 `当前展示 X / Y 部` + `重置筛选`），并在断更/老片分类中按需动态展示 `⏳ 已在下载队列` 与 `🔍 待核实/已过期` 分项，彩色提示横幅恢复清爽单行布局。
- **单条与批量「取消订阅+删源」大幅提速并补齐四阶段实时进度弹窗**　消除单条退订预览（`preview()`）隐式触发全网 PT 实时搜种造成的 15~60 秒等待（UI 快速模式直接读取本地站点核验缓存并单次请求自动处理无源安全降级）；删源执行（`execute()` 与 `cleanup_subscription_source_season()`）去除已被 `list_files` 指纹核验覆盖的逐文件前后两次冗余 `get_file_info` 请求，改为「首文件单并发探针 + 8 并发批量删除 + 按批落盘」（完整保留断点续删与季末目录清空核验门禁），批量模式将 MP 队列校验与 CD2 快照反序列化提升至循环外一次性完成。新增单条操作实时进度接口 `GET /api/moviepilot/subscription-operations/{id}/progress` 与原生 `<dialog id="subSingleOpDialog">` 结构化确认及四阶段实时进度条弹窗，批量模式同步细化透出季内文件删除子进度。
- **修复「一键批量补缺下载」回执假失败误报、补齐磁力/双语标题对账并根除 SQLite 长事务锁库**　定位下载器高负载时 MoviePilot 内部轮询超时误返回 `任务添加失败`（而种子实际已在下载器正常下载）或超时后延迟落盘导致的假失败根因：提交报可复核失败或超时后自动延迟复核 MP 实时活跃队列与下载历史（结合新增 InfoHash 压制词干比对），确认入队即自动订正为 `accepted` 并按集清理冲突整理记录；增强 `_is_payload_in_mp_queue_or_history` 支持磁力 `btih`（32 位 Base32 / 40 位 Hex）哈希比对、点号/空格归一化释放名与双语 `/` 别名无 `media` 标签任务识别，新增 `POST /api/moviepilot/subscriptions/reconcile-download-queue` 一键对账校准按钮；同剧多集连推增加 `0.45s` 微间隔，并将 `OperationLog` 延后至网络循环结束后短事务一次性写入，彻底消除循环内 `SELECT` 触发 `autoflush` 引起的 `database is locked`。新增 `tests/test_v2622_quick_filter_fast_cleanup_and_push_reconcile.py` 并纳入 `tests/run_all_tests.py`，全套前后端回归 100% 通过；升级《MediaFlow剧集订阅智能清理需求与交互方案》至 `v2.6.22`。

## v2.6.21 Emby 官方命名规范全覆盖、重名刮削副本原地清理与子目录扩展名安全隔离（2026-12-08）

- **对照 Emby 官方 TV/Movie Naming 规范补齐标准刮削资产与官方子目录**　以 `app/core/auxiliary_inventory.py` 为单一事实源：标准公共刮削资产（`is_standard_scrape_asset`）补齐 Emby 官方 `art`、`cdart`、`season`（季目录海报 `season.jpg`）、`movie`、`box`、`boxrear`、`menu`、`square`、4K `clearlogo/logo/clearart` 变体、连字符/下划线多图编号（`fanart-1.jpg`、`backdrop-2.jpg`、`background-1.jpg`、`art-1.png`、`season01-fanart-1.jpg`）及 `theme` 全音频格式（补 `.opus/.wma`）；`EMBY_EXTRA_SUBDIR_NAMES` 补齐官方 `deleted scenes`（含连字符变体）；`SCRAPE_ARTWORK_SUBDIR_NAMES` 补齐官方 `theme-music`。
- **新增 115/CD2/OS 重名冲突标准刮削副本原地清理与分目录扩展名隔离**　定位《进化 (2026) `[tmdbid=258899]`》外层因残留 `fanart(1).jpg` 被误拦为未知附件的根因，新增 `_DUPLICATE_SCRAPE_COPY_RE` 并纳入 `is_ignorable_junk_or_scrape_temp`：精准识别全部标准刮削词干的半角/全角编号副本与系统副本后缀（如 `fanart(1).jpg`、`fanart (1).jpg`、`fanart（1）.jpg`、`fanart-1(1).jpg`、`tvshow(1).nfo`、`poster - 副本.jpg`、`fanart copy 2.jpg`、`season01-poster(1).jpg`、`theme(1).mp3`），严格仅在源端原地销毁、绝不迁入归档库污染媒体库，同时严格拦截视频/字幕/STRM/压缩包、含 `SxxExx` 剧集图、普通未知附件、4 位年份（如 `fanart(2026).jpg`）与 `.ignore/.embyignore`。同步新增 `allowed_extensions_for_scrape_subdir` 实现 `theme-music/`（允许音频+刮削）与 `backdrops/`（严格纯图片/NFO，若含 `theme.mp4` 背景视频则零删除保护）的隔离校验，统一 `source_cleanup_assets`、`archive`、`show_root_cleanup_service` 与 `subscription_service` 扩展名透传口径。新增 `tests/test_v2621_emby_naming_and_duplicate_scrape_copies.py` 并注册至 `tests/run_all_tests.py`，10 套关联回归全部通过；升级《MediaFlow待复核清理模块需求与交互方案》至 `v2.6.21`。

## v2.6.20 待复核清理未确认异名目录组清源按钮前端门禁与自动解锁（2026-12-08）

- **统一「待复核清理」前置动作优先级与单卡清源门禁**　定位《被夺走的女儿：娜塔莉·霍洛威失踪案 (`[tmdbid=338684]`)》等同时具备 `already_archived` 与未确认「同 ID 异名目录组」卡片仍把「删除源端（本季）」显示为可点击紫色主按钮、点下后必然触发后端 `find_blocking_group_for_record` 拦截的体验缺陷。现修正前端分类解析顺序，使未确认目录组优先归为 `merge_directory`（`规范化归并`）并屏蔽该卡的无效批量勾选，与后端 `season_classifier.py` 保持一致。
- **卡片双态渲染、无障碍说明关联与确认后自动解锁**　新增 `getCleanRedundantBlockInfo(item, task)` 同步结合卡片证据与实时 `task.directoryGroups` 判定待确认（`pending_confirm`）及异名有意共存（`coexist`）阻塞态：受阻时徽章切为 `归档已齐 · 待先确认目录`，内联渲染带锁说明条（`#clean-block-hint-<id>`），突出主按钮「规范化归并」（共存态展示「修改目录确认」），将「删除源端（本季）」/「继续清理剧集外层」置为 `aria-disabled="true"` 锁定态并通过 `aria-describedby` 关联说明；`cleanSourceRedundantSingle` 与 `handleSingleAction('clean_redundant')` 统一前置拦截并以非阻塞 Toast 引导，绝不弹出确认框或提交必然失败的清源流水线；目录组确认后按钮自动解锁恢复可点。同步扩充 `tests/test_frontend_logic.js` 契约回归并升级《MediaFlow待复核清理模块需求与交互方案》至 `v2.6.20`。

## v2.6.19 订阅删源历史孤儿多目录组免疫、CD2 实盘单目录自愈放行与过期站点资源一键重查（2026-12-07）

- **订阅退订删源免疫已删任务孤儿 `DirectoryGroup` 并支持 CD2 实盘单目录自愈放行**　定位《密室大逃脱 大神版 (`[tmdbid=109096]`)》点击「取消订阅+删源」时误报 `存在未确认的同一作品有多个目录（TMDB 109096）` 的死锁根因：旧版删任务未级联清理遗留了历史孤儿 `DirectoryGroup` 记录，且网盘另一异名目录早已合并移除、当前仅存唯一目录。现升级 `subscription_service._find_live_blocking_group_for_cleanup`（覆盖单条预览、执行与批量删源全路径）：仅校验归属当前存活 `Task`（`DirectoryGroup.task_id.in_(select(Task.id))`）的目录组，并对命中的 `pending_confirm` 目录组向 CD2 实时复核父目录下同作品存活目录数——若其余重复/异名目录已不存在（实盘存活 `<= 1` 个目录），自动解除历史阻塞并安全放行退订删源；若实盘仍存在 `>= 2` 个冲突目录或 CD2 读取异常则严格保持 `409` 拦截。本地运行库中 181 条历史孤儿 `DirectoryGroup` 已先导出备份快照再清理收敛。
- **补齐 4 小时过期 / 未完成站点资源的全场景「重新查询所选站点」直接入口**　解决资源缓存超过 4 小时有效期提示 `本次站点查询未完成：资源核验已过期，请重新查询所选站点` 时缺少免重扫 CD2 的直达重查按钮的问题：在卡片过期提示栏右侧内联新增「🔄 重新查询所选站点」按钮，单卡操作区同步为剧集与未入库电影提供「🔄 重查站点 / 🔍 查补缺源」按钮；在 `🟡 部分已下·断更` 与 `🟠 往年老片死种` 顶栏新增「🔄 重新查询所选站点 (N)」按钮并在「查看站点结果」弹窗顶部常驻开放站点重查控制条；`start_batch_resource_audit` 全分桶自动将过期/待核实/报错条目置顶优先检索。新增 `tests/test_v2619_orphan_group_and_site_recheck.py` 并纳入 `tests/run_all_tests.py`，全套隔离回归与静态 DOM 审计 100% 通过；升级《MediaFlow剧集订阅智能清理需求与交互方案》至 `v2.6.19`。

## v2.6.18 剧集订阅 CD2 占号衍生集对齐、单卡退订删源连删纯刮削剧根与活跃连载已播缺集补缺闭环（2026-12-07）

- **CD2 实盘集数纳入独立占号正片级衍生期并透出视频文件总数**　定位《密室大逃脱 大神版 (2019) `[tmdbid=109096]`》S07 实盘含 16 个 `.mp4` 视频（覆盖 12 个集号，仅缺 `E04`、`E14`）却被报为 `10 / 14 集` 且重复检索 `E09`、`E11` 的根因：`subscription_cd2_index._scan_season_episodes` 硬过滤了所有 `parsed.is_extra` 视频，遗漏了独立占号的 `会员Plus`（`S07E09.Plus`、`S07E11.Plus`）。现对齐初检与分段引擎 `is_slot_eligible_derivative` 口径，将独立占号的 `会员Plus / 加更 / 纯享 / 超前` 等正片级衍生期计入已收录集数（严格排除 `Trailer / Preview / Clip / Tape` 预告短切片与 `SP / OVA` 特别篇），并在快照与卡片中同步透出 `cd2_video_file_count`（当视频文件数大于去重集数时展示 `· 共N个视频` 提示）。
- **单卡差异化「取消订阅+删源」与纯刮削源剧集根目录自动连删**　将电视剧 `🟡 部分已下·断更`、`⚫ 尚未入库`、`🟣 疑似短剧`、`⚠️ 异常特征` 四类条目的单卡操作按钮升级为「取消订阅+删源」（源端无残留文件或仅在归档库时自动安全降级为仅退订；`🟢 全季完结` 与所有电影订阅严格保持「取消订阅」仅退订不删文件）。修复单条删源预览遇到同季 `彩蛋 / 会员Plus` 误抛 `409` 的问题（仅拦截跨季视频），并升级单条与批量共用的 `_finish_source_directories`：删空目标季目录后，若源端剧集根目录下无其他季目录、零视频/字幕/STRM/下载临时文件，仅剩 `tvshow.nfo`、`poster.jpg`、`fanart.jpg` 等标准刮削资产或 `.actors / extrafanart` 纯图片附属目录，自动逐项清掉残留刮削文件、彻底删除源端剧集根目录并强制刷新 CD2 父目录，同时剔除 `sub_cd2_inventory_v1` 已删源路径；多季并存或含未知文件时严格留源保护。
- **「🔵 活跃连载」按需筛查已播缺集资源与单卡即时查源补缺（仅补缺、禁批量退订）**　在不改变活跃连载「锁定防退订」红线的前提下，为 `🔵 活跃连载` 页签补齐子筛选（`全部 / 已下部分·可查缺集 / 🎯 有源可补缺 / 0集待播或待下`）、「筛查已播缺集资源」与「批量补缺下载」入口，并新增单卡实时查源接口 `POST /api/moviepilot/subscriptions/{sub_id}/gap-fill-audit`（卡片 `🔍 查补缺源`）。`start_batch_resource_audit` 新增 `active_partial` / `active_all` 梳理桶（未检查条目与 MP 计数领先条目优先），`_audit_single_subscription_item` 强制结合 TMDB 分集播期仅检索截至今日已播出且 CD2 缺失的集号，已追平最新播期的剧集零站点请求直接跳过，且资源梳理弹窗在 `active_*` 模式下严格隐藏并拦截批量退订操作。新增 `tests/test_v2618_subscription_variety_and_active_gap.py` 并纳入 `tests/run_all_tests.py`，全套隔离回归与静态 DOM 审计 100% 通过；升级《MediaFlow剧集订阅智能清理需求与交互方案》至 `v2.6.18`。

## v2.6.17 媒体整理修复存储 `HTTP 500` 父级溯源、CD2 归档库跨库完备核验、提交后新失败即时回流与丝滑批量交互（2026-12-06）

- **兼容上游 MoviePilot `storage/list` 未建子目录 `HTTP 500` 并精准区分真实存储故障**　定位核验报错 `HTTPStatusError: MoviePilot HTTP 500 (/api/v1/storage/list): Internal Server Error` 的上游根因：MoviePilot `v2.15.6` 对尚未创建的目标子目录（如 `Season 1` / `Season 3`）因 `StorageChain.list_files()` 返回 `None` 触发 FastAPI 响应模型校验抛出 `HTTP 500`。现升级 `_StorageProbeCache.probe_file` 自动向上回溯最多 4 级父目录：当祖先目录可读且确实不含该子目录时，证实存储健康但目标子目录尚未创建并写入目录缓存（同季后续集数零额外请求）；若子目录实际存在于父目录却读取报错或整条祖先链不可读，则维持 `waiting_environment` 待核实拦截。
- **联动 CloudDrive2 归档库（`MF_ARCHIVE_ROOT`）跨库完备核验（`already_archived_verified`）**　修复已迁入归档库（如 `/115/Library_incs/nas.finish`）完备入库的做种剧集被误判为待整理、且因 MoviePilot 容器 FUSE 挂载点过期 dentry 触发秒级 `copy 失败` 的问题。新增 `_StorageProbeCache.probe_archived_target`（兼容异名发布组与跨分类多剧根索引检索，严格校验集号全覆盖、分段 `part` 对齐与有效体积），贯穿增量扫描、单条重查、执行前预检、在途核验与恢复待处理全链路自动核实结案（徽章 `归档库已入库(结案)`）。实盘 15 条卡滞在途项（《卡伦·里德的审判》S01 共 3 集、《姐姐家的产地直送》S03 共 12 集）在服务重启后首个心跳自动完成归档核实结案。
- **异步提交后后台新失败即时回流待处理与非阻塞批量交互升级**　记录提交前历史水位 `pre_submit_history_id` 并联动扫描打标 `post_submit_failure` 与 `find_subsequent_failure`：当任务已脱离 MP 整理队列且后台产生新失败记录时，按错误类型即时分流回 `conflict` / `waiting_environment` / `exhausted` 并展示最新真实 `errmsg`，不再悬停于「执行与核验中」。新增全局非阻塞 `showToast` 轻提示替代高频 `alert()` 弹窗，新增 `POST /api/moviepilot/transfer-repair/restore-batch` 及页签工具栏「全选就绪」「一键整理全部就绪」「立即核验全部」「一键退回空闲项」「全部恢复待处理」快捷入口。新增 `tests/test_v2617_transfer_repair_archive_and_storage500.py` 并纳入 `tests/run_all_tests.py`，全套前后端回归与静态 DOM 审计 100% 通过；升级《MediaFlow媒体整理智能修复需求与交互方案》至 `v2.6.17`。

## v2.6.16 任务顶栏冗余按钮降噪与「待收尾归档项」独立操作卡片重构（2026-12-05）

- **移除任务顶栏重复按钮，收拢为「重新核算 · 重新初检 · 删除任务」**　移除与「重新核算」后端逻辑 100% 重复的「重新评估本任务归属提示」按钮（后端保留 `/reevaluate` 路由兼容），并移除任务顶栏右上角与下方对账条「查看实盘明细」及左侧边栏「实盘目录与清理审计」重复曝光的「实盘目录账本」大按钮，大幅降低顶栏视觉噪音。
- **「一键全部收尾」独立上下文操作卡片与非阻塞反馈重构**　将收尾按钮与待收尾条目从「齐全可归档」说明横幅底部及「待复核清理」右上角拥挤按钮栏中剥离，改为按需呈现的独立上下文卡片 `#archiveFollowupCard`（`0` 待收尾项时完全隐藏零占位）：左文右钮清晰展示总季数与分类标签，通过原生 `<details>` 默认折叠明细列表，执行期间按钮呈加载防重入态（`aria-disabled="true"`），完成后通过 `role="status"` 内联状态条 `#archiveFollowupStatus` 非阻塞反馈结果，消除原生 `alert()` 弹窗打断。

## v2.6.15 跨批次未收尾归档回执防遮蔽与双模块「一键全部收尾」入口补齐（2026-12-05）

- **跨批次未收尾回执常驻透出（`historical_pending`）**　修复执行后续新归档批次（如全成功的后续小批次）后，`GET /api/archive/last-batch/{task_id}` 仅返回最新 `batch_id` 导致前序批次遗留的 `archived_pending_cleanup / partial_archived / archive_unverified` 条目及「一键全部收尾」按钮在顶栏消失的问题。现保持 `results` 为最新批次回执的同时，自动聚合任务下更早批次仍处于未收尾态的活跃回执于 `historical_pending`，直至全部收尾完毕。
- **「齐全可归档」与「待复核清理」双模块顶栏一键收尾联动**　「齐全可归档」顶栏合并展示最新批次与历史未收尾项并提供「一键全部收尾 (N)」；同时在未收尾卡片实际落入的「待复核清理」模块顶栏操作区同步展示「一键全部收尾 (N)」按钮（自动汇总批次回执与当前待复核外层残留卡片去重提交），避免跨模块查找按钮。实盘日韩动漫 5 部历史遗留待收尾剧集已通过该通道一次性完成缺失刮削补齐与源端剧集目录清除核验。

## v2.6.14 符合归档条件剧集全量移入归档库、源剧根自动清除与一键收尾闭环（2026-12-05）

- **回退 `v2.6.13` 繁琐冲突策略并基于 `v2.6.12` 重构无感归档收尾**　按用户实际操作流回退 `v2.6.13` 引入的多步骤冲突下拉策略与只读预览阻断，恢复“符合归档条件且无其它未就绪季目录时，一次归档直接全量迁入归档库并清除源端剧集目录”的高效闭环。
- **公共刮削资产与附属图目录统一自动迁入及同名冗余免阻断清源**　统一 `_is_known_show_public_asset` 与 `is_standard_scrape_asset` 单一事实源，完整覆盖 `background.<img_ext>`、`show4kbackground.<img_ext>`、`show4kposter`、`4kbackground`、`*-4k`、`seasonXX-background`、`cover`、`discart`、`theme.mp3` 等刮削资产及 `.actors`、`extrafanart`、`extrathumbs`、`backdrops` 纯图片刮削附属子目录。归档剧根缺失的资产原名迁入并单次强刷核验字节一致，归档剧根已存在同名刮削资产的（含 `tvshow.nfo` 等字节差异）保持归档原件零覆盖并直接清理源端冗余刮削，彻底消除因背景图未识别或刮削 NFO 字节差异导致的源剧根残留（存在未满足归档条件的其它季目录时仍严格保护留源）；同时豁免批次执行期间后台刮削重写 `.nfo` 引起的无害快照漂移。
- **一键「复查收尾 / 一键全部收尾」自动补齐清源与全链路回执同步**　升级 `POST /api/archive/reconcile`（支持单季 `season_record_id` 与批量 `season_record_ids` 合并父目录强刷）：核实目标季正片与计划文件齐全且无其它未归档季目录时，直接一步完成缺失公共刮削补齐、源剧集空壳清除，并统一回写 `SeasonRecord`（`archived`，真实未收尾时保持 `already_archived` 绝不误标终态）、`OperationLog`（`archive_receipt`）、`SourceDirectoryLedger` 与 `DirectoryCleanupAudit`。「齐全可归档」进入任务自动加载最近批次回执，并在存在多条待收尾项时提供「一键全部收尾 (N)」按钮，单次点击即可收敛存量待收尾剧集。
- **验证与文档同步**　新增 `tests/test_v2614_auto_archive_root_cleanup.py`（完整回放日韩动漫 5 部剧集 53 附件一次归档清源、多季保护、刮削附属目录及 89 季存量批次一键收尾）并纳入 `tests/run_all_tests.py`，连同 18 套前后端回归套件全量通过；升级《MediaFlow齐全可归档模块需求与交互方案》至 `v2.6.14`。

## v2.6.12 归档剧根收尾闭环、同 ID 嵌套治理与独立实盘目录账本（2026-12-05）

- **分段保留版本与同剧多季归档外层自动收尾（R1–R3，A01–A05）**　解除 `preserve_versions`（`period_ready` 保留全部版本归档）跳过源剧根收尾的限制，单季迁出且无他季时自动同步缺失公共刮削资产、清理空壳并强刷父目录确认。`/api/archive/preview` 新增按 `show_path` 聚合的 `show_root_plans`，消除同剧 `S01` 与 `S02` 同批归档因互见对方季目录而双双跳过删根的死锁，兼容单次多季提交与前端流水线按季串行提交。收尾过程显式区分 `season_state`（`season_archived`）与 `root_state`（`root_cleaned` / `root_retained_expected` / `root_cleanup_pending`）；遇未知附件、活跃下载临时文件（`.!qb`、`.aria2`、`.part` 等）或删除后父目录强读仍可见时，不隐藏为终态 `archived`，保留单张 `shell_root:{show_path}` 可见卡片（`already_archived` + `source_root_followup=True`）留驻「待复核清理」。
- **独立实盘顶层目录账本与存量外壳分级收尾（R5，A06–A10）**　新增 `source_directory_ledgers` 实盘顶层目录账本（`directory_ledger_service.py`）与原生 `<dialog id="directoryLedgerDialog">` 对账弹窗，严格分列「CD2 实盘顶层目录数」与「五模块作品季数」；前四模块待办为 `0` 且实盘仍有留源目录时显式提示「待办为 0 不代表网盘已清空」，读取超时或异常目录单列为 `scan_failed` / `unscanned` 绝不标空。新增 `POST /api/archive/show-root-cleanup/preview` 与 `/execute`（`show_root_cleanup_service.py`），每次基于最新实盘核验执行纯刮削外壳收尾；严格保护同分类无归档目录的外壳（如《导演竞技场》）、归档仅存他季的纯附件季（如《背包客》`S01`，绝不用归档他季核销源端本季）以及存在未收录独立内容键的 `Specials / Season 0`（如《半熟恋人》），同时补齐整期核验对成对分段的覆盖识别。
- **同 ID 祖孙嵌套治理、只读孤立目录组检查与删任务审计留存（R4 / R6，A08–A11）**　`resolve_effective_top_show_path` 与 `compute_archive_target` 自动识别显式同 `[tmdbid=ID]` 的外层／内层目录嵌套（如《死亡游戏》，严格保护显式异 ID 子作品），对齐分类键与标准一级归档路径；卡片同屏展示真实顶层与嵌套内层路径，收尾预览列出内外层同名附件字节差异，按 `Season -> 内层剧根 -> 外层剧根` 由内到外逐层核验清理且零覆盖归档已有文件。新增 `directory_cleanup_audits` 独立收尾审计表与只读诊断接口 `GET /api/tasks/audit/orphan-directory-groups`；`DELETE /api/tasks/{id}` 自动作废未执行的 `previewed` 预览令牌（防陈旧快照复用），解除已完成 `OperationLog` 的级联删除并永久保留实盘目录账本与清理回执。
- **验证与文档同步**　新增 `tests/test_v2612_directory_ledger_and_root_cleanup.py`（覆盖 A01–A11）与 `tests/test_v2612_ledger_ui.js` 并纳入 `tests/run_all_tests.py`；五份治理模块需求与交互方案统一升级至 `v2.6.12`。本次均在隔离测试环境验证，未自动改动生产数据库与真实网盘文件。

## v2.6.11 衍生节目清理保护与部分执行回执（2026-12-04）

清理规则升级到 v2.6.11。根据发行名的“萌娃当家”或集号后的 Kids 标记独立保留衍生节目及其附件。历史删除记录也须按当前内容分类核对。旧预览需重新生成。单季已发生部分删除且仍有问题时，逐季日志和汇总均显示“部分执行”。网盘异常消息为空时显示异常类型。

## v2.6.10 综艺期数、发行编号与尾项取证（2026-12-04）

资料的分集标题能逐条组成完整、连续的上下段或上中下段，且与豆瓣同季期数一致时，按已确认的分段编号核对实物。仅标题为通用集号的额外尾项单列。无日期尾项暂缓补缺，有日期但内容未明的尾项转待核实。同号纯享、加更、加播、直播回放等记录为已见版本；无法核实与正片对应关系时，暂缓补缺及归档。

| 验收 | 预期结果 |
|---|---|
| D23 | 12 期上下段对应 E01–E24，E25–E36 无日期且标题仅为集号。E01–E24 齐全时缺号为空，范围内真实缺段仍可补。 |
| D24 | 10 期由 28 个有标题分段组成，E29–E30 有日期但内容未明，部分编号只见同号衍生版。转入核实，不推送这些编号。 |
| D25 | 标题未覆盖全部期段、季资料不完整、有待播期或文件已超出已证实范围时，不能按此规则缩减总数。 |
| D26 | 多个缺号同时显示数量与实际编号区间，避免将缺少多少集误读为缺少第几集。 |

本次对缺集待补 219 季的 438 个记录路径做只读盘点。14 季有普通视频与旧缺号同号，9 季有仅衍生版本与旧缺号同号，7 季的缺号与无日期资料重叠，各类可能交叉。编号重合仍须核实季号、期段和版本，不能直接按数量结案。两季重点案例通过实盘只读初检复算，57 项后端相关测试通过。

## v2.6.9 核查结果可解释回执（2026-12-04）

主按钮改为「自动取证并重新分流」。返回每季真实模块去向和判断依据，执行后分组显示已移出异常、仍需核实、失败／回执待确认、暂不处理与未执行数量。已结案记录注明沿用结果。完成取证但分类未变的条目仍展示原因，完整呈现所选条目。

仅定向核查返回逐季回执，整任务重算沿用已有汇总，避免无必要的全任务重复明细查询。回执使用统一作品季分类，兼容多目录聚合和副本待清理。取证之后的归档、清理与下载在对应模块继续预览执行。

已通过 23 项后端测试及核对交互、业务契约、DOM 静态审计 3 份前端脚本。旧版提示只显示请求完成数，缺少该批次完整分流回执，不能用当前累计变化反推某次批量操作的精确贡献。

## v2.6.8（2026-12-03，本地实现，运行加载待验收）

- 完成当前综艺 44 季逐项核查，16 季适合优先自动复核，28 季保留身份、季号、播期或文件范围核验。见 [逐季报告](archive/reports/MediaFlow综艺44季异常核查-v2.6.8.md)。
- 修复补缺后用期数判断流水集号超号，要求完整有效的期段映射。普通重查补缺内容冲突复用原完整复核与指纹门禁。
- 修复已核实连载的仅附件季误留异常，新增「智能核对所选」逐季取证、进度、防重入及断连回执。
- 验证通过 92 项后端回归，以及智能核对交互、前端业务契约和 DOM／事件静态审计 3 份前端脚本。生产条目的新版分流效果另行验收。
- 异常模块方案文件名、标题、基线与引用更新为 v2.6.8。实际 44 季结果尚待新版运行核查，媒体操作仍由对应预览和确认流程执行。

## v2.6.7（2026-12-03，本地修复，运行验收待完成）

- 修复综艺整期文件与完整分段混合覆盖漏算。《势均力敌的我们》S01 的 E06-Part1 与 E06-Part2 能正确解析，但此前整期覆盖集合未纳入完整分段，导致与其他期整期文件合并核对时仍进入集数口径异常。现按每期映射要求核验全部分段，再与已确认口径的整期文件共同计算覆盖。
- 完整覆盖文案明确显示「整期文件与完整分段合计覆盖全季」。缺段时按尚未确认完整覆盖的期号提示，保留整期口径、连载状态及跨库版本核验。
- 新增 9 项回归并纳入总运行器，含用户文件名、完整初检入口、单段／重复同段／三段缺段、零字节、错季、未核实整期口径、跨库与连载场景。连同分段自动核验、v2.5.97、v2.5.98 与 v2.6.5 专项，共 30 项通过。
- 本次读取了该季数据库中的分期映射与整期口径证据，未读取最新 CD2 实物清单。未重启服务或更新生产条目，当前卡片实际重算仍待运行验收。

## v2.6.6（2026-12-03）

- **CloudDrive2 网页端目录直达真实路由对齐（`/?page=files&path=`）**　核验 CloudDrive2 Web UI（Leptos WASM）前端路由实现，定位 `v2.5.98` 构造 `/?path=...` 因缺少 `page=files` 查询参数，导致 `URLSearchParams.get("page")` 为空而落入默认总览页（Dashboard）或启动页、未能进入目标剧集目录的根因。现统一升级 `buildCd2WebUrl` 为 `${base}/?page=files&path=${encodeURIComponent(cleanPath)}` 并规范化非根路径尾部斜杠。
- **未创建归档目录与已清理源季空壳智能降级**　新增 `resolveCd2SeasonJumpTargets`：当本季尚未在归档库创建文件夹（`dual_archive_info.primary_path` 为空）时，自动回退打开已存在的上级归档分类目录并诚实标注为「打开归档分类目录」；当本季源子目录已清理、仅剩剧集外层目录（`source_root_followup` 或 `source_season_cleanup.verified`）时，自动直达残留的源剧集外层目录（「直达源剧集目录」），避免点入不存在的子目录报错。
- **验收**　新增 `tests/test_v266_cd2_deeplink_routing.py` 并注册至 `tests/run_all_tests.py`，联同 `test_v2598_variety_anomalies_and_cd2_links.py`、前端静态审计与契约测试全量通过。

## v2.6.5（2026-12-03）

- **归档分段与拆分版全季覆盖核验对齐及同剧外层外壳联动收敛**　定位《一年一度喜剧大赛 (2021) `[tmdbid=136503]`》S01（及《灿烂的市集 `[tmdbid=298626]`》S01）在初检已核实 `24/24` 集归档齐全，执行清理时却报「归档目录已无法核实全季覆盖」的根因：`_clean_source_redundant_impl` 仅统计非分段单集文件，未与 `inspector.py` 对齐 `count_effective_segmented_units`（按期号 `PartA+PartB` / `Part1+Part2` 成对折算等效集数）、跨集叙事副标题 `Part` 识别、槽位衍生正片以及双源 `is_split_edition` 整期覆盖口径。现统一双端覆盖核验，并在源剧根空壳物理移除确认后自动将同剧下其余无源文件的虚拟外层季记录（如 S02）一并收敛结案，消除重复点击。归档分段残缺或总数不足时仍严格阻断删源。
- **目录归并无关源季免快照与目标规范目录刮削刷新豁免**　定位《乘风 (2020) `[tmdbid=104716]`》异名目录确认并合并时报 `Season 6` `.nfo（文件标识、修改时间）` 变化的根因：源端仅有单一目录、仅执行归档库旧异名目录原地重命名时，预览为提取前缀样本仍对未参与迁移的 `Season 6` 采集了全文件快照，被 Emby 后台定时重写 `.nfo` 触发误拦截。现对无源端迁移／清理动作的纯归档改名或仅保存指向计划不再持有源目录快照，未发生文件迁入的目标季轻量读取不入快照；同时在多源合并中新增 `_is_benign_target_scrape_drift`，对保留不删的目标规范目录豁免无路径碰撞的 `.nfo / .xml / 海报` 刮削重写与 UUID 临时文件消长，而目标视频／字幕／子目录变动、目标重名碰撞及旧源目录快照漂移一律维持严格阻断。
- **验收与方案同步**　新增 `tests/test_v265_segmented_clean_and_merge_nfo_drift.py` 并注册至 `tests/run_all_tests.py`，联同 `p0_probe`、`test_v2555_merge_guards`、`test_v2539_directory_merge`、`test_v2560_source_root`、`test_v260_archive_plans` 及前端契约审计全量通过；同步升级《MediaFlow待复核清理模块需求与交互方案》至 `v2.6.5`。

## v2.6.4（2026-12-02）

- **媒体整理修复自动透传目录级刮削与分类子目录策略**　定位手动整理修复入库剧集未生成 `.nfo` 与缩略图的根因：MoviePilot `v2.15.6` 上游 `ManualTransferItem` 将 `scrape` 默认定义为 `False`（未传时强制跳过刮削，不会继承目录设置中的 `scraping: true`）。现升级 `preview_repair_item`、`execute_repair_plans` 与 `build_mp_manual_transfer_payload`，从 `/api/v1/transfer/manual/target-path` 返回值中同步提取并透传 `scrape`、`library_type_folder`、`library_category_folder`，使修复整理入库的元数据刮削与原生自动整理保持完全一致。
- **已入库目录免重拷一键补刮削与目录安全边界**　新增 `MoviePilotClient.scrape_media_path`、`scrape_repair_target` 与 `POST /api/moviepilot/transfer-repair/items/{id}/scrape` 接口，并在「已解决」分组头提供「补刮削本组目录」按钮。对季目录（`Season X / Specials`）或含 `[tmdbid=...]` 的作品专属目录按 `dir` 触发 MoviePilot 原生补刮削并经 `storage/list` 实盘清点回执 NFO 与图片数量；对无专属外层的公共平铺分类目录严格退化为 `file` 单文件刮削，防止误扫整库。同时优化 `verify_repair_item` 对 MP 队列中 `failed / cancelled` 任务的即时退回提示。
- **验收与方案同步**　新增 `tests/test_v264_transfer_repair_scrape.py` 并注册至 `tests/run_all_tests.py`，6 套前后端关联测试套件全量通过；同步升级《MediaFlow媒体整理智能修复需求与交互方案》至 `v2.6.4`。

## v2.6.3（2026-12-02）

- **媒体整理修复两阶段批量预览与异步入队（规避 MoviePilot 同季作业锁静默丢单）**　复盘实盘《密室大逃脱 第7季》12 集（单集 `5.1 GB`、`copy` 物理复制耗时 ~108s）仅首集落盘、其余 9 集卡在核验态的根因：MoviePilot `v2.15.6` `JobManager._job_view` 按 `(media, season)` 聚合，同季已有任务运行或排队时再调用 `preview=true` 会导致预览文件残留于 `_job_view`，使紧随其后的正式提交被 `put_to_queue` 静默跳过却返回 `{"success": true}`。现重构 `execute_repair_plans` 为严格两阶段执行——**阶段 A** 共享单轮目录与 `target-path` 缓存先完成本批次全部条目的 `preview=true` 校验（若检测到 MP 实时队列中同季已有在途作业则跳过远程预览仅做本地存储与参数核验），**阶段 B** 通过 `POST /api/v1/transfer/manual?background=true` 异步投递至 MP 整理队列，彻底消除大体积复制下的 `60s` HTTP 同步阻塞超时与同季丢单。
- **预览 `target` 真实文件路径提取、队列实时对账与自动轮询**　`parse_mp_preview_response` 优先读取 MP `v2.15.6` 预览项 `target` 文件路径，并在 `verify_repair_item` 中兼容从 `preview.items[].target` 自愈旧版误存的裸目录路径。未落地在途项实时联动核对 MP 整理队列，明确区分「MP 拷贝整理中 (`running`)」「MP 队列排队中 (`waiting`)」与「队列已空 · 待复查 (`in_mp_queue=false`)」；新增 `POST /api/moviepilot/transfer-repair/verify-inflight` 接口，前端存在在途任务时每 `6 秒` 静默推进核验并无闪烁刷新进度，后台调度心跳在有在途任务时自适应缩短至 `15 秒`。
- **精简行尾易误触「保护此项」入口与补齐「恢复待处理」闭环**　移除修复列表每行末尾无差别展示的盾牌图标，避免误触将待处理或在途条目锁入搁置态；同步修复 `update_item_plan_choice` 修改集号时未刷新 `plan_json.episode_detail` 的问题。将记录区更新为「跳过与搁置记录」，新增 `POST /api/moviepilot/transfer-repair/items/{id}/restore` 与页面「恢复待处理 / 退回待处理」按钮，支持对搁置保护项、源缺失跳过项及脱离 MP 队列的卡滞核验项一键无损恢复至 `ready`（保留用户已确认的季号与集号）。
- **验收与实盘恢复**　新增 `tests/test_v263_transfer_repair_execution_and_ux.py` 并入 `tests/run_all_tests.py`，连同 `test_transfer_repair.py`、`test_v262_batch2`、`test_v261_moviepilot_ui.js`、`test_frontend_logic.js` 全量通过；在线备份本地运行库并无损恢复全部 11 条《密室大逃脱 第7季》（`S07E01`、`S07E03–E12`）至待处理就绪态；同步升级《MediaFlow媒体整理智能修复需求与交互方案》至 `v2.6.3`。

## v2.6.2（2026-12-02）

- **初检范围保护与单目录重试**　CD2 目录发现与季扫描逐路径区分「成功且为空」「读取失败」和「尚未扫描」。根目录超时保留整轮旧季记录与上次核实时间，不覆盖为 0 季；子目录局部超时只更新已核实范围，顶栏提示未完成原因、列出沿用上次结果的模块季数并提供「重试此目录」（`POST /api/tasks/{task_id}/retry-directory`），重试仅刷新此前失败范围；真实返回空列表正常反映空目录。
- **订阅补缺回执与分集清历史**　逐个保存候选种子的覆盖集号与提交回执，区分明确接收、明确拒绝和结果待确认。仅对明确接收的集号清理 MoviePilot 转移历史（`explicit_only=True`，例如只补 `E08` 时保留 `E01–E07` 历史）。提交超时先核对活跃队列与下载记录并保留原请求待复查，不立即换种重推；后续在队列命中原任务时自动跳过重复推送，批次部分成功时逐项呈现结果。
- **整理失败断点续扫与存储待核实**　在 `TransferRepairBaseline.config_json` 中分别记录最新检查位置与较早记录回补断点，达到单轮分页上限后下轮兼顾顶部新增失败与未扫完旧页，按历史记录 `id` 跨重启去重防止页码下移漏项或重复建项，页面同时展示本轮新发现数和历史回补状态。`list_storage_dir` 仅对合法目录列表结构确认读取成功，未知结构或超时进入 `waiting_environment`（待核实），记录存储、目录与原因，不按源文件缺失跳过，恢复后自动重读。
- **大任务两阶段分类与页签性能**　季列表接口先读取身份、季号、目录组及下载分桶所需字段完成跨目录全局归并与页签筛选，再仅为命中页签的作品季生成完整卡片明细，并引入单次 JSON 解析缓存消除重复反序列化。
- **本地基准与验收**　200 季连载隔离样本访问 `gap_view=no_resource` 空页签时，完整明细生成次数从 `200` 降为 `0`，中位耗时由 `94.77 ms` 降至 `41.67 ms`（提速 `2.3x`）；212 条混合样本（含跨目录同季、部分已推、确认无资源）在全部 10 种页签筛选下的作品 ID、分类计数、排序及回执与改造前完全一致。新增三批专项验收套件并入 `tests/run_all_tests.py`，全量隔离回归与前端契约审计均通过，沿用现有 SQLite 数据库无需表迁移。

## v2.6.1（2026-12-02）

- **剧集与电影订阅**　缓存核对订阅及媒体身份，媒体识别失败，以及超过四小时的可下载或无合格资源结果，均回到待核实。类别站点暂停或下载队列不可读时，跳过站点检索并显示原因。主动查询重新检查无资源与在途项。补缺前读不到活跃队列时停止推送，失效的专项会话须重新梳理。页面分别展示可补缺、本轮无合格资源、待核实、已在下载。
- **媒体整理修复**　修复 SQLite 时间回读后的等待时长计算。提交回执不明确时保留在途状态，核验只处理已提交任务。支持按语种和扩展名核对伴随字幕。等待环境恢复的自动重试先重诊断。
- **手动资源下载**　支持按关键词或按电影、剧集 TMDB ID 搜索。手动推送仅在 MoviePilot 明确接收后显示成功。直接调用 `/api/moviepilot/download` 的脚本若需联动清理旧整理记录，须显式传入 `clean_transfer_history=true` 与指定集号。
- **执行效率与统计**　每轮按等待顺序核验至多 20 项，同轮复用目录清单和成功历史。隔离样本中，同一作品同目录的 20 个在途条目合计读取目录一次、查询成功历史一次。仪表盘改用 SQL 分组汇总，1,000 条样本分属三组时，统计查询向应用返回 3 行，并可区分队列为空与读取失败。
- **升级**　沿用现有数据库，进入运维页后可分别刷新电视剧与电影查询。队列读取失败时，整理摘要接口的 `mp_queue_count` 为 `null`，可通过 `mp_queue_status` 区分未配置、读取失败及成功。
- **验收**　既有 72 套离线回归和新增的运维界面套件均通过。无头 Edge 在 1280 px 和 390 px 下核对了站点结果分流、队列读取失败、电影 TMDB ID 搜索及下载拒绝回执。数据及上游响应均为隔离样本。

## v2.6.0（2026-12-02）

- **升级与兼容性**　沿用现有 SQLite 数据库。归档执行和单季副本清理须使用刚生成的预览计划；旧网页或直接调用写接口的脚本需刷新并先预览。两类短期计划有效期为 30 分钟。此前生成的批量删源预览请重新生成，以确认是否包含剧集外层。发布包含本地编译的页面样式与字体，运行服务无需安装 Node。
- **归档与连载**　普通和强制归档、原地花絮整理统一检查连载保护。计划绑定可执行季、模式及快照，在改变旧剧根名称或创建目标目录前核对实际文件。冷启动后按批次顺序恢复完整回执，区分已归档、外层待清理和待核验。
- **复核与删源**　单季、勾选清理展示保留与删除清单，确认时按服务端计划执行。受保护季无法核验活跃下载时暂缓。批量放弃补缺按剧根列出附件与容量；剧根单列授权、最终核验、单独返回结果。
- **缺集与异常**　三个缺集页签与服务端筛选对齐，未识别的筛选值返回 422。整季包缺候选 ID 时核对作品、季号和可用年代线索，可信来源计数冲突保留待核实。异常主卡使用与页签一致的子分类；订阅清理只默认选择明确得到无资源结论的断更项。
- **性能**　季清单分批预取台账与偏好，归档预检复用任务内分类查询，批量删源预览复用剧根目录与活跃下载清单。页面并行读取季清单和目录组，Tailwind 样式与图标随项目分发。
- **本地基准**　无台账的缺集任务、内存 SQLite、预热一次后取八次中位数。1、25、100 季清单从 8、128、503 次 SELECT 降至 7、7、7 次，25 季由 89.75 ms 降至 7.40 ms，100 季由 338.34 ms 降至 13.70 ms。归档预检的作品季及目录组分类部分在 1 和 25 季均为 2 次 SELECT。CD2 和 MoviePilot 的真实耗时仍取决于网络和服务端。
- **文档与验证**　五份模块方案与产品版本同步。`python tests/run_all_tests.py` 包含本版专项，`--extended` 追加其余离线历史套件；`--live` 另行启用真实服务检查。核心入口为 [归档计划回归](../tests/test_v260_archive_plans.py)、[缺集清单与身份回归](../tests/test_season_query_and_pack_evidence.py)、[界面回归](../tests/test_v260_workflow_ui.js) 和 [删源范围回归](../tests/test_v2586_discard_show_dir.py)。
- **验收结果**　72 套离线回归通过，含修正后复跑。独立无头 Edge 在 1280 px 与 390 px 下验证了五个模块、键盘切换、缺集空状态、版本徽章和本地静态资源。媒体操作使用模拟盘，未连接生产网盘或下载服务。

## v2.5.99（2026-12-02，已同步 GitHub）

- **「缺集待补」部分在途且余集确认无源自动归入等待回执、入库后自动收口无资源与新增缺号筛选校准**：
  - **消除「部分已推 + 余集无合格资源」在待补页反复无效陪跑重搜（`app/services/gap_fill_tracker.py`、`app/core/season_classifier.py`）**：
    - 复盘现网「综艺」任务批量补缺后仍有 51 季停留在「缺集待补」根因：其中 27 季已有部分分集推送在途（`blocking_eps` 非空）且剩余可补缺号已逐集落盘确认无合格资源（`NO_RESOURCE_OUTCOMES`），旧逻辑因防误删隔离不入 `no_resource` 却将其留在 `todo` 计入「待搜索」，导致全选批量推送反复无效重搜；
    - 升级 `compute_season_gap_fill_view`：当存在在途分集且剩余全部 `actionable_missing` 均已覆盖检索并逐集落盘确认无合格资源时，标记 `partial_exhausted=True` 并自动归入 **「等待入库／回执 (`pushed_pending`)」**（继续严格隔离「无合格资源」批量删源池，同作品多目录若有未搜目录仍保守留 `todo`）；待在途分集下载入库并执行「核对入库」后，无需二次重搜即可自动平滑收口至 **「无合格资源 (`no_resource`)」**。
  - **补齐新增单分段缺号子筛选覆盖与等待页透明状态展示（`frontend/index.html`）**：
    - 升级 `getGapFillLists` 的 `未搜索` 子筛选，自动纳入含新增未检索缺号（如 `v2.5.97` 新识别出的孤立单分段缺号尚未覆盖检索）的条目，确保 `未搜索 + 部分已推 + 接口失败 == 全部待补` 零黑盒遗漏；
    - 「等待入库／回执」页对 `partial_exhausted` 卡片直观展示 `（已推 X 集待入库 · 余 Y 集暂无源）` 与自动收口说明，并保留单卡 **「重搜余集」** 快捷按钮以便调整站点规则后按需单季补搜。
  - **新增专项回归测试与方案升级**：新增 `tests/test_v2599_partial_exhausted_gap_routing.py` 并注册至 `tests/run_all_tests.py`；同步完善并升级《MediaFlow缺集待补模块需求与交互方案》至 `v2.5.99`（重命名为 `MediaFlow缺集待补模块需求与交互方案-v2.5.99.md`）。

## v2.5.98（2026-12-01）

- **「异常剧集 · 综艺全场景」七大类异常根因治理、Emby 花絮智能命名、MoviePilot 站点整季包探针与 CloudDrive2 目录一键直达**：
  - **1. 点分隔集号识别与英文片名防误吸花絮（`app/core/episode_parser.py`）**：
    - 复盘《17号音乐仓库 (2023) `[tmdbid=224983]`》S03 归档库实存 10 集却提示「归档库已核实 6/10 集，缺 [7, 8, 9, 10]」根因：`E07–E10` 采用 `No.17.Live.House.2025.S03.E07` 点分隔集号，旧正则未识别 `S03.E07` 导致英文片名 `Live.House` 残留并误中 `Live -> is_extra=True`；
    - 全面升级 `_EPISODE_PATTERNS` 与 `se_matches` 兼容 `S03.E07 / S03_E07 / S03-E07` 分隔写法，同时在剥离剧名后单独提取双 `SxxExx` 之间的中文衍生提示（如 `彩蛋`、`超前营业`、`纯享`），彻底消除英文片名误吸并保持中文衍生标记零漏识。
  - **2. 归档库 `PartA/PartB` 分段单元折算与去除 `segmented` 阻塞（`app/core/segments.py`、`app/core/inspector.py`、`app/api/tasks.py`）**：
    - 复盘《一年一度喜剧大赛 (2021) `[tmdbid=136503]`》S01/S02、《灿烂的市集 `[tmdbid=298626]`》S01、《你好，种地少年 `[tmdbid=238136]`》S03、《恰好去远方》S02、《我们恋爱吧》S06 卡在 `archive_check` 的根因；
    - 新增 `count_effective_segmented_units` 自动折算归档库成对 `PartA+PartB / Part1+Part2` 等效集数单元（如 `12×2=24` 对齐官方 `24` 集），同步对归档目录执行 `diagnose_periods_structured` 期段核验，并移除 `already_archived` 判定的 `and not segmented` 历史枷锁；打通单季远程重查对「源端全剧目录已外部移删」及「仅剩无季剧根外壳」的自动对账结案（`source_absent` / `already_archived`）。
  - **3. 越界彩蛋／花絮自动按 Emby 官方规范智能重命名至 `extras` 目录（`app/core/episode_parser.py`、`app/core/auxiliary_inventory.py`、`app/core/inspector.py`、`app/api/archive.py`、`frontend/index.html`）**：
    - 针对《一见你就笑 (2025) `[tmdbid=289210]`》S01 正片 20 集齐全但附带 `S01E25...彩蛋...Egg.mp4` 被报越界待核实的问题：新增 `build_emby_extra_filename` / `build_emby_extra_companion_name` 及 `is_emby_extra_subdir`（原生认可 `extras / specials / behind the scenes` 等 Emby 官方花絮子目录）；
    - 正片齐全时越界/无集号彩蛋花絮不再阻塞进入「齐全可归档」，归档执行时自动创建 `Season X/extras/`、剥离误导性的 `S01E25` 集号智能重命名为 `剧名 - 彩蛋25 - ...`（同步迁移缩略图/字幕并清除错误的越界集号 `.nfo`），详情弹窗同时提供 **「按 Emby 规范智能命名花絮」** 一键原地整理按钮。
  - **4. MoviePilot PT 站点整季包完结与期数自动探针（`app/core/inspector.py`）**：
    - 针对《一起开麦吧 (2025) `[tmdbid=302997]`》S01、《话说山海》S01、《炸裂吧！女孩》S01 等 TMDB/豆瓣缺失分集排播日期导致 `播期：待核实` 的综艺：新增 `_probe_mp_season_pack_evidence` 与 `_parse_mp_season_pack_torrents`；
    - 仅在 `evidence_pending` 或无总集数时按需检索 MoviePilot 站点资源（如观众、馒头等），严格过滤单集散种、跨季合集与连载种子，精准提取 `全10期 / 全15集 / S01 Complete` 整季包共识，自动核实完结状态并收敛虚高无日期集数，驱动条目直入「缺集待补」或「齐全可归档」。
  - **5. 流媒体流水号「纯享／加更／陪看／超前营业」并存与独立占号识别 + 中文拼音混合发行名桥接（`app/core/episode_parser.py`、`app/core/segments.py`、`app/core/inspector.py`、`app/core/identity_resolver.py`）**：
    - 解决《令人心动的offer》S07、《现在就出发》S02、《地球超新鲜》S01 等流媒体按统一流水号编排（部分集号由 `纯享 Pure / 陪看 Watch / 加更 Plus` 独立占据或与正片并存）误报「另有期号仅见衍生版本文件已隔离留存」的问题，同时严守短预告／零碎切片（`Trailer/Clip/花絮`）与半期残段防误充正片底线；
    - 新增 TMDB 原始未剥离分集总数对齐（修复《快乐老友记》S02 `E07 超前营业` + `E11 加更` 共 `15/15` 集被误报缺 `E11` 且越界 `[14, 15]`），并升级 `_titles_compatible` 支持同目录「中文+拼音」簇与英文译名簇自动桥接（消除《种地吧》S01、《一饭封神》S01、《至爱的亲爱的》S01 伪冲突）。
  - **6. 详情与手动复核弹窗新增 CloudDrive2 目录一键直达按钮（`app/api/system.py`、`frontend/index.html`）**：
    - `/api/system/config/roots` 与 `/api/system/version` 安全透出脱敏 `cd2_url`（严禁暴露 `cd2_token`）；在「查看详情」弹窗的 **源端：**、**归档目标：** 行尾及「手动复核」弹窗的 **当前目录:** 行尾新增 **「直达源目录」／「直达归档目录」／「直达 CD2」** 跳转按钮（精确编码 `/?path=...`），一键新标签页直达对应网盘目录。
  - **7. 新增专项回归测试与方案文档升级**：新增 `tests/test_v2598_variety_anomalies_and_cd2_links.py` 并注册至 `tests/run_all_tests.py`；升级《MediaFlow异常剧集模块需求与交互方案》至 `v2.5.98`。

## v2.5.97（2026-12-01，已同步 GitHub）

- **「齐全可归档 · 初检／归档全链路」智能分段完整性自动核验放行与残缺单分段自动转入「缺集待补」免手动闭环**：
  - **统一正片分段完整性语义核验引擎，彻底终结「源季含分段编号文件」一刀切人工阻塞（`app/core/segments.py`、`app/core/episode_parser.py`、`app/api/archive.py`）**：
    - 复盘现网批量归档预检中 6 部剧集（《厨艺大师》S16、《盲盒旅行局》S01、《女子推理社》S01、《忙忙碌碌寻宝藏》S01、《无限超越班》S01、《喜剧之王单口季》S03）均被 `any(segment_number(...) is not None)` 粗糙拦截的问题；新增 `analyze_regular_segment_integrity` 与 `is_story_arc_episode_title_part`，全自动免人工放行 4 类合法分段形态：
      1. **非正片衍生与附件分段自动隔离**：正片均为完整单集，仅 `加更 (Extra.Version)`、`福利局 (Plus)`、`纯享`、`花絮` 等衍生视频或 `.nfo/.jpg` 附件携带 `Part1/Part2`（如《盲盒旅行局》S01）；
      2. **整期正片兜底 + 同集分段共存**：各集已有无分段完整正片，同时保留同集 `Part1+Part2` 版本（如《女子推理社》S01、《忙忙碌碌寻宝藏》S01）；
      3. **成套连续分段配齐（集内配对／跨相邻集顺序配对／跨库上下段互补）**：同集内具备从 `Part1` 起的连续分段（如《无限超越班》S01 的 `Part1+Part2`），或跨相邻集按 `E01→Part1, E02→Part2` 顺序成对，或源端 `Part2` 与归档库既有 `Part1` 跨库无冲突互补汇入；
      4. **欧美剧英文分集篇章副标题独立成集**：精准识别集号与 `Part N` 之间含明确英文剧情副标题词的独立单集（如《厨艺大师》S16 的 `S16E18.Finale.Part.2`、`S03E08.Elevation.Part.1`）；同时加固 `detect_segment_part` 正则词边界，兼容紧连 `PartA~PartD` 的同时彻底杜绝将 `Party` / `Parts` / `Apartment` 等英文词误吸为分段。
  - **孤立残缺单分段全自动剔除伪齐全并自愈导流至「缺集待补」（`app/core/inspector.py`、`app/api/archive.py`、`app/services/download_service.py`、`frontend/index.html`）**：
    - 针对某集正片仅存孤立残缺单分段（如《喜剧之王单口季》S03 的 `E01` 仅存 `S03E01-part4` 而无整集、缺 `Part1..3`）：初检与重复清理后重算直接从已收齐正片集剔除该集并自动归入「缺集待补」（`download_needed`，`missing=[1]`）；
    - 对历史存量误标 `archive_ready` 的记录，在归档预检或执行时当场无损自愈更新为 `download_needed`、刷新任务统计并在前端后台静默同步列表（提供「前往『缺集待补』查看」直达按钮），同时完全不阻塞同批其余合格剧集一键归档；同步扩充 `download_service` 多位数分段词干剥离与 `review_engine` 空视频目录保护。
  - **新增专项回归测试与方案文档升级**：新增 `tests/test_v2597_smart_segment_auto_archive.py` 并注册至 `tests/run_all_tests.py`；同步核对更新《MediaFlow齐全可归档模块需求与交互方案》至 `v2.5.97`。

## v2.5.96（2026-12-01，已同步 GitHub）

- **「待复核清理 · 批量冗余清理」Emby 原子保存残留 UUID 刮削临时文件自动清理与外层收尾闭环**：
  - **扩展识别 Emby / Jellyfin 定时刮削原子写中断遗留的 `<UUID>.<刮削扩展名>` 临时文件（`app/core/auxiliary_inventory.py`）**：
    - 复盘现网综艺《新世代厨神 (2025) `[tmdbid=298620]`》S01 与《终极生还组：丛林篇 (2026) `[tmdbid=322803]`》S01 在「批量冗余清理」中报 `源剧集目录存在未知附件 (3e668123-df56-4c1b-b56a-feae20b569e7.jpg, ..., cd9678ef-f469-4572-9d3b-98d3df90cf33.nfo)` 的根因：Emby 每 6 小时定时刷新元数据时先以 `Guid.NewGuid()`（标准 `8-4-4-4-12` 十六进制 UUID）在同目录写出与 `poster.jpg` / `tvshow.nfo` 完全同字节大小的临时文件再覆盖重命名，遇云盘瞬态并发锁竞争时遗留孤儿 UUID 文件。
    - 升级 `_SCRAPE_TEMP_FILE_RE` 精准匹配标准连字符 UUID 词干（兼容前导 `.`、`{...}` 及尾随 `.tmp/.temp/.bak`）搭配纯刮削扩展名（`nfo/xml/tmp/temp/bak` 及标准图片扩展名）；严格守护安全红线——UUID 命名的视频、字幕、压缩包、`.strm`、`.txt`、`.pdf`、`.bin` 及任意非 UUID 普通未知文件（如 `photo.jpg`、`unknown.bin`）100% 保持拦截保护；清源收尾时对 UUID 临时刮削文件原地直接销毁，**绝不迁入污染归档库**，同时继续将归档剧根缺失的标准公共刮削资产补齐到位后彻底移除空壳源剧根。
  - **打通归档预检剧根临时垃圾过滤、重复清理 `.tmp` 防误拦与单季清源失败提示去重（`app/api/archive.py`、`app/core/review_engine.py`）**：
    - 修复 `preview_archive` 检查源剧根未知附件时漏排 `is_ignorable_junk_or_scrape_temp` 导致预检误报“源剧根含未知附件”的不一致；加固 `season_already_deleted` 分支继续清理剧集外层的幂等放行；
    - `generate_review_clean_plan` 排除刮削器临时 `.tmp` 文件进入 `tmp_files`，避免残留 `poster.jpg.tmp` / `<uuid>.nfo.tmp` 被误判为“临时下载写入中”阻塞同集重复视频清理；
    - 新增 `_compact_single_clean_source_error` 剥离推荐批次单季清源失败回执外层的 `清源结果：0/1 季完成...` 套娃头与重复剧名，使真实待人工核实附件提示清晰直白。
  - **新增专项回归测试与方案文档升级**：新增 `tests/test_v2596_uuid_scrape_temp_cleanup.py` 并注册至 `tests/run_all_tests.py`；同步升级《MediaFlow待复核清理模块需求与交互方案》至 `v2.5.96`。

## v2.5.95（2026-12-01，已同步 GitHub）

- **源目录数与五模块剧集数实时对账、同名纯附件已归档源端统一纳管与无季剧根外壳自动发现**：
  - **打通 CloudDrive2 源目录数 ↔ 五模块作品季数全透明对账条（`app/schemas/task.py`、`app/services/gap_fill_tracker.py`、`app/services/task_service.py`、`app/api/tasks.py`、`frontend/index.html`）**：
    - 复盘现网「日本剧集」源目录共 `100` 个一级目录而五模块仅展示约 `33` 季的认知落差：新增 `compute_directory_reconciliation` 并在 `TaskSummary`（含旧任务只读懒回填 `_compute_missing_reconcile_map`）输出完整目录对账指标（`source_dir_count`、`discovered_show_dirs`、`active_source_dir_count`、`merged_extra_dir_count`、`multi_season_extra_count`、`terminal_dir_count`、`legacy_sidecar_dir_count`、`skipped_empty_dirs`、`review_merge_only_seasons`）；
    - 前端任务顶栏新增 `#taskDirectoryReconcileBar` 实时拆解源目录去向（当前待办源目录、同剧多目录合并差额、一剧多季差额、已结案终态目录、历史纯附件记录与纯空杂项目录），支持对存量纯附件记录一键触发 **「纳入待复核清理 (N 季)」**；「待复核清理」卡片副文案同步升级为 **`另待归并 M 组目录（含 K 季）`**。
  - **统一同名／异名纯附件已归档源端准入与无 `Season` 子目录剧根外壳发现（`app/core/inspector.py`、`app/api/tasks.py`）**：
    - 根治同名归档已齐且源端仅剩刮削附件的剧季此前被置为终态 `verified_complete` 从五模块静默隐藏导致 50+ 源目录空壳无法清理的缺陷：凡归档库已完整覆盖正片、本季已播毕且源季（`actual != season_path`）仅含标准刮削／临时垃圾文件，无论同名或异名一律置为 `already_archived` 归入「待复核清理」；离线「重新核算」（`/recalculate`）支持将历史 `verified_complete` 原地无感升级为 `already_archived`；
    - 升级 `_discover_shows` 与 `_inspect_single_show`：对非根目录下无 `Season N` 子目录且无视频、但携带 `[tmdbid=...]`、`(YYYY)` 或 `tvshow.nfo / season*.nfo / seasonXX-poster.*` 剧级标记的目录自动发现建档——归档库唯一单季已齐时关联虚拟源季置 `already_archived` + `source_root_followup=True`（如 TMDB `315209`《鲭鱼罐头，飞向宇宙》），待首播／缺集则按平铺目录精准归入「连载留源」或「缺集待补」（如 TMDB `334352`《小麦与黄油与复仇》），无任何标记的纯空目录计入 `skipped_empty_dirs`。
- **「批量冗余清理」防 115 / CD2 限流合并刷新与交互文案通俗化打磨**：
  - **批量清源公共父目录合并单次 `force_refresh=True` 与假删除单条回退（`app/core/source_cleanup_assets.py`、`app/api/archive.py`）**：
    - `_inspect_and_cleanup_source_show_dir` 优先直读 `show_path`、仅在 `NotFound` 时回退读父目录；`sync_missing_root_assets_and_clean_shell` 在未清理子目录时省去二次重复强读源剧根；
    - `_clean_source_redundant_impl` 与推荐批次执行新增 `defer_parent_refresh=True` 协同 `_verify_deferred_deleted_dirs_batch`：单剧删除期间跳过公共分类父目录及无写入 `archive_target` 的逐次重复强刷，整批删完后按去重父目录**仅执行 1 次 `force_refresh=True` 集中核验**（含 `0.5s → 1.0s` 一致性短退避；若个别目录删后仍可见，精准将该单条记录回退为 `already_archived` 防假删），50+ 季批量清源可减少超 `250` 次远程强读请求。
  - **清理与归并预览提示文案去术语化、去冗余（`frontend/index.html`）**：
    - 将晦涩的「先保护独有资产，再移入回收站」升级为直白易懂的 **「先补移缺失字幕/海报至归档库，再清理源目录」** 并补充大白话前置说明；移除多目录批量预览底部多余的「· 绝不生成『合并保留』目录」赘述，精简为 **「计划编号 xxx · 覆盖全部季度并自动清理空目录」**。
- **TMDB 尾部无日期占位空壳集双源自动收敛与多目录归并后即刻重算分流**：
  - **根治《律政节拍：逆转法庭 (2026) `[tmdbid=326139]`》S01 伪缺集 `[10, 11]` 与整季包口径冲突拒收（`app/core/inspector.py`、`app/core/directory_merge.py`、`app/api/tasks.py`）**：
    - 升级 `_merge_season_sources`：当 `douban_total < tmdb_total` 且超出豆瓣集数的争议尾集 `disputed_tail` 全部属于无播出日期占位集（`undated_episodes / undated_extra_ignored`）时，统一纳入 `tail_unverified` 并移除 `and consensus_missing` 限制，自动收敛有效总集数为豆瓣核实集数（如 `9` 集），本地集齐 `1..9` 直接判定 `archive_ready` 进入「齐全可归档」；
    - `execute_directory_merge` 在合并多目录分集（如 `[1, 2]` + `[3..9]`）后当场收敛无日期争议尾集并调用 `diagnose_season` 即刻重算 `missing_episodes` 与 `status`；离线 `_apply_in_place_recalculate` 同步收敛总数并将超界历史陈旧 `GapFillEpisode` 台账标记为 `superseded`。
- **新增专项回归测试与五模块方案文档全量升级**：新增 `tests/test_v2595_reconcile_batch_and_undated_tail.py`（注册至 `tests/run_all_tests.py`）并扩充 `test_inspection.py`、`test_v2560_source_root.py`、`test_frontend_logic.js`；全面更新优化五份模块《需求与交互方案》文档并统一重命名为 `-v2.5.95.md`。

## v2.5.94（2026-11-29，已同步 GitHub）

- **「待复核清理 ／ 齐全可归档」异名归档目录原地重命名对齐闭环，彻底根治跨季双目录分裂**：
  - **支持「确认并合并目录」同步将归档库唯一旧异名目录原地重命名为标准剧名（`app/core/directory_governance.py`、`app/core/directory_merge.py`、`frontend/index.html`）**：
    - 复盘现网《幸福伽菜子的快乐杀手生活 (2025) `[tmdbid=253797]`》S02：源端目录名为 TMDB 当前标准名「幸福伽菜子…」（S02），归档库已有目录为早期旧译名「幸福加奈子…」（含 S01）；此前「确认并合并目录」仅操作源端并改写数据库指针，未触碰归档库旧目录，导致归档库仍停留在旧名称且后续归档 S02 时会新建第二个剧集目录撕裂媒体库。
    - 候选推荐恢复优先对齐 **TMDB 官网当前标准名称**（`matches_tmdb_page=True`），并补齐 `build_directory_merge_plan` 对 `MetadataCache` 的元数据兜底读取；当选定目标与归档库唯一既有目录异名时，预览生成 `archive_dir_rename` 并在弹窗醒目展示 **「归档库异名目录同步原地改名（保留库内已有季）」**，执行时通过 `rename_dir_robust` 完成云盘原地重命名、父目录强读后验及 `DirectoryGroup` / `SeasonRecord` 路径同步。
  - **「齐全可归档」预检与执行新增同分类同 `[tmdbid]` 异名归档目录自动重命名防分裂门禁（`app/api/archive.py`、`frontend/index.html`）**：
    - 对已进入「齐全可归档」（或仅保存了目标指针）而归档库仍为唯一旧异名目录的剧季：预检自动识别并置为 **「异名目录对齐 · 整季移入／增量合并」**，明示将先原地重命名归档库旧目录再归档本季；执行时在 `mkdir` 前先原子重命名旧目录并强读核验通过，使新旧季度（如 S01 与 S02）100% 集中于同一标准目录下；若归档库已存在 `≥2` 个同 ID 目录歧义或未确认异名目录则严格拦截（标记「有意共存」除外）。
  - **新增专项回归测试与文档升级**：新增 `tests/test_v2594_alias_archive_rename_and_merge.py` 并注册至 `tests/run_all_tests.py`；同步升级《MediaFlow待复核清理模块需求与交互方案》与《MediaFlow齐全可归档模块需求与交互方案》至 `v2.5.94`。

## v2.5.93（2026-11-29，已同步 GitHub）

- **「缺集待补 · 核对入库」网络断连提示语义化、轮询瞬态自动重连与重启状态自愈**：
  - **统一前端网络断连诊断提示与轮询容错（`frontend/index.html`）**：
    - 针对本地服务离线或瞬态重连时浏览器抛出原生英文 `TypeError: Failed to fetch` 导致误以为业务报错的问题，在通用 `api()` 封装中精准识别底层连接异常（排除 `AbortError` 主动取消），统一转换为明确中文指引（`无法连接本地 MediaFlow 服务（请确认 127.0.0.1:8080 服务正在运行，或稍后重试）`）并透出 HTTP 状态码；
    - 升级 `reconcileCurrentTaskGapFill` 为 `pollReconcileGapFillStatus` 容错轮询器：对 `reconcile-gap-fill-status` 轮询期间出现的瞬态断连或 `502/503/504` 自动执行最多 6 次（`800ms` 退避）无感重连并实时提示连接恢复进度，避免单次 `500ms` 连接抖动直接中断核对；若遇 `404` 则明确提示服务已重启需重新触发。
  - **核对入库后台作业快照落盘与热重载目录隔离（`app/api/tasks.py`、`启动本地服务.bat`、`start.ps1`）**：
    - 为 `_RECONCILE_JOBS` 增加 `{MF_DATA_DIR}/reconcile_jobs/{job_id}.json` 原子持久化：核对完成后即便进程重载仍可无损读取结果；若服务在 `running` 期间重启，状态查询自动收敛为确定性失败提示而非丢失上下文；
    - 为本地开发启动脚本补齐 `--reload-dir app`，避免运行测试或修改文档触发 `uvicorn` 误重载断连。
  - **新增专项回归测试与方案升级**：新增 `tests/test_v2593_reconcile_resilience.py` 并注册至 `tests/run_all_tests.py`；同步核对完善并升级《MediaFlow缺集待补模块需求与交互方案》至 `v2.5.93`（重命名为 `MediaFlow缺集待补模块需求与交互方案-v2.5.93.md`）。

## v2.5.92（2026-11-29，已同步 GitHub）

- **「异常剧集 · 手动复核」快捷功能按钮立体化重构与单季「删除源端」闭环**：
  - **重构「先选择需要解决的问题」为高辨识度立体图标按钮矩阵（`frontend/index.html`）**：
    - 解决原手动复核弹窗内「重新核对资料与文件」「确认源已移删」「将本季暂不处理」仅使用细灰边框、无底色与图标而难以辨识可点击性的问题；
    - 升级为 `2×2` 响应式立体功能按钮组，统一配备左侧色彩语义图标徽章、渐变微底色、清晰色系描边、底部阴影（`shadow-sm`）、悬停微抬升（`hover:shadow-md hover:-translate-y-0.5`）、右侧微箭头与按压反馈，并内嵌一行精炼场景副标题，直观区分对账操作与物理写盘操作；同步美化折叠区「将本季暂不处理」按钮与详情弹窗下一步指引文案。
  - **新增手动复核「删除源端」按钮并打通异常剧集单季受控删源链路（`app/api/source_discard.py`、`frontend/index.html`）**：
    - 在手动复核操作区新增玫瑰红警示色 **「删除源端」** 按钮（`mcDeleteSourceBtn`），点击后先暂隐手动复核窗口并拉取本季完整文件快照预检；若在预检弹窗点「取消」则无缝退回原手动复核窗口（保留未提交表单草稿与异常逐项核对队列），确认执行删除后自动刷新任务并推进逐项核对队列下一项；
    - 后端扩展 `/api/archive/discard-source-season/preview` 与 `/api/archive/discard-source-season` 准入范围至 `anomaly`（含已暂不处理的异常项 `held`）并兼容 `Specials` 等独立季子目录识别，严格坚守全部物理安全护栏（受控源目录校验、100% 隔离归档成品库、禁止平铺整剧根误删、在途补缺与 MP 活跃下载拦截、预览快照防漂移校验、同剧无其他需保留季时一并清理剧集外层目录并强制刷新 CloudDrive2），且按来源模块精准区分「删除源端目录」与「放弃补缺并删除源端」文案及审计原因（`manual_review_deleted`）。
  - **新增专项回归测试与方案升级**：新增 `tests/test_v2592_manual_review_buttons_and_discard.py` 并注册至 `tests/run_all_tests.py`；同步升级《MediaFlow异常剧集模块需求与交互方案》至 `v2.5.92`（重命名为 `MediaFlow异常剧集模块需求与交互方案-v2.5.92.md`）。

## v2.5.91（2026-11-29，已同步 GitHub）

- **「待复核清理」剧集卡片差异高亮诊断重构、归档异名目录既有季度自动探测与僵尸目录组自动收敛**：
  - **重构「待确认归档目标」目录组卡片与确认弹窗（`frontend/index.html`）**：
    - 复盘现网《幸福伽菜子的快乐杀手生活 (2025) `[tmdbid=253797]`》S02 与《黑崎先生停不下来的专一之爱 (2026) `[tmdbid=308277]`》S01：此前目录名微差（如「伽菜」vs「加奈」）淹没在完整长路径中、归档库已存的 `Season 1` 未展示仅写 `(本季未归档)`、0 集残留壳源目录无标注，且 `invalidated_reason` 顶替了核心问题提示，导致无法直观判断冲突原因。
    - 四层直观呈现：① 标题栏新增明确的问题定性胶囊（`源端与归档库译名不同` / `源端多目录 · 含无正片残留壳` / `源端存在多个同剧目录` / `归档库存在多个同剧目录`）；② 新增琥珀色「问题定位 + 处理建议」诊断框，剥离年份与 `[tmdbid=...]` 后对异名目录执行**字符级差异高亮（`<mark>`）**，直观标出具体差异字词与归档库既有季度集数；③ 路径行右侧升级分色状态胶囊（`已存 S01 (6集) · S02 未归档`、`0集正片 · 疑似残留空壳`、`✓ TMDB 当前剧名`）；④ `invalidated_reason` 降级为次要辅助说明，不再覆盖核心业务诊断；确认弹窗在默认勾选「归档库现有异名目录」时如实说明防跨季拆散原因。
    - 下方「单季副本与冗余清理」卡片同步补充问题定性胶囊（`同集多版本待择优` / `归档已齐 · 待清源端` / `剧集外层残留待收尾`）及清晰外层收尾状态文案。
  - **补全归档异名目录既有季度探测、修复离线重算假失效并自动收敛已结案僵尸目录组（`app/core/directory_governance.py`、`app/core/inspector.py`、`app/api/tasks.py`、`app/services/source_presence.py`）**：
    - 新增 `probe_archive_entry_seasons` 并在初检及 `GET /api/tasks/{task_id}/directory-groups` 懒探测补全归档库同 ID 异名目录实际已存的季度与集号（无需重跑整库初检即可立即生效）；
    - 修复 `_rebuild_offline_directory_groups` 与无 `stable_id` 扫描通道丢失已知 `stable_id` 导致 `paths_signature` 变化误触发 `invalidated_reason` 的问题（真实目录替换产生不同非空 `stable_id` 仍严格失效），并保护选择按源端名称新建目标的确认不被下次同步误判失效；
    - 升级 `group_sources_absent`：当目录组关联源剧根名下全部剧季均已归档（`archived`）或彻底清源移除外层（`cleaned_redundant` 且非外层保留）时，自动隐藏已结案僵尸目录组（如 `TMDB 323005`）并同步收敛 `pending_directory_groups` 计数。
  - **新增专项回归测试与方案升级**：新增 `tests/test_v2591_dir_group_card_clarity.py` 与 `tests/test_frontend_logic.js` 契约断言；同步升级《MediaFlow待复核清理模块需求与交互方案》至 `v2.5.91`（重命名为 `MediaFlow待复核清理模块需求与交互方案-v2.5.94.md`）。

## v2.5.90（2026-11-28，已同步 GitHub）

- **「齐全可归档」整季包补缺跨库重叠集自动去重与增量归档闭环**：
  - **根治局部已归档剧季经整季包补齐后归档报“同名视频／同集异名冲突”死锁（`app/api/archive.py`、`frontend/index.html`）**：
    - 复盘现网《大追踪〜警视厅SSBC强行犯系〜 (2025) `[tmdbid=293433]`》S02（及同库《美妆搭档情人》S02、《若草物语》S01）：归档库早期已有 `S02E01–E02`，后续「缺集待补」按 `>3` 集整季包策略下载了完整 `S02E01–E09` 至源库，初检判定 `两库合计已齐，源端含增量集 [3..9]` 归入「齐全可归档」，但旧版增量合并将跨库重叠的 `S02E01`（同名同大小）与 `S02E02`（异名同标准版）一律视作冲突拦截，造成无法清理也无法归档的死胡同。
    - 新增 `_plan_cross_library_incremental_merge`：在 **100% 保护归档库既有正片不删不改** 的前提下，当源端携带目标库缺失的新增增量集（`src_new_eps` 非空）时，对目标库已完整覆盖的重叠集执行精准分流：
      1. **同名已入库视频**：校验源与目标字节大小均 `>0` 且完全一致时归入源端待去重清理（同名但大小不一致仍严格硬拦截）；
      2. **异名同集技术副本**：校验 `classify_content_unit` 的 `content_kind / edit_version / segment_part` 与目标集完全一致（标准正片技术副本）时归入源端待去重清理；若属 `DirectorCut` 等不同剪辑版本或跨集多集包仍保留冲突提示与强制双版共存能力；
      3. **伴生与标准刮削联动**：重叠集独有外挂字幕（`.srt / .ass`）自动迁入目标季保全；重叠集刮削图／NFO、已归档集历史孤儿刮削及目标已存在的同名标准公共刮削（`poster.jpg / season.nfo`）统一纳入源端待清理，消除源季残留刮削空壳。
  - **后验到位强门禁（零数据丢失红线）与前端预检透明化**：
    - `execute_archive` 必须先完成新增分集迁移并**强读目标季确认所有新增视频与重叠集正片 100% 在位**后，才允许删除源端重叠冗余文件并回收源季空壳；若目标读取异常或缺失任何计划视频，立即停止删源保留现场。
    - 预检弹窗明确标识 **「增量去重合并」**，摘要与展开清单同步展示计划迁入文件数与入库核验后自动去重清理明细。
  - **新增专项回归测试与方案升级**：新增 `tests/test_v2590_cross_library_overlap_archive.py` 并注册至 `tests/run_all_tests.py`；同步升级《MediaFlow齐全可归档模块需求与交互方案》至 `v2.5.90`（重命名为 `MediaFlow齐全可归档模块需求与交互方案-v2.5.94.md`）。

## v2.5.89（2026-11-28，已同步 GitHub）

- **「齐全可归档／待复核清理」源剧根矢量刮削资产（`logo.svg`）白名单对齐与归档外层待处理可恢复留痕**：
  - **根治含 `logo.svg` 等矢量／扩展刮削资产的剧集归档时误报 `源剧根存在未知附件：logo.svg`（`app/core/auxiliary_inventory.py`、`app/api/archive.py`）**：
    - 复盘现网《鲭鱼罐头，飞向宇宙 (2026) `[tmdbid=315209]`》S01：源剧根含刮削生成的 `logo.svg / poster.jpg / season01-poster.jpg / tvshow.nfo`，此前 `archive.py` 的 `KNOWN_PUBLIC_ASSET_EXTS` 已纳入 `.svg / .xml`，但 `auxiliary_inventory.py` 的 `is_standard_scrape_asset` 与 `is_disposable_legacy_aux_file` 漏掉 `.svg / .xml` 及 `characterart / keyart / theme` 等词干，导致双端白名单分裂并抛出 `剧根附件保全未完成：源剧根存在未知附件：logo.svg`，中断剧根缺失资产补齐与空壳回收。
    - 统一双端公共刮削资产白名单：`auxiliary_inventory.py` 扩展支持 `.svg / .xml / .avif / .bmp / .gif`、`characterart / keyart / theme / backdrop\d* / fanart\d* / tvshow.xml / series.xml / season(-specials|-all)-*` 及不含 `SxxEyy` 集号标记的剧级后缀图片（如 `tvshow-logo.svg`，严格排除 `S01E01-thumb.jpg` 等分集缩略图）；`archive.py` 的 `KNOWN_PUBLIC_ASSET_EXTS` 与 `_clean_source_redundant_impl` 同步对齐，确保缺失公共刮削资产自动补齐至归档剧根并彻底清理源端空壳。
  - **修复归档正片成功但源剧根存在真实未知附件或瞬态异常时记录进入盲区的问题（`app/api/archive.py`）**：
    - 此前 `execute_archive` 在 `_inspect_and_cleanup_source_show_dir` 返回 `cleanup_failed / retained_unknown_attachments` 时仅修改单次 HTTP 返回体为 `archived_pending_cleanup`，数据库仍写死终态 `status="archived"` 且未持久化 `source_root_cleanup`，导致弹窗关闭后该剧在所有模块中彻底消失，无法继续收尾。
    - 现自动持久化 `source_season_cleanup`（`verified: True`）与 `source_root_cleanup` 回执并将记录置为 `already_archived`，使其留在「待复核清理」展示「继续清理剧集外层」按钮，待人工核查未知附件后一键完成外层收尾。
  - **新增专项回归测试**：`tests/test_v2589_svg_and_shell_followup.py`（覆盖 `logo.svg` 等扩展刮削白名单与分集缩略图隔离、TMDB 315209 归档补齐 `logo.svg` 并清空源剧根、真实未知附件 `booklet.pdf` 归档后留存待复核清理并支持后续收尾）。

## v2.5.88（2026-11-28，已同步 GitHub）

- **「异常剧集」同季同源译名桥接、跨二级分类归档自动定位清源、卡片视觉减负与详情 TMDB 外链直达**：
  - **根治同季同源分集切换罗马音／英译名误报 `release_title_unverified` 及人工确认死锁（`app/core/identity_resolver.py`、`app/core/manual_confirmation.py`）**：
    - 复盘现网《够了，爸爸！ (2026) `[tmdbid=331304]`》S01：TMDB 官方已收录 8 集且播毕，源端 `E01–E02` 原名为罗马音 `moupapa`（匹配别名 `Mou Papa!`），`E03–E06` 切换为英译 `Thats.Enough.Dad`，均带一致前缀及 `friDay / MWeb` 同源签名，此前因两簇原名未直接命中同一字符串被误判为 `release_title_unverified` 并阻断缺集推导。
    - 升级 `extract_release_clues` 与 `analyze_season_release_signals`：补全 `friDay / KKTV / MyVideo / WeTV / iQIYI / B-Global` 等流媒体标签与发布组签名提取；对明确绑定有效 TMDB ID、无文件级异 ID 冲突、至少一簇匹配官方标题/别名、各簇集号严格互补零重叠且共享同一发布组或流媒体平台的连贯分集自动桥接免误报（精准识别缺 `E07–E08` 直入「缺集待补」，异源或同集重叠的真实混放仍严格拦截）。
    - 修复 `evaluate_confirmation_outcome` 将异源 `release_title_unverified` 与显式多 ID `mixed_works` 混同锁死的问题：用户勾选「当前作品与季号正确」后立即解除 `release_title_unverified` 阻塞。
  - **根治跨二级分类归档漏检、源端 NFO 残留清源自愈及 Emby 未定位物理文件误导文案（`app/core/inspector.py`、`app/api/archive.py`、`app/api/tasks.py`）**：
    - 复盘现网《人类标本 (2025) `[tmdbid=298203]`》S01：源端 `日本剧集/人类标本 [tmdbid=298203]/Season 1` 仅残留 `.nfo` 附件（0 视频），因 TMDB 译名更新为《人体标本》且归类至 `欧美剧集`，实际全 5 集正片已归档在 `nas.finish/电视剧/欧美剧集/人体标本 [tmdbid=298203]/Season 1`；此前仅检索 `日本剧集` 导致漏检并依赖 Emby 索引输出“无需补缺”误导结论。
    - `_find_archive_season` 与 `_clean_source_redundant_impl` 新增同一受控媒体大类（如 `nas.finish/电视剧/*`）跨二级分类显式 `[tmdbid=ID]` 唯一定位与清源自愈：初检自动定位真实归档季并判为 `already_archived` 归入「待复核清理」（跨分类归档不混入源分类多目录组，零阻塞支持一键清源回收源端残留季与剧根外壳）。
    - 当 CD2 源端与全归档库均未定位到物理视频、仅 Emby 索引返回集号时，保持 `archive_check` 安全待核实并彻底移除“无需补缺”表述，如实提示物理正片未定位及 Emby 索引滞后重核指引。
  - **五模块剧集卡片去冗余减负、详情弹窗精准诊断与 TMDB 官方外链直达（`frontend/index.html`）**：
    - 移除五模块剧集列表卡片上默认重复渲染的 `归档目标：...` 行及尾部重复 `→ 归档路径`，卡片仅保留源端路径与核心结论，完整归档目标收拢至「查看详情」与归档预检弹窗。
    - 「查看详情」（及「手动复核」「整理修复详情」）直接提供可点击的 **`TMDB {ID} · 查看剧集`** 与 **`查看 S{XX} 季页`** 外链；详情首屏直接展示具体发行名冲突说明（不再笼统写“作品或季号归属尚未核实”），并在 TMDB 季集资料已核实时明确标注豆瓣渠道未命中不影响已生效的 TMDB 数据。
  - **新增专项回归测试与文档升级**：新增 `tests/test_v2588_anomaly_and_cross_archive.py`；全面重构并升级《MediaFlow异常剧集模块需求与交互方案》至 `v2.5.88`（重命名为 `MediaFlow异常剧集模块需求与交互方案-v2.5.88.md`）。

## v2.5.87（2026-11-28，已同步 GitHub）

- **「待复核清理」同 ID 异名归档目录清源自愈对齐与非隐藏刮削临时文件（`poster.cpt54r`）/ 0 字节残图自动回收**：
  - **根治同 ID 异名归档目录确认后清源报 `not found` 受阻（`app/core/directory_governance.py`、`app/core/directory_merge.py`、`app/api/archive.py`）**：
    - 复盘现网《换座位后，坐在我后面的男生好像喜欢我 (2026) `[tmdbid=323005]`》S01：归档库已存在完整 8 集的别名目录 `换座位后，后面的男生好像喜欢我 (2026) [tmdbid=323005]`，但此前 `build_directory_group_target_options` 将未创建的 `matches_tmdb_page=True` 源端同名目录排在 `exists_in_archive=True` 既有归档目录之前，导致批量/默认确认将 `already_archived` 记录的 `archive_target_path` 覆盖为不存在的归档路径，清源时触发 `gRPC [5] not found`。
    - 三层闭环修复：① 候选排序优先推荐 `exists_in_archive=True` 的既有归档目录，避免在 `nas.finish` 人为撕裂出第二个目录；② `confirm_directory_group` 与 `execute_directory_merge` 对 `already_archived` 记录在目标尚未创建时保留 `dual_archive_info.primary_path` 真实归档季路径；③ `_clean_source_redundant_impl` 遇到预期同名归档路径不存在时，在同一受控归档分类下按显式 `[tmdbid=ID]` 与季号严格核查——若存在**唯一**真实归档季目录则自动自愈对齐并继续完整集数覆盖核验（0 个或多个候选仍严格拒止）。
  - **根治源剧根刮削器非隐藏原子写临时文件（如 `poster.cpt54r`）与 0 字节损坏刮削图阻塞外层收尾（`app/core/auxiliary_inventory.py`、`app/core/source_cleanup_assets.py`、`app/api/archive.py`）**：
    - 复盘现网《绑架游戏 (2024) `[tmdbid=250446]`》S01：本季删除后源剧根残留刮削器原子写中断产生的 `poster.cpt54r` 及 `0B` 损坏 `backdrop.jpg`，此前被 `_inspect_and_cleanup_source_show_dir` 误判为“未知附件”留源卡单。
    - 升级 `is_ignorable_junk_or_scrape_temp` 精准识别标准刮削词干 + 含数字随机串/`.tmp`/`.bak` 的原子写残留文件（如 `poster.cpt54r`、`fanart.a8k2p9`、`tvshow.nfo.tmp`，严格排除媒体、字幕、压缩包及非刮削词干如 `unknown.bin`），并在 `_inspect_and_cleanup_source_show_dir` 与 `_clean_source_redundant_impl` 放行原地清理；同时 `sync_missing_root_assets_and_clean_shell` 拦截 `0` 字节损坏刮削图迁入归档库，直接随源端销毁。
  - **新增专项回归测试**：`tests/test_v2587_alias_archive_and_scrape_temp.py`（覆盖 TMDB 323005 候选优先级与清源唯一别名目录自愈及多目录歧义拒止、TMDB 250446 `poster.cpt54r` 与 `0B` 刮削图自动收尾及未知二进制防误杀）；同步升级《MediaFlow待复核清理模块需求与交互方案》至 `v2.5.87`（重命名为 `MediaFlow待复核清理模块需求与交互方案-v2.5.94.md`）。

## v2.5.86（2026-11-28，已同步 GitHub）

- **「缺集待补」主动放弃删源：无其他需保留季时一并清理剧集目录并强制刷新 CloudDrive2**：
  - **修复单季／批量放弃删源后残留空置剧集外壳目录的问题（`app/api/source_discard.py`、`frontend/index.html`）**：
    - 根治 `source_discard.py` 此前硬编码 `will_delete_show_dir=False` 导致删除唯一季（如《南方公园 (1997) [tmdbid=2190]》S27）后，源目录仍残留仅含 `poster.jpg / backdrop.jpg / season27-poster.jpg / tvshow.nfo` 刮削文件的剧集外层目录的缺陷。
    - 新增双端安全判定 `_evaluate_show_dir_deletion`（复用 `auxiliary_inventory.is_ignorable_junk_or_scrape_temp`）：当数据库中该 `show_path` 已无其他有效剧季记录，且物理网盘 `show_path` 内除待删季外**零子目录、零视频／STRM 文件**（仅含刮削海报／NFO／字幕或隐藏临时垃圾）时，预览自动置 `will_delete_show_dir=True`、明示拟删整剧路径与伴生文件，并在执行前校验剧集根目录快照防漂移。
    - 执行删除本季后（含批量删源删完同剧最后一季的场景），自动一并删除该剧集目录，支持 115 / CloudDrive2 删后短退避核验（`0.4s → 0.8s → 1.5s`），并对剧集父目录及任务初检目录同步执行 `force_refresh=True` 强制刷新。
  - **新增专项回归测试**：`tests/test_v2586_discard_show_dir.py`（覆盖《南方公园》S27 单季连删剧根与双目录刷新、存在他季／视频严格保留剧根、预览后剧根新增季度防漂移拦截、多季批量全放弃后尾季自动回收剧根）；同步升级《MediaFlow缺集待补模块需求与交互方案》至 `v2.5.86`。

## v2.5.85（2026-11-28，已同步 GitHub）

- **全链路彻底废除生成「合并保留」目录，并支持历史遗留「合并保留」安全检测与一键原地清理**：
  - **问题根因与三大衍生隐患彻底根治**：
    - 旧版在同 TMDB 多目录归并（M09）或归档清源（v2.5.59–60）遇到同名刮削资产（`tvshow.nfo`、`poster.jpg`、`season.nfo`）或未纳入白名单的刮削图（`backdrop.jpg`、`season04-poster.jpg`）时，会新建 `{剧根或季}/合并保留/{旧剧名}` 甚至迁入归档库 `nas.finish/.../合并保留/清源-xxx`。
    - 现网取证证实该目录存在严重副作用：① Emby / Jellyfin 会将剧根下的 `合并保留` 误识别为独立季度并主动写入 `合并保留/season.nfo` 污染媒体库；② 刮削器残留的隐藏原子写临时文件（如 `.tvshow.nfo.6TlXQz`）因非标准扩展名触发旧版“待核对文件”拦截导致清源永久死锁；③ 将源端冗余刮削垃圾扩散进纯净归档库。
  - **识别底座补全标准刮削资产与临时文件分类（`app/core/auxiliary_inventory.py`）**：
    - 新增 `is_ignorable_junk_or_scrape_temp`（识别 `.DS_Store / Thumbs.db / desktop.ini / ._*` 及 `.tvshow.nfo.6TlXQz` 等隐藏刮削原子写临时文件）、`is_standard_scrape_asset`（覆盖 `tvshow.nfo / season*.nfo / poster / backdrop / fanart / banner / clearlogo / logo / clearart / landscape / thumb / folder / disc / seasonXX-poster` 等）与 `is_disposable_legacy_aux_file`。
  - **多目录归并、常规归档与源端收尾 100% 零新建「合并保留」（`app/core/directory_merge.py`、`app/core/source_cleanup_assets.py`、`app/api/archive.py`）**：
    - 多目录归并：目标缺失的标准刮削文件直接补齐至目标剧根／季目录；目标已存在同名的冗余刮削文件纳入 `redundant_scrape_to_clean`（经指纹复核后原地清理，绝不覆盖目标已有资产）；隐藏临时垃圾纳入 `junk_files_to_clean`；同名异内容视频或 `Season 0` 特辑改为在同季／`Season 0` 内附加扁平防撞后缀 `{stem} [源-{tag}]{ext}`，不再创建任何子目录；未知非刮削文件直接标记冲突交人工确认。
    - 常规归档与清源收尾：归档执行前置步骤 `7.0` 自动强读核验并原地清理源季遗留 `合并保留`，杜绝随整季搬入归档库；源端清源与剧集外层收尾升级为 `clean_legacy_auxiliary_folder` 与 `sync_missing_root_assets_and_clean_shell`（仅补齐归档剧根缺失的公共刮削文件，冗余刮削与遗留 `合并保留` 原地自底向上销毁，并保留旧版历史回执只读后验兼容）。
  - **「批量冗余清理」自动发现并一键清理存量遗留「合并保留」（`app/api/archive.py`、`frontend/index.html`）**：
    - `POST /api/archive/recommended-plan` 在 `mode="redundant_clean"`（及 `"all"`）下并发扫描全任务活跃剧根与季目录中的历史遗留 `合并保留`：纯刮削／临时垃圾目录纳入 `legacy_hebing_items`（前端弹窗独立展示「遗留『合并保留』清理 (N 处)」统计卡片与执行进度），内含视频／字幕／未知文件的异常目录自动拦入「预览暂未纳入」保护。
  - **新增专项回归测试并升级历史套件**：新增 `tests/test_v2585_eliminate_hebing_baoliu.py`（覆盖 TMDB 127635 零合并保留归并、批量扫描清理存量 `合并保留` 与异常视频拦截、清源零污染归档库），同步升级 `test_v2539_directory_merge.py`、`test_v2559_source_cleanup.py` 与 `test_v2560_source_root.py`。

## v2.5.84（2026-11-28，已同步 GitHub）

- **「齐全可归档」分类准入统一、受阻精准模块导航与「人工复核无误 · 强制归档」安全闭环**：
  - **修复「齐全可归档」条目单季归档报 `review_needed` 受阻（`app/api/archive.py`）**：
    - 根治五模块分类器（`season_classifier.py` 中 `supplemental_coverage_preserved` / 多版本保留）已将完结且主集数齐全、含附随扩展集的剧季（如《奇迹少女 (2015) [tmdbid=65334]》S06 官方 26 集已播毕、本地 1~27 集完整无重复）归入「齐全可归档（`archive`）」，而 `/api/archive/preview` 与 `/api/archive/execute` 仅放行原始状态 `archive_ready / period_ready` 导致自相矛盾的问题；现统一认可权威分类 `work_cat == "archive"`，并在预检摘要中显式提示附随扩展集一并迁入。
  - **修复受阻弹窗盲目提示「前往异常剧集确认目标」却找不到该剧的问题（`app/api/archive.py`、`frontend/index.html`）**：
    - 新增 `_resolve_blocked_next_step` 并随预检项返回真实 `current_category`：位于「待复核清理」的条目精准导向「待复核清理」，位于「缺集待补」导向「缺集待补」，已在当前模块（如「齐全可归档」）的条目直接提供「查看本季详情与依据」，彻底杜绝跨模块空跳。
  - **新增「人工复核无误 · 强制归档」预检与执行通道（`app/api/archive.py`、`frontend/index.html`）**：
    - 后端 `/api/archive/preview` 与 `/api/archive/execute` 支持 `force_archive: bool = False`（及 `plan_id` 快照自动继承）：经用户人工核对无误后，可放行软性状态门禁（`review_needed / unknown / period_review / archive_check / identity_review / download_needed` 等）、分段编号核对、未确认多目录组及同集异名多剪辑版增量共存，并在 `OperationLog` 与 `status_detail` 完整记录强制归档审计标记。
    - **物理安全硬红线绝不妥协**：即使启用 `force_archive=True`，对目标库同名视频冲突（防覆盖）、目标多候选季/特别篇目录歧义、受控源/目标根路径越界、平铺剧根未隔离子目录、无有效视频空目录及预检后文件漂移仍执行 100% 零写入硬拦截。
    - 前端在「归档预检弹窗（受阻卡片与底部操作栏）」、「本季详情弹窗」、「手动复核弹窗」与「待复核清理卡片」四处提供「已复核无误 · 强制归档」入口（连载留源卡片与详情严格保持只读纯净），强制执行前必经只读搬移清单二次确认。
  - **新增专项回归测试**：`tests/test_v2584_archive_alignment_and_force.py`（覆盖《奇迹少女》S06 真实场景复现、三模块受阻精准导航、强制归档双端落盘审计与四大物理安全硬红线拦截）。

## v2.5.83（2026-11-27，已同步 GitHub）

- **多目录全季智能合并、纯空壳旧目录自动回收与「待复核清理」双批量按钮拆分**：
  - **彻底根治非 S01 / 多季单条合并报错“旧目录仍有内容，未完成空目录收尾”（`app/api/tasks.py`、`frontend/index.html`）**：
    - 单条多目录合并接口 `merge-preview` / `merge-execute` 支持 `all_seasons`、`season_numbers` 与 `smart_collision`（前端弹窗显式启用 `all_seasons: true, smart_collision: true`，并保留显式传单季 `season_number` 的 M10 兼容性），彻底消除前端默认 `season_number=1` 导致 S04/S05 等多季剧旧目录被误判漏季卡死的缺陷。
    - 杜绝无动作“空计划”误放行：若合并计划 0 移动、0 清理、0 保留且非 `align_only`，预览阶段直接置 `can_execute=False` 并精准列明阻断项。
  - **空壳目录、Season 0 特辑、嵌套空子目录与系统垃圾全自动安全收尾（`app/core/directory_merge.py`）**：
    - 新增递归只读空壳盘点 `inspect_empty_subtree`，自动识别仅含空子目录或操作系统隐藏垃圾（`.DS_Store` / `Thumbs.db` / `desktop.ini`）的纯空壳目录（标记 `is_empty_shell_cleanup=True`），自底向上安全回收，并自动将已销毁空壳名下残留的假缺集 `SeasonRecord` 统一收敛为 `source_absent`。
    - `all_seasons=True` 同步纳入 `Season 0` / `Season 00` / `Specials`（为空直接回收，含特辑文件则安全迁入目标 `Season 0` 或同名防覆盖 `合并保留` 子目录）。
    - 新增 `delete_dir_robust_detailed`：对 115 / CloudDrive2 刚删子目录后父目录缓存短时延迟执行短退避重读（最多 3 次），彻底消除一致性延迟误报；若确有真实残留，报错精准列出具体残留文件名/子目录名。
  - **「待复核清理」执行推荐处理拆分为独立双按钮（`app/api/archive.py`、`frontend/index.html`）**：
    - `POST /api/archive/recommended-plan` 新增 `mode` 参数（`merge_directory` / `redundant_clean` / `all`），按模式严格隔离扫描与范围统计，避免多目录处理与副本/源端清理互相串扰并减少无效云盘 I/O。
    - 前端待复核工具栏拆分为 **「批量处理多目录问题」**（含待确认组角标与纯空壳回收标识）与 **「批量冗余清理」** 两个独立入口，弹窗标题、汇总看板与确认动作随模式动态适配。
  - **新增专项回归测试**：`tests/test_v2583_merge_empty_shell_and_batch_split.py`（覆盖 TMDB 127635 空壳复现、空计划拦截、Season 0/垃圾文件收尾、115/CD2 退避重试与双模式严格隔离）。

## v2.5.82（2026-11-25，已同步 GitHub）

- **跨模块选种与媒体身份校验统一收口至「缺集待补」单一事实底座（消除剧集/电影双轨漂移与重复逻辑）**：
  - **统一 MoviePilot 下载载荷前置契约（`app/clients/moviepilot.py`）**：抽离模块级纯函数 `has_valid_media_info`、`has_valid_torrent_info` 与 `is_valid_download_payload`，使 `MoviePilotClient.submit_download` 与订阅治理缓存校验 `_has_valid_download_payloads` 严格共用同一套非空识别守卫，彻底消除两处手写判断分叉。
  - **电影与剧集选种、身份核验及别名回填收敛至 `download_service.py`**：
    - 抽离共用纯函数 `extract_media_info_aliases`、`fetch_mp_media_context`、`ensure_candidate_media_info`、`extract_candidate_year`、`candidate_title_matches_aliases`、`_precheck_candidate_site_and_seeders`、`verify_candidate_media_identity` 与 `select_best_movie_candidate`（保留 `subscription_governance_service._select_best_movie_candidate` 兼容别名）。
    - `_evaluate_raw_candidates`、`select_best_movie_candidate` 与 `execute_gap_fill_download` 全面共用站点白名单过滤、最低做种门槛、精确边界片名匹配、同片异年防护及提交前 `MediaInfo` 自动回填。
  - **修复订阅治理 TV 分支关键词回退盲区（`subscription_governance_service.py`）**：
    - 新增统一 `_search_subscription_resources_with_fallback`，让剧集与电影共用「TMDB 精确检索 → 拉取 MP 官方别名/年份 → 关键词回退重搜」流水线；
    - 修复剧集分支关键词回退后仍硬编码 `keyword_fallback=False` 的隐患，剧集在关键词回退下现已同步强制执行「严格别名边界 + 非早期翻拍年份冲突（兼容跨年续季）」拦截及 `MediaInfo` 自动回填核验。
  - **版本与多端文档全景校准**：全量同步 `README.md` 与 `VERSIONING.md`（补齐 `v2.5.79` 至 `v2.5.82` 里程碑，保持 `mediaflow`、`media-tools` 根目录及 `mediaflow-win` / `mediaflow-docker` 双版本完全一致）。

## v2.5.81（2026-11-25，本地实现，已同步本地 media-tools）

- **电影「往年老片死种」批量补缺推送全报 MoviePilot HTTP 500 与同名异片误命中彻底根治**：
  - **拦截未识别同名异片与强制「精确年份 + 片名别名」双核验**（`subscription_governance_service.py`）：
    - 修复 `_audit_single_subscription_item` 电影分支在 `/api/v1/search/media/tmdb:{tid}` 无结果后，回退至 `/api/v1/search/title`（MoviePilot 原生未识别接口，返回 `media_info={}`）时，`_select_best_movie_candidate` 因 `cand_tid` 为空直接跳过 TMDB ID 校验的严重漏洞（此前将《大闹天宫 (2021)》误配为 1961 版《大闹天宫》、将《害群之马 (1968)》误配为 1996 版 *Black Sheep*、将《逃亡者 (2023)》误配为 2026 版 *The Runner*）。
    - 回退关键词搜索现在强制先拉取 `mp.get_media_info(tid, type_name="电影")` 获取官方片名/英文原名/别名及上映年份，要求候选必须通过**精确 4 位年份 + 严格片名边界匹配**，并强制回填完整 `MediaInfo`；未能取得有效 `media_info` 的候选一律标记为 `no_resource` 拦截推送。
  - **MoviePilot 下载提交前置守卫与真实错误透出**（`app/clients/moviepilot.py`）：
    - `submit_download` 提交前校验 `media_info` 与 `torrent_info` 非空关键字段，杜绝发送 `"media_in": {}` 触发 MoviePilot `/api/v1/download/` `500 Internal Server Error`。
    - 新增 `_raise_for_status_with_detail`，提取 MoviePilot HTTP 4xx/5xx 响应体中的真实 `detail` / `message`，去除无意义的 `developer.mozilla.org` 样板尾巴。
  - **修复实时重搜重试忽略站点规则的静默参数错位 Bug**：修正 `execute_batch_subscription_gap_fill` 中 `resolve_category_gap_fill_sites(db, cat_key, mp=mp)` 传参顺序错误（原写法触发 `TypeError` 并被静默吞掉，导致失败重搜无视用户配置的补缺站点、擅自跨站搜到「馒头」「彩虹岛」），统一改为 `resolve_category_gap_fill_sites(db, mp, cat_key)`。
  - **历史脏缓存自愈**：`load_resource_audit_cache` 自动扫描并作废此前缓存中 `media_info={}` 的虚假可下载电影条目，消除刷新与推送之间的缓存错位。

## v2.5.80（2026-11-25，本地实现，已同步本地 media-tools）

- **豆瓣通道配置体验全面升级：自定义剧名实测、极速重探（~1.5s）、通俗化三通道体检与 MP 探活去误判**：
  - **「仅测试当前输入」支持手动输入影视剧名称实测**：豆瓣弹窗底部常驻「测试剧名（可选）」输入框与一键示例标签（`泰坦S9` / `狂飙` / `三体`，支持回车直接测）；`POST /api/system/douban/test` 与 `douban_gateway.test_channels()` 支持并发对 MoviePilot、Cloudflare 反代、Cookie 直连三通道按指定剧名做真实搜剧，反代侧额外自动补查首条匹配剧集的总集数（如 `少年泰坦出击 第九季 (2025) · 52集`）。
  - **「强制重探状态」提速 5–8 倍（从 10–15s 降至 ~1.5s）**：
    - `GET /api/system/health` 新增 `scope=douban` 专项重探模式（跳过 CD2 与 TMDB 串行重复探测，全量健康检查亦改为 `asyncio.gather` 并发）；
    - `douban_gateway.check_health(force=True)` 与 `test_channels()` 改为三通道全并发探测；
    - CF 反代默认连通性探测由串行 `/probe`（4s+）改为单跳轻量 `/rexxar/tv/25853071`（~1s，异常时自动回退 `/probe`）。
  - **修复 MoviePilot 豆瓣主通道单关键词误判离线**：实测发现 MP 对历史高频词「庆余年」命中空缓存（155ms 返回 `[]`）但对「三体」「狂飙」「繁花」及详情接口均正常可用；默认探活升级为多词探测（「三体」→「庆余年」→详情核验），不再因单关键词空返将整个 MP 主通道误报为“被 004 拦截”。
  - **结果展示全面通俗化**：强制重探与草稿实测统一输出「正常 / 未配置 / 未命中」三通道清晰列表、命中剧名/集数示例、秒级耗时与底部一句大白话总结结论（消除“冷却剩余 XXs 自动回切”等晦涩术语）。

## v2.5.79（2026-11-24，本地实现，已同步本地 media-tools）

- **豆瓣多源元数据核验与备选链路一揽子彻底治理**：
  - **跨年开播（±1 年）首播年份容差与翻拍安全拦截（`inspector.py`）**：
    - 引入 `_years_compatible(db_year, ref_year, allow_adjacent=(sn >= 2))`：允许海外欧美剧、日漫等续季跨年开播/提前点映产生的 ±1 年首播年份差距（如 TMDB S09 首集于 `2024` 年底播出，豆瓣标 `2025` 年上映），彻底修复《少年泰坦出击 第九季》（`37283814`）此前虽被命中却因 `2024 != 2025` 被误判“未取得可匹配的季号、年份或连续集数资料”而拒绝采纳的核心硬伤。
    - 保留对 ≥2 年大跨度年份差距（如 1994 与 2019 年同名翻拍剧）的刚性拦截，杜绝跨时代同名作品串台混淆。
    - 精细化拒绝诊断原因：明确区分并展示“条目年份 (xxxx) 与目标季年份差距过大”、“候选为第 X 季，与当前待核验季不符”、“候选是电影，未采纳”等精准语义。
  - **候选精准分层预筛（`_candidate_tier`）与降噪压减**：
    - 在初检阶段对豆瓣候选列表执行分层打分（Tier 0: 系列名精确匹配且季号匹配；Tier 1: 精确系列名；Tier 2: 系列名前缀匹配；Tier 3: 其它），并在备选通道下仅优先抓取 Tier 0/1 候选；
    - 自动剔除明写其它无关季号、大电影/剧场版或同季无关节目（如“花儿与少年 第九季”、“少年爱迪生 第九季”、“少年厨艺大师 第九季”、“少年泰坦出击大战少年泰坦”），将单剧豆瓣详情 HTTP 请求从过去数十次骤降至最精准的 **1 次**，彻底消除无谓的详情风控与超时。
  - **解绑 `if mp_client:` 硬门禁**：
    - 初检引擎全面升级为 `_can_query_douban(mp_client)`（支持 `mp_client` 在线或已配置备选反代/Cookie 通道），确保在 MoviePilot 处于冷却或未配置时，备选通道能完整接管所有深度核对、季资料比对与 TMDB 自愈校准。
  - **CF 反代网关偶发抖动自动重试与 404 短路拦截（`douban_gateway.py`）**：
    - 增加 `_cf_get_with_retry`，对 CF 跨境 Anycast 握手偶发超时、连接重置或 502/503/504/52x 瞬态抖动自动重试 1 次；
    - 当 CF `/rexxar/tv/{id}` 返回 HTTP 404（确认非电视剧条目）时，立即短路返回空字典并记录明确原因，不再盲目穿透到本机 Cookie 通道引发无谓的 004 报错。
  - **CF 反代 Worker 探活并行加速（`cloudflare-douban-proxy/src/index.js`）**：
    - `/probe` 端点由原先串行逐个请求升级为 `Promise.all` 并发探活，针对 suggest/rexxar/frodo 分别设置精细超时（6s / 3.5s），将探活耗时由约 `4041ms` 大幅压缩至 `~1200ms`。
  - **本机 Cookie 直连通道 3 步平滑探活与友好诊断**：
    - `_probe_direct_cookie` 升级为 3 步探测（rexxar/tv → classic_search → subject_html），并在遭遇本机 IP 004/302 时给出“本机 IP 被豆瓣风控或 Cookie 过期（有 CF 反代在线时不影响使用）”的友好提示，消除歧义。
  - **全链路测试覆盖**：
    - Worker 单测 `worker.test.mjs` 8/8 通过；
    - 后端网关与核验测试 `test_douban_gateway.py`（10/10）及回归测试 `test_v2551_review_closure.py`、`test_v2552_recommended.py`（40/40）全部通过；
    - 真实浏览器 E2E 冒烟测试 `tests/e2e_browser_smoke.py` 100% 通过（零 JS 异常、零 5xx）。

## v2.5.78（2026-11-24，本地实现，已同步本地 media-tools）

- **初检执行期页面左右抖动（半像素栅格取整、双滚动条与遮罩背光波动）像素级根治**：
  - **消除奇数滚动条导致的 `.5px` 半像素居中抖动**：将全局 `::-webkit-scrollbar` 宽度从奇数 `5px` 改为偶数 `6px`，使偶数视口下所有 `mx-auto` 居中容器（顶栏、主布局、进度弹窗）严格落在整数像素坐标（如 `77.0px` / `493.0px` 而非 `77.5px` / `493.5px`），消除 `150%` 等分数缩放（DPR）下 GPU 合成层切换引发的 `1px` 左右取整跳动（实测截图帧稳定性从 `3/8` 提升至全缩放比 `1/8` 零像素差异）。
  - **消除 `body` 嵌套双滚动容器**：将 `html / body` 从 `overflow-x: hidden` 改为 `overflow-x: clip`，防止 CSS 规范将 `body` 隐式提升为第二个纵向滚动容器（`overflow-y: auto`）在页面高度临界时弹出第二条纵向滚动条挤压横向宽度；为侧边栏 `#taskMenuList` 补齐 `scrollbar-gutter: stable` 与 `overflow-x: hidden`。
  - **常驻合成层 `translate3d` 进度条 + 弹窗开启期背景冻结**：将三处进度条从 `scaleX(...)` 升级为 `will-change: transform` 常驻合成层的 `translate3d(offset%, 0, 0)`（消除每 `500ms` 临时提升/销毁合成层引发的边缘像素抖动及圆角挤压变形）；弹窗开启期间冻结遮罩背后的常驻看板与侧边栏进度更新并移除全屏 `backdrop-blur-sm` 重算（收起后台时即时同步最新进度），消除跨越 `x=67..2091` 的背景模糊光晕波动；计数胶囊改为按总位数等宽补零右对齐（`[01/44季]`）。

## v2.5.77（2026-11-24，本地实现，已同步 GitHub）

- **豆瓣备选通道升级为「全文检索 + Suggest 联想」双引擎召回，根治多季/新季漏搜与跨区 Cookie 静默空列表**：
  - **CF Workers 反代新增 `/search?q=...` 全文检索路由（`cloudflare-douban-proxy/src/index.js`）**：按优先级自动尝试 `m.douban.com/rexxar/api/v2/search/movie` → `rexxar/api/v2/search?type=movie` → `www.douban.com/j/search?cat=1002` → `m.douban.com/search/`，统一输出标准化候选数组（含 `id / title / sub_title / year / episode`），彻底解决仅靠下拉联想 `/j/subject_suggest` 搜不到多季/新季（如《少年泰坦出击 第九季》`37283814`）的根本瓶颈。
  - **消除「跨区国内 Cookie + 海外 CF IP」引发豆瓣静默返回空列表 `[]`**：`app/clients/douban_gateway.py` 访问 CF `/search`、`/suggest`、`/rexxar/tv/{id}` 时优先使用干净无登录态随机 `bid`，仅当匿名请求遭遇 `302/403` 时才附带 `X-Douban-Cookie` 重试；本机 Cookie 直连通道同步升级为优先 Rexxar 全文检索 → 经典 `j/search` → Suggest 联想。
  - **修正初检备选搜索过早短路缺陷**：`app/core/inspector.py` 仅在全部目标季号均已命中候选标题时才提前短路（修复旧版 `len(candidates) >= 6` 在第一词只搜出前几季时提前跳过「第九季」精准季词的问题），并放宽至前 6 个查询词。
  - **回归测试通过**：`cloudflare-douban-proxy/tests/worker.test.mjs`（`8/8`）、`tests/test_douban_gateway.py`（`7/7`）与 `tests/test_v2551_review_closure.py`（`21/21`）全部通过。

## v2.5.76（2026-11-24，本地实现，已同步 GitHub）

- **豆瓣 CF 反代 `HTTP 302 / 403` 防风控治理与检索降噪**：
  - **CF 反代全局平滑限流 + 进程内 TTL 缓存 + 302 短路退避**：在 `app/clients/douban_gateway.py` 为 Cloudflare Workers 反代增加全局 `1.1s` 节流锁、10 分钟查询/详情 TTL 缓存以及遇到 `HTTP 302 / 403` 后的 `20s` 自动退避窗口，彻底消除多协程并发轰炸同一 CF 边缘节点出口 IP 触发豆瓣安全重定向的问题。
  - **初检搜索顺序短路 + 消除无 Cookie 裸连 `403` 噪音**：`inspector.py` 在备选通道接管期间改用精简顺序查询与提前短路（命中即停、退避即停），停止在已配置备选网关时退回本机无 Cookie 裸连 `movie.douban.com`（消除必败的 `HTTP 403 error code: 004` 噪音）；`fetch_detail_fallback` 精简为 Rexxar 优先、跳过 CF 必 502 的 Frodo 与无 Cookie 必 302 的网页 `/subject`，并复用 `/suggest` 返回的集数与年份缓存兜底；`normalize_detail` 补全 Rexxar `aka` / `sub_title` 别名映射。
- **豆瓣配置弹窗交互反馈修复**：
  - 将三通道结果与提示区 `#doubanTestResultBox` 置顶至状态卡正下方（无需向下滚动即可第一眼看到），带明确色带（绿/蓝/黄/红）与时间戳。
  - 修复「强制重探状态」点击无反应：新增按钮旋转加载态（`重探中...`），重探结束始终输出明确结论（主通道在线 / 备选接管与冷却倒计时 / 失败诊断详情）且不再静默吞错。
  - 修复「保存并测试连通性」与「仅测试当前输入」无连通性结论提示：点击即时显示探测中状态，返回后置顶给出“配置已保存 · 连通性正常 / 未连通”总览及三通道逐项耗时、命中样本与原因明细。

## v2.5.75（2026-11-24，本地实现，已同步本地 media-tools）

- **初检执行期页面抖动（CLS）彻底治理**：
  - **主工作区实时监控看板（`#liveInspectionBanner`）零位移加固**：移除容器与进度条上的 `transition-all` 布局过渡动画；启用 `contain: layout style paint` 隔离内部重排；为状态栏、`#liveBannerCountText`（固定 `11ch` + `tabular-nums`）、`#liveBannerShowRow` 与 `#liveBannerCurrentShow`（补齐 `min-w-0 flex-1` 与固定行高 `1.25rem`）锁定盒模型尺寸，彻底根治中英文/数字目录名交替时行盒高度变化（1–3px）经 `transition-all` 放大引发下方 5 张分类卡片及剧集列表上下跳动的问题。
  - **居中进度弹窗（`#inspectProgressModal`）垂直防跳**：为 `#inspectProgressModal > div` 增加 `contain: layout style paint`；锁定 `#inspectProgressStep`（`1rem`）、`#inspectProgressShowBox`（`2.75rem`）、`#inspectProgressShow`（`1.25rem`）、`#inspectProgressCount`（`11ch` + `1.25rem`）及底部按钮栏最小高度，消除居中弹窗每 500ms 随剧名字符集切换上下抖动。
  - **侧边栏运行中任务卡（`#taskMenuList`）消除基线跳动**：将 `task-card-show-*` 从易受 `overflow: hidden` 基线偏移影响的 `inline-block` 改为 `block` 固定行高槽位，为 `task-card-pct-*` 锁定 `5.5ch` 等宽数字槽位，卡片启用 `contain: layout style paint`。
  - **进度条全面升级为 GPU 合成层 `transform: scaleX(...)`**：弹窗、主看板、侧边栏三处进度条统一改用 `.mf-progress-bar-fill`（`transform-origin: left center` + `scaleX` 合成层过渡，零主线程布局重排），并遵循 `@media (prefers-reduced-motion: reduce)`；启动新建任务时先 `await selectTask(task.id)` 且同步显示常驻看板，避免 500ms 首包到达或后台异步拉数导致背景页面骤降跳动。
  - **自动化回归测试**：`tests/test_frontend_logic.js` 新增防抖契约与 `scaleX` 运行期 VM 校验并通过。

## v2.5.74（2026-11-24，本地实现，已同步 GitHub）

- **豆瓣主备通道自动熔断切换与自动回切（`DoubanGateway`）**：
  - MoviePilot 豆瓣主通道异常或返回空结果时，自动触发冷却窗口并无缝切换至备选通道（优先 Cloudflare Workers 反代，其次本机 Cookie 直连）；冷却到期后静默探测 MP，一旦恢复立即自动切回 MP 主通道，全程无需重启。
  - `GET /api/system/health`（支持 `?force_refresh=true`）接入 `douban_gateway.check_health()`，返回 `online` / `fallback:cf_proxy` / `fallback:cookie` / `error` 及详细诊断；前端顶栏「豆瓣」状态灯新增青色 `豆瓣 (备选)` 态且可点击打开配置弹窗。
  - 初检引擎 `_fetch_seasons_via_douban` 与单季映射详情查询统一接入备选检索与详情回退；`normalize_detail` 兼容 Rexxar / Frodo 原生字段（`episodes_count`、`type="tv"`、`pubdate` 年份）。
- **原生支持 `Cookie-Editor` 一键导入与脱敏热存储**：
  - 新增 `app/core/douban_cookie.py`，自动识别 **Cookie-Editor JSON**、Netscape `cookies.txt`、HTTP Header String 与键值对；仅提取 `.douban.com` 域未过期字段、自动补全 11 位随机 `bid` 并严格脱敏存储于 `data/douban_gateway.json`（免重启热生效，API 响应永不回传明文 `dbcl2` 或 `proxy_token`）。
- **Cloudflare Workers 豆瓣只读元数据反代（`cloudflare-douban-proxy/`）**：
  - 独立提供可部署至自定义域名（如 `douban.ubaby.top`）的轻量只读反代 Worker：严格上游白名单（`/health`、`/probe`、`/suggest`、`/rexxar`、`/frodo`、`/subject` 零开放 SSRF）、SHA-256 + `timingSafeEqual` 恒定时间鉴权、流式透传与结构化 JSON 日志，配套 `tests/worker.test.mjs` 单元测试。

## v2.5.73（2026-11-24，本地实现，已同步本地 media-tools）

- **「待复核清理」目录组独立行卡片重构与彻底去重**：
  - 废除旧版把多组目录塞进嵌套大黄框+外层折叠箭头的展示形式，改为与下方剧季卡片视觉完全对齐的**独立平铺 `app-card` 行卡片**（左置图标槽、`border-l-4` 色条、标题与季号胶囊、直接行内展示全部源端/归档库物理路径与集数摘要、右置「集数对比」与「确认归档目标」按钮）。
  - 下方单季清理清单自动剔除纯目录归并项（混合项如同时含重复版本清理仍保留），顶部「待复核清理」统计拆分为无重叠的 `N 季清理 + 另待归并 M 组目录`，后端 `TaskSummary` 新增向后兼容字段 `review_clean_seasons`。
- **目录组覆盖矩阵逻辑纠偏**：
  - 修复 `build_group_coverage_matrix` 对多季目录组做笛卡尔积导致源端不存在季凭空生成 `0/N集` 假行的问题，且不再被归档库历史季膨胀。
  - 归档端未收录当前季时如实标注 `本季未归档`（有其他季时附 `已存 Sxx`）且缺号列显示 `—`，消除误标 `0/N集` 与全季缺号的误导；同步修正操作列错位文案为 `点击右侧「确认归档目标」`。
- **自动化测试补齐**：`tests/test_frontend_logic.js` 与 `tests/test_v2539_directory_merge.py` 新增独立行卡片渲染、纯归并去重、混合项保留、矩阵防假行、归档诚实展示及 `review_clean` 统计回归用例并全部通过。

## v2.5.72（2026-11-24，本地实现并同步 GitHub）

- **种子缓存 4 小时 TTL 防链接过期**：为 `downloadable` 站点种子缓存新增 4 小时有效期（`RESOURCE_DOWNLOADABLE_CACHE_TTL_SECONDS = 14400`），防止如天空（`hdsky.me`）等 PT 站点的短时效签名下载直链隔天失效后继续被复用。
- **推送失败自动实时重搜与换种**：批量补缺推送中若某作品的缓存种子全部提交失败，系统自动触发一次实时重搜（`_audit_single_subscription_item`），剔除已失败链接并自动切换至其他站点有效活种重试（重试成功后同步执行 MP 转移记录清理）；若重搜确认无可用资源则自动刷新缓存状态为 `no_resource`。
- **前后端站点报错透明透出**：后端日志与前端结果弹窗（`_formatGapFillPushAlert`）完整透出每部失败作品的站点标签与具体报错原因，不再仅提示汇总失败数；同步更新订阅治理需求文档至 `v2.5.72`。

## v2.5.71（2026-11-24，本地实现并同步 GitHub）

- **CD2 实盘状态纠偏与路径直出**：严格区分“已核验有实存”与“已核验 0 集”，实存为 `0` 集时统一展示灰色 **`CD2 未收录`**，消除 0 集挂绿色已收录徽章的误导；卡片与弹窗直出 `cd2_paths` 命中目录，自动标注 `源目录` / `归档库` 并支持点击一键复制，仅在归档库条目显式标注保护提示。
- **批量补缺诚实进度条**：统一取消虚高进度偏置，所有订阅治理批量动作从 `0%` 起算并严格按真实完成数更新进度百分比与提示文案。
- **剧集活跃队列双重防重与自动清 MP 转移记录**：新增 `_is_tv_season_in_active_downloads()` 在筛查与推送前双重拦截已在 MP 下载队列中的剧季；剧集批量补缺推送成功后自动清理 MP「媒体整理」中本季旧转移记录（仅删记录绝不删实体文件），防止 MP 跳过整理新下载剧集。

## v2.5.69（2026-11-24，本地实现并同步 GitHub）

- **订阅视图高性能交互重构**：主列表与批量弹窗改为首屏分批渲染 + `IntersectionObserver` 滚动增量追加、视口隔离与 `content-visibility: auto`、TMDB 缩略图降级 `w185` 懒加载、O(1) 分类桶预索引与 180ms IME 搜索防抖，彻底消除长列表 LongTask（标签首帧切换耗时从 `58~96ms` 降至 `8.7~30.3ms`）。
- **疑似短剧更名与剧集批量退订+删源**：按分类差异化收口「仅退订」与「退订+删源」入口，批量退订+删源支持自动回查 CD2 源季目录并彻底清理空目录、刷新缓存，同时绝对隔离归档成品库与媒体库。

## v2.5.68（2026-11-23，本地实现，已重启本地服务）

- **剧集与电影独立统一查询流水线**：`/api/moviepilot/subscriptions/query-unified` 接口与后台调度工作流全面支持 `media_type` 精准分流（`all` / `tv` / `movie`）；前端在电视剧视图点击「查询最新电视剧订阅」，在电影视图点击「查询最新电影订阅」；CD2 实盘扫描按 `scope` 增量合并，避免全盘重扫；阶段 3 站点搜寻引入 3 并发批次流水线，大幅消除长耗时。
- **严格 CD2 实盘唯一真相源（Strict CD2 Truth）**：彻底杜绝未核验 CD2 实盘时盲目退回 MoviePilot 内部集数统计或旧初检缓存的缺陷；未核验项严格标记为「CD2 未核验」，绝不因 MP 的 `total=completed` 误判为全季完结；修复 CD2 目录索引逻辑，仅当目录不含 `[tmdbid=...]` 时才建立纯标题兜底索引，杜绝跨作品误匹配；电影未发售状态严控入库判定。
- **退订彻底删源与剧集外层空目录自动收尾**：退订并删源时彻底清理源视频、字幕、NFO 元数据；若本剧已无其它季度或文件，自动深度收尾删除剧集外层空目录并触发 CD2 缓存刷新；退订成功后即时更新本地持久化快照，消除前端列表残留。
- **衍生花絮/特辑与复杂文件名解析防护**：`episode_parser.py` 增强独立花絮/特辑前缀（Clip/Extra/Vlog/Diary/先导片/纯享版/加更版等）识别，防止包含修饰词的剧名误判；CD2 季内扫描接入完整参数校验，精准过滤衍生内容。
- **自动化测试回归**：新增 `test_08` 至 `test_14` 专项用例，14 项订阅治理与实盘核验测试全部 100% 通过（`Ran 14 tests in 20.4s OK`）。

## v2.5.66（2026-11-22，本地实现并同步 GitHub）

- **「媒体整理智能修复」五层生产级闭环重构（严格落实《MediaFlow媒体整理智能修复需求与交互方案-v2.5.40.md》，覆盖 R01–R33）**：
  - **接管基线安全化与 0 基线彻底根治（R01 / R29 / R32）**：修复 `GET/PUT /transfer-repair/settings` 未传 `mp_client` 导致 `baseline_history_id = 0` 静默固化并每次拉满 250 条旧历史的致命缺陷；新增 `baseline_status`（`active` / `pending_confirm` / `reset_required`）、MP 实例地址连续性与 ID 回退检测、扫描页数截断告警及 `POST /api/moviepilot/transfer-repair/baseline/reset` 受控重设接口；按方案 A 清理此前误导入的 266 条历史脏数据并锚定至当前最新失败 ID。
  - **跨机远程存储实查与真实报错字段对齐（R11–R15 / R31）**：彻底废除 Windows 宿主机直接对 NAS/Docker `/video/downloads/...` 调用 `os.path.exists()` 导致 100% 误判 `source_missing` 跳过的缺陷，改为通过 MoviePilot 原生 `POST /api/v1/storage/list`（目录级内存缓存）实时核查源与目标文件真实存在性、大小、修改时间及同目录伴随字幕；修复 MP v2.15.6 原始报错字段 `errmsg` 漏读导致 100% 空报错与 `unknown` 分类的问题；保留 MP 已识别中文名不被英文文件名覆盖，同时对敏感 `FileItem` 字段（`url`/`pickcode`/`token`）强制脱敏。
  - **目标合格核验与破坏性副作用门禁（R11–R14）**：对同名失败记录实查目标实物与后续成功历史，体积完整且身份一致自动标记 `already_present_verified` / `superseded_by_success` 核实结案；对目标残缺（`<10MB` 或 `<50%` 源体积）或历史含 `dest_fileitem` 引用记录前置拦截进入 `conflict`，严禁触发 MP 隐式清理旧目标。
  - **MP v2.15.6 预览-执行-落地核验闭环与后台调度（R16–R27）**：修复 `get_manual_target_path({"fileitem": ...})` 与 `ManualTransferItem` 载荷契约（真实 `fileitem`、字符串型 `episode_detail`、显式 `from_history=false` 与 `reorganize=false`）；执行前强制运行 `preview=true` 并逐项校验内层 item 失败（R17）与源体积漂移（R18）；提交后先落幂等键并进入 `submitted → verifying`，经 MP 历史与 `storage/list` 确认目标视频真实落地后才转 `resolved/repaired`（杜绝假成功，R21）；在 `app/main.py` 挂载轻量后台调度循环，使自动发现、在途核验、退避重试与高确定性自动修复真正闭环运行；补齐 `/recheck`、`/preview`、`/verify` 接口并将“今日修复/今日结案”修正为自然日零点口径。
  - **前端交互透明化与分组聚合**：支持「按作品/季」「按故障根因」「按单文件」切换与本组/批量整理；顶栏展示真实 MP 版本、基线 ID/时间、快捷「开启/暂停自动修复」与「重设基线」按钮；扫描回执按「待处理 / 自动结案 / 源不存在跳过」拆分并展示跳过数角标；5 段式详情抽屉彻底替换硬编码文案，真实呈现原识别→新识别、存储核查、MP 预览差异与 5 阶段落地核验进度；新增 14 项高保真自动化测试（`tests/test_transfer_repair.py`）与全套前端契约回归测试 100% 通过。

## v2.5.65（2026-11-22，本地实现，已重启本地服务）

- **全流程实时进度可视化**：
  - **「查询最新订阅数据」三阶段全宽进度面板**：新增 `① 获取 MoviePilot 订阅 ➔ ② 扫描 CD2 实盘库存 ➔ ③ 搜寻断更站点补缺资源` 三步状态卡片与全宽实时进度条；修复 `build_cd2_subscription_inventory` 进度回调与 `raw_subs` 复用，实现分类扫描、剧季集数核验、电影视频核验与站点搜寻全过程逐项进度（`X/Y` 与百分比）实时跳动。
  - **所有批量操作实时进度条**：新增批量操作统一进度状态机与轮询接口（`GET /api/moviepilot/subscriptions/batch-action/status`）；在「批量一键取消订阅 / 批量取消订阅」弹窗（`#modalCleanProgressBox`）及「批量补缺下载 / 批量退订无源项」弹窗（`#subAuditProgressBox`）中均实时展示逐项处理进度（`已完成 X / Y · 百分比% · 当前正在处理：《作品名》 · 成功/失败计数`）。
  - **批量取消订阅性能优化**：消除 `batch_delete_subscriptions` 循环内重复调用 `mp.list_subscriptions()` 的 $N+1$ 性能瓶颈，改为单次拉取映射字典复用。

## v2.5.64（2026-11-22，本地实现，已重启本地服务）

- **订阅治理交互闭环重构**：进入「订阅清理 (剧集 / 电影)」视图时仅秒读本地持久化快照（`cached_only=True`），不再自动发起耗时远程请求；移除顶部与提示条中分散交叉的「同步 CD2 实盘」「批量补缺梳理」「智能清理助手」「先筛查站点」等重复按钮，收敛为唯一主按钮 **「查询最新订阅数据」**。
- **三阶段统一数据采集流水线**：点击「查询最新订阅数据」后，后台自动按「阶段 1/3 拉取 MoviePilot 订阅 ➔ 阶段 2/3 扫描 CD2 实盘库存 ➔ 阶段 3/3 搜寻断更剧集与老片死种的 PT 站点可补缺资源」一站式获取最全数据并实时持久化，支持复用已查站点缓存与中途随时停止保留已获数据。
- **按分类精准收口功能按钮**：
  - `🟢 全季完结` / `🟢 已入库完成(CD2)`：专属按钮 **「批量一键取消订阅」**
  - `🟡 部分已下·断更` / `🟠 往年老片死种`：卡片直接展示已搜出的站点资源详情，提供专属按钮 **「批量补缺下载」**（直接对已搜出的合格站点资源一键推送下载，无需二次筛查）与 **「批量取消订阅」**（默认勾选无合格源项，防误退订）
  - `⚫ 零进度死种`、`🟣 微短剧停滞`、`⚠️ 异常特征`：专属按钮 **「批量取消订阅」**
  - `🔵 活跃连载` / `🔵 待映预订保护`：只读自动保护锁

## v2.5.63（2026-11-22，本地实现，已重启本地服务）

- **影视剧订阅治理 CD2 实盘真相化**：新增独立异步 CD2 全盘实盘库存扫描服务（`subscription_cd2_index.py`），按 `[tmdbid=XXX]` 与标准化片名对齐源目录及归档目录并持久化快照至既有 `metadata_cache` 表；剧集实存集数与电影「已入库完成」均改以 CD2 实盘为准，单条核验升级为 `核验CD2`。
- **断更停滞精细分桶 + 联动补缺梳理**：剧集拆分为 `🟡 部分已下·断更` 与 `⚫ 零进度死种`；只读复用补缺选种规则引擎（`subscription_governance_service.py`），新增「🔍 批量补缺梳理」弹窗，支持剧集断更条目及电影「往年老片死种」异步并发查源、分流展示「可补缺队列（一键推送下载）」与「确认无源队列（一键批量退订）」。
- **虚标短剧四维识别升级**：借鉴开源社区 `PlayletCategory` 与 TMDB 规范，建立动画/纪录片/综艺/多季长剧强白名单，叠加显式声明、TMDB 单集时长（≤15 分钟）、S01 高集数题材词及 CD2 单集体积四层判定，消除对长篇国漫与多季综艺的误判。
- **低质/异常特征订阅识别与界面降噪**：移除冗余的「豆瓣推选」标签与满屏徽标，改为高亮展示少量 `👤 手动订阅`；新增剧集与电影通用的 `⚠️ 异常特征` 维度（无封面图、垃圾词条、小语种标题、GB2312 一级简体防误报的纯繁体字标题、无中文译名）。
- **零回归隔离验证**：本次改动严格收口在订阅治理域，不改动巡检、五模块归档、补缺核心与数据库表结构；新增 6 项专项测试（`test_v2563_subscription_governance.py`），相关后端 77 项及前端 6 套自动化脚本全部通过。

## v2.5.62（2026-11-21，本地实现，已重启本地服务）

- 缺集待补工具栏将「核对入库」移至「补缺站点设置」之前；新增异步启动与轮询进度接口（`/reconcile-gap-fill-start`、`/reconcile-gap-fill-status/{job_id}`）及前端实时进度条。
- 优化「核对入库」速度：并发查询 MoviePilot 队列与转移历史，批量预过滤在途剧季，并以 `asyncio.Semaphore(5)` 并发强读双库目录。
- 补缺推送下载后，立即通过剧名别名 + TMDB ID 清理 MoviePilot「媒体整理」中该剧集本季的全部转移记录（严格 `deletesrc=False, deletedest=False`，仅删记录不删文件），避免 MP 跳过整理新下载剧集。
- 将「核对源目录」按钮重命名为「确认源已移删」，补充明确悬停提示，并在「等待入库／回执」页增加防误触确认弹窗。

## v2.5.61（2026-11-21，本地实现，尚未部署）

- 异常主入口统一为手动复核，集中资料与文件重查、源目录对账、人工事实保存和可恢复的暂不处理；保护未保存草稿与请求互斥。
- 五模块支持外部删除对账；清源兼容本季已消失及源目录组缩减，既有保全事务仍须后验。缺集单季／批量删源支持不存在预览与执行前消失，重新出现仍须重预览。
- 新增 21 项专项，相关后端 167 项及前端 6 份脚本通过；五份方案同步为 v2.5.61。未重启、未改生产记录、未操作媒体、未提交／推送。详见 [交接](archive/handover/MediaFlow会话交接摘要-v2.5.61-2026-11-21.md)。

## v2.5.60（2026-11-20，本地实现，外层收尾运行验收待完成）

- 五份模块方案的文件名与标题同步为 v2.5.60，更新本地互链、README 及交接引用；历史修订内容保留。

- 修复季内清源成功但剧根「合并保留」目录留存的遗漏：已知纯附件外壳整体保全至归档独立位置，目标核验及源外层消失后才标记外层完成；其他季及视频继续留源。
- 持久化本季删除与剧根保全阶段，支持已删本季后的外层重试和回执中断恢复；重新出现的源季不能按旧回执删除。旧回执未收尾条目只读恢复待办，汇总与列表统一。
- 前端不再写死「源端残留目录已清除」，改用转义后的真实回执，卡片提供「继续清理剧集外层」，明确未完成原因。
- 新增 14 项后端用例，相关 146 项后端和 4 份前端脚本通过；实际条目的只读内存副本确认可恢复待办。未操作真实媒体、未重启、未改生产数据库、未提交／推送。详见 [交接](archive/handover/MediaFlow会话交接摘要-v2.5.60-2026-11-20.md)。

## v2.5.59（2026-11-20，本地实现，运行验收待完成）

- 修复识别允许纯附件「合并保留」目录、清源却一律拒绝子目录的路径不一致。归档已齐时，原单季／批量／推荐清源入口先保全附件，再核验并回收源季。
- 同名目录独立存放不覆盖；移动前持久化清单和去向，异常中断后继续核验，防止重试时遗漏附件。最终强读复核正片覆盖、附件到达和源季未变化。
- 源季删除同时要求明确成功回执和目录消失，未确认不计成功。清理规则仍 v2.5.54，媒体不因目录名称获得删除资格。
- 20 项新增专项、共 98 项后端隔离回归通过；五份方案及交接同步。未重启服务、未改生产数据库、未执行真实媒体操作或下载、未提交／同步 GitHub。详见 [本次交接](archive/handover/MediaFlow会话交接摘要-v2.5.59-2026-11-20.md)。

## v2.5.58（2026-11-20，本地实现，运行验收待完成）

- 「核对入库」自动衔接本季完整实物复核，复用实际初检和清理规则，更新新副本、内容版本、超号与归属证据；不再按旧重复列表把缺号清零的季直接归档。有效缺号到位与归档资格分别核算，不自动删媒体或重新推送。
- 复核未完成时在原等待入库／回执页展示原因，单季与同作品季多目录统一暂停归档、删源及补缺推送；读取失败、指纹变化、MP 队列未知不释放重推。明确的归档不存在与读取故障分别处理，做种不视为仍在下载。
- 支持复核失败后再核对、旧入库回执补做复核；映射存在时仍应用匹配的有效人工确认。正常清晰度混合可归档，已确认的独有剪辑／内容版本保全，纯附件目录不误拦。
- 五份方案沿用原文件名并新增最高优先级 v2.5.58 流程节，按模块明确职责、触发方式和未验收边界。没有后台 MP 回调或定时自动核对。
- 验证明细及运行边界见 [v2.5.58 交接](archive/handover/MediaFlow会话交接摘要-v2.5.58-2026-11-20.md)。未部署、未改生产数据库、未执行真实媒体操作或下载、未提交／同步 GitHub；既有修改保留。

## v2.5.57（2026-11-20，本地补丁，运行加载待确认）

- 修复“保存确认并更新结果”长时间无反馈：纯资料确认不读取云盘，61 文件模拟用例将重复目标目录准备从逐文件改为单批 1 次；保留逐文件禁止覆盖和执行后核验，失败后重新读取目标。
- 预览使用真实目录清单，统一前后端字段；物理修改需明确确认及执行前指纹复核，读取失败停止提交。显示阶段、文件进度和等待时间，单进程同条目保存互斥；区分保存回执与列表刷新失败。
- 有效人工确认优先于映射回退，修复“详情可归档、主分类仍异常”的矛盾；实际条目的只读内存副本重算后进入 archive。保存路径中身份键参数顺序一并修正。
- 本版纳入先前未发布的缺集摘要字号及初检进度布局补丁。清理规则仍 v2.5.54；首页和轻量版本接口继续使用同一 VERSION。
- 56 项后端隔离回归、5 份前端脚本通过。8080 套接字权限阻止运行访问，进程查询不可用；未重启或改生产数据库，未执行媒体操作或重推下载，未提交／同步 GitHub。真实耗时和视觉验收仍待完成。
- 五份 v2.5.56 方案保留文件名并新增 v2.5.57 优先修订节，需求、代码、部署、运行验证分开记录。详见 [v2.5.57 交接](archive/handover/MediaFlow会话交接摘要-v2.5.57-2026-11-20.md)。

## v2.5.56（2026-11-20，本地实现，未部署／发布）

### 后续界面修正（同版本未发布补丁）

- 缺集摘要恢复「大号数量、小号单位及分项说明」，避免整段统计继承大号粗体撑高五模块卡片。
- 初检进度面板固定可用宽度、百分比与计数槽；长标题／剧名可收缩并省略，完整内容放在悬停提示中。数字按整数显示，相同轮询值不重复写入 DOM，进度条仅对宽度过渡；暂停恢复后同步修正说明。
- 前端业务脚本及 v2.5.56 脚本通过，重复回包的隔离检查确认不重复修改文本；没有触发初检、暂停、停止或媒体操作。此为代码检查，左右抖动的真实运行视觉验收仍待完成。
- 随后的既有页面观察已显示 v2.5.56；此前“页面 v2.5.55”保留为历史快照。该观察不代表本节最新样式已加载，也不替代全部功能验收。

### 本版功能与原验证记录

- 后续修复人工改绑后的错误分流：离线重算先处理身份、季号及目录范围仍有效的人工确认，再进入无确认的映射回退，避免映射提前返回遗留 `metadata_unverified`。人工确认不冒充远程核实，混放、显式异作品 ID、集号超出确认总数等拦截继续保留；播期按确认值参与分流。
- 本项新增 8 项隔离回归，连同分流、既有闭环及任务审计共 46 项通过。尚未重启服务或重算生产条目；测试成功不表示存量卡片已更新。保存预览与执行字段不一致的问题已在后续 v2.5.57 本地补丁修复，运行验收待完成。

- 新增无合格资源页签；以持久化搜索结论、当前缺口和在途状态分流，同作品多个目录保持保守归类。接口失败和未执行不冒充无资源。
- 无资源页保留单季删源并新增批量预览、明确确认、逐季复核与持久化回执；不级联删除剧根、不自动重试、不记作归档完成。
- 补缺按钮明确已选季数，零勾选不提交；修复缺集子筛选变量作用域错误；读取失败不视为删源核验成功。
- 版本显示移除硬编码 v2.5.51，统一使用后端 VERSION 注入首页，新增无外部依赖的版本接口，首页和版本接口 no-store；前后端不一致明确提示。清理规则 v2.5.54 不变。
- 五份方案升级至 v2.5.56，修订正文冲突规则、互链及 README；新增一致性核查与交接摘要。现有未提交修改全部保留。
- 17 项新增、78 项既有专项、5 项分流测试，共 100 项隔离测试通过；四份前端脚本通过。旧补缺持久化完整异步套件不算通过。
- 只读核查：最新推荐批次仍失败 5 步；最新补缺批次 247 条季记录，234 未执行、2 已受理、11 无合格资源；另有 12 条逐集提交待确认需对账。页面观察为 v2.5.55，不能据此确认新版本服务。未重启服务、未操作媒体、未重推下载、未提交或同步 GitHub。

详见[一致性核查](archive/reports/MediaFlow五模块一致性核查-v2.5.56-2026-11-20.md)。

## v2.5.55（2026-11-20，本地源码，运行验收待完成）

- 续接修复：归并空目录回收拒绝异常清单和不明确成功回执；剧根及季级附件在写入前复核指纹；旧附件计划缺指纹要求更新预览。归并快照差异增加字段级摘要，严格暂停规则保持。真实剩余 5 步尚未处理，服务加载未确认。

- 验证结果：新增归并门禁 12 项、既有闭环 21 项、推荐处理 19 项、识别与附件保全 12 项，共 64 项隔离测试通过；Python 语法与 Git 差异空白检查通过。未运行真实服务端集成验收。

- 文档同步：五份模块需求与交互方案统一为 v2.5.55，修复互链及 README 入口，另存本会话交接摘要。此次同步仅修改 Markdown，不新增代码、媒体或下载操作。

- 明确整季回退：缺集大于 3 集沿用整包优先；缺集不超过 3 集散集优先，散集补不齐时选择覆盖缺口的合格整季包。仅缺 1 集也允许整季下载，已有文件和转移历史继续保留。
- 修正按期综艺无文件清单时的一律拒绝：无已知分段冲突时，可依据同季、总数一致的明确“全 N 集／期”或总数匹配的 Complete 声明识别整包；已知分段、清单残缺、错季、集数口径冲突仍需核验，不能因高做种放行。
- 日志区分整季包核验原因与部分候选做种不足；资源标注 10 集而本季记录 25 集显示覆盖口径冲突，不再武断推断只是部分已播集。
- 新增 9 项离线回归通过，覆盖单缺集回退、散集不全回退、生产候选评估入口、综艺全集声明、分段与残缺保护、做种门槛及诊断。未重启服务，未提交下载，未修改媒体。

## v2.5.54（2026-11-20，本地源码，后端待加载）

本版包含下述修复。尚未解决：2 组目录归并快照差异、3 季清源前的归档附件保全；不能视为全部处理成功。应用版本与推荐处理规则版本同步更新，旧规则预览须重新生成。五模块方案现已统一更新为 v2.5.55，包含本轮修复、跨模块衔接和未完成项；文档版本不代表运行验收完成。

### 执行后计数与补缺事务

- 核查执行回执：32 组归并和 11 季副本处理完成；2 组归并、3 季清源失败，后续重试无进展。
- 8 个作品季与另列的 3 个目录组分开标注；0 清源成功不再假报已清理。
- 补缺复查关闭元数据缓存写入，缩短事务，异常回滚；SQLite 连接配置 WAL 和 30 秒锁等待。
- 附件保全目录递归读取验证，仅允许附件才不阻塞正片识别；清源侧仍需附件保全，不绕过删除门禁。
- 新增 5 项隔离测试、12 项识别回归及前端检查通过，19 项推荐处理回归通过；旧补缺持久化全套测试触发外部网络等待后中止，不计为通过。本轮未重启正在运行的服务，未重推或删除媒体。


### 批次预览一致性与暂停展示

- 副本清理预览改用实时目录读取，避免旧缓存与执行前强读不一致导致重复确认；继续保留所有执行前核验。
- 暂停页面按季摘要，文件差异及完整路径分层折叠，标明大小/文件标识/修改时间；读取失败不再冒充视频变化，清除旧统计。
- 当前五个受影响季连续两次只读强读结果一致；四季旧快照差异仅修改时间，另一季还涉及数量、大小和标识。该结果不代表已执行清理。
- 前端业务与新展示检查通过，19 项推荐处理和 12 项识别回归通过。前端已在 Chrome 查看实际效果；用户重启后服务返回正常，新推荐预览成功生成，五个受影响季的预览指纹均与最近实时盘点一致。未执行清理。

v2.5.53（2026-11-20，本地实现，未部署）：

- 核查当前 485 条物理季记录、443 个活动作品季，强读 34 个目录组；32 组的 48 个季级附件可保全归并，2 组可对齐目标。未执行媒体动作。
- season.nfo/海报等附件不再要求集号；独立保全、双端核验后清理实际空目录。单独预览补齐云盘客户端，缺失客户端不再返回空清单。
- 已知标题完整拼音、中英文和方括号原始中文标题归一；保护特别节目/Special、会员版、日记。新增 pypinyin 依赖，须同步安装 requirements.txt。
- 资料收录数与额外文件分开；已核实播毕且收录正片齐全的少量相邻扩展集号留存，不改写总数。具体身份冲突、大幅越界、播期不明不放行。
- 阻塞项按作品和原因聚合，关联清源依赖不重复计数；可定位具体目录文件。详情先结论，中文诊断分层展示；源端/归档目标有明确标签。
- 豆瓣保留可理解的失败原因，适配嵌套详情；区分空电影占位对象与真实电影候选，避免无效渠道请求。网页详情受限并发读取。
- 12 项新增回归、21 项闭环回归、19 项推荐处理回归、8 项清理回归、5 项分流回归，共 65 项通过；前端业务、核对队列及新版详情契约检查通过。真实云盘仅只读盘点，当前生产记录未按新版重算，归并执行尚未运行环境验收。



v2.5.52（2026-11-20，本地实现，运行环境验收待完成）：

- 推荐处理：先完成视频安全过滤再算附件依赖；目录强读，空目录/附件/目标对齐纳入动作，无进展不再反复确认。
- 目录目标：同作品唯一规范目标自动处理，本季稳定副本不被跨目录目标门禁阻塞；归档端未核验的问题仍保留。
- 豆瓣：接口与网页搜索兜底、多路详情、逐渠道诊断、按作品季保存成功绑定并复核，空结果不覆盖成功绑定。
- 界面：导航改为待复核清理→异常剧集→缺集待补→齐全可归档→连载留源；移除补缺分类标签，异常更多改为本次保留/重新取证并更新。
- 缺集单季新增主动放弃删源：完整预览、明确确认、执行前复核、在途拦截、仅季目录、回执幂等；不开放批量/整剧/连载删除。
- 19 项新增隔离回归、21 项既有闭环回归、8 项清理回归及前端检查通过；未重启服务或操作真实媒体，真实豆瓣获取结果待服务端验收。

v2.5.51（历史实现记录）：

- 修正 `period_ready` 清理准入、期段分流、缩略图依赖、历史附件回执及归并后目录确认同步；保护搜证事件簿、圆桌复盘局、Part4、独有配音与未知版本标签。
- 批次结果区分执行结束与全部解决，只统计选择范围并显示剩余清理；计划及步骤回执原子持久化，提供停止后续步骤，同任务批次防重。
- 减少每组归并后的重复全任务汇总，批量预读补缺台账，保持跨任务防重；归并准备目录在单次执行内复用。
- 豆瓣独立于 TMDB 失败进行取证，绑定读取失败可继续搜索，保存采纳／未采纳／失败原因并设置并发预算；不相关候选不作为身份结论。
- 异常页提供所选逐项核对与批量本次保留，详情以结论和资料来源开头，完整证据默认折叠；同步更新五模块 v2.5.51 方案。
- 新增 21 项隔离内存数据库和模拟云盘专项回归全部通过；既有清理 8 项、分流 5 项及五模块同步用例 8 项通过，前端语法、队列、批次结果及 DOM 契约通过。完整异步回归受当前沙箱 socketpair 阻塞限制，真实服务未部署或操作媒体。多进程路径认领和逐文件恢复不在本轮已完成能力中。

当前源码版本为 v2.5.55，修订日期为 2026-11-20。

v2.5.50 修复「补缺站点管理与动漫/非动漫独立规则」刷新后回显丢失并优化双页签持久化体验：
1. **补缺站点规则冷启动/版本更新后回显修复与双页签协同保存（`frontend/index.html` + `tests/test_frontend_logic.js`）**：
   - 将 `gapFillDraftRules` 初始值由非空占位对象改为 `null` 并引入按类别粒度的 `_gapFillDraftDirty` 追踪，彻底消除 `!gapFillDraftRules` 恒为 `false` 导致的刷新后永远展示空白草稿缺陷；
   - 点击「保存生效规则」自动同时持久化当前页签及另一存在未保存编辑的页签，并在顶部选项卡及主工具栏角标明确区分「已保存 N 站 / 已暂停 / 未保存草稿」。
2. **作品补缺类别偏好接口修复（`app/api/moviepilot.py` + `tests/test_v2540_gap_fill_sites.py`）**：
   - 修复 `save_work_preference_endpoint` `finally` 块遗留 `raise HTTPException` 导致的保存后必定报错 400 缺陷。

v2.5.49 彻底打通「执行推荐处理」真实执行链路、CloudDrive2 同名 `(1)` 指纹防误报及异步实时进度轮询：
1. **CloudDrive2 `(1)` 同名后缀交换防误报与删后收缩后验（`app/core/review_engine.py` + `app/api/archive.py` + `tests/test_v2545_five_module_refactor.py`）**：
   - `build_file_fingerprints` 新增文件 `id` 记录，`compare_plan_fingerprints` 兼容剥离 `(N)` 后缀并校验同簇 `(id, size, modified)` 或多重集一致性，消除 115 同名文件 `(1)` 序号交换导致的 G24 假阳全批拦截；
   - `clean_duplicates` 删后双向核验改用文件 `id` 优先匹配，消除删除同名文件之一后 CD2 去掉 `(1)` 后缀引起的 `phantom_files` / `missing_keep` 误报，同时收紧伴生孤儿前缀匹配防误伤 `(1).nfo`。
2. **「执行推荐处理」异步作业轮询、合并清理协同与前端状态修复（`app/api/archive.py` + `frontend/index.html` + `tests/test_frontend_logic.js`）**：
   - 新增 `/api/archive/recommended-execute-start` 与 `/recommended-execute-status/{job_id}` 异步后台作业接口，G24 指纹校验改为 `Semaphore(10)` 并发，共享 CD2 / MoviePilot 客户端并在批末统一汇总重算；
   - 自动处理同时命中「同 ID 目录归并」和「副本清理」的作品，避免归并退场或文件迁入后步骤 2 报目录缺失或旧指纹冲突；
   - 前端改为异步轮询展示实时进度条，正确渲染 `needs_repreview` 拦截提示与失败报错，并在完成后复位按钮状态、立刻刷新任务计数与列表。

v2.5.48 落地四层零盲区真实验收护栏并完成「执行推荐处理」预览二次提速：
1. **生产库安全隔离护栏（`app/database.py` + `tests/run_all_tests.py` + `tests/test_v2545_five_module_refactor.py`）**：
   - 在 `app/database.py` 注入测试运行器拦截保护，禁止未隔离 `MF_DATA_DIR` 的测试连接生产库 `data/mediaflow.db`；`run_all_tests.py` 统一为每个子套件分配独立临时库目录。
2. **真实无头浏览器 E2E 与真实服务并发锁探针（`tests/e2e_browser_smoke.py` + `tests/smoke_real_server.py`）**：
   - 新增原生 Edge Playwright 无头浏览器 E2E 冒烟巡检，覆盖五大模块切换、目录组归位校验、规范化合并单选联动预览及全局零 `pageerror`/`console.error`/`5xx` 核验；
   - 新增真实服务只读契约与并发无锁压测脚本，校验预览期间并发读零死锁与返回体精简契约。
3. **预览缓存优先二次提速与控制台零噪音（`app/api/archive.py` + `app/core/directory_merge.py` + `frontend/index.html`）**：
   - `build_recommended_batch_plan` 预览盘点改为 `force_refresh=False` + `Semaphore(10)`（执行前 G24 指纹复核仍保持 `force_refresh=True` 实时盘点），彻底压缩 115 穿透耗时；
   - 新增内联 SVG `favicon` 消除首页 404，并静默弹窗主动 `AbortController` 取消引发的控制台误报。

v2.5.47 修复同 ID 规范化合并目标与前缀脱节 Bug，完成目录组面板归位至「待复核清理」及缺集模块按钮降噪：
1. **规范化合并目标目录与前缀样本联动修复（`app/core/directory_merge.py` + `frontend/index.html` + `tests/test_v2539_directory_merge.py`）**：
   - 修复 `build_directory_merge_plan` 取候选列表写错字典键名（`candidates` -> `candidate_targets`）的隐蔽缺陷，并补全 `tmdb_meta` 透传；
   - 严格对齐用户在弹窗上方单选/自定义的目标归档目录名至「本次实际合并到 (源端主目录)」及 `target_clean_name` 前缀样本；若目标目录仅有旧前缀样本，仍向 `prefix_samples` 注入规范名标准模板供自由切换；前端自定义输入框支持 450ms 防抖自动刷新预览；
   - 新增 `test_05_selected_target_path_drives_source_target_and_prefix` 回归测试。
2. **目录组确认区从「异常剧集」归位「待复核清理」（`frontend/index.html` + `tests/test_frontend_logic.js`）**：
   - 落实 v2.5.45 五模块清理优先规范：`renderDirectoryGroupsPanel()` 改为仅在 `review`（待复核清理）分类展示，「异常剧集 (`anomaly`)」彻底隐藏；移除前端 `anomalySubCategory` 将无阻塞目录组判为异常的旧逻辑；`locateDirectoryGroupInReview` / `locateDirectoryGroupInAnomaly` 统一跳转至 `review`。
3. **「缺集待补」核对入库按钮按需露出优化（`frontend/index.html`）**：
   - 仅当存在在途/待确认分集或处于「提交待确认/等待入库」页签时才展示「核对入库」按钮，平时无在途项时自动隐藏。

v2.5.46 重点加固统一批量「执行推荐处理」性能与长事务防死锁，全面修复前端交互缺陷：
1. **执行推荐处理并发加速与长事务防死锁（`app/core/directory_merge.py` + `app/api/archive.py` + `frontend/index.html`）**：
   - 后端解耦只读盘点：`build_directory_merge_plan` 增加 `persist_plan=False`、`probe_cache` 目录探测缓存与未建目标目录穿透拦截，杜绝计划生成阶段提前持有 SQLite 写锁；
   - 信号量并发与超时熔断：`build_recommended_batch_plan` 引入 `asyncio.Semaphore(6)` 受控并发，单项 15~20s 自动降级超时熔断，整批持锁回写时间骤降至 50ms 以内；
   - 前端防护与载荷精简：前端弹窗引入 `AbortController` 90s 超时保护及关闭模态框自动取消机制，后端精简弹窗摘要载荷，避免大体积文件指纹导致浏览器主线程卡顿死锁。
2. **前端交互与边界语法 4 处缺陷修复（`frontend/index.html` + `tests/test_frontend_logic.js`）**：
   - 修复批量与单季推送 MoviePilot 补缺变量名未定义无响应缺陷（`tasksData` -> `taskList`）；
   - 修复手动作业分流报错（补全 `verify_basis -> openManualConfirmModal`）并增强待复核清理分期冗余季清理动作与预览；
   - 修复转移修复设置弹窗中 Python 风格 `bool()` 为 JavaScript 原生 `Boolean()`；
   - 新增 `escapeJsAttr()` 全局属性转义器，彻底修复含单引号剧名/路径导致的 `onclick` 语法解析中断。
3. **需求交互方案文档与版本规范归档**：
   - 正式发布五大模块 v2.5.45 最终版需求方案文档，清理并归档旧版过程文档。

v2.5.45 重点落实《MediaFlow五模块处理流程重构与智能清理方案-v2.5.44.md》（全面覆盖 G01–G28 验收场景）：
1. **五模块清理优先重构与展示排序（`app/core/season_classifier.py` + `frontend/index.html`，覆盖 G01、G02、G21、G25、G26）**：
   - 重构五模块互斥优先级为 `待复核清理(1) > 异常剧集(2) > 连载留源(3) > 缺集待补(4) > 齐全可归档(5)`，展示顺序统一为 `待复核清理 → 异常剧集 → 缺集待补 → 连载留源 → 齐全可归档`，模块更名为「缺集待补」（去除「真缺集待补」）；
   - 将同作品多目录规范化归并、同内容重复版本清理、已归档源端清理三大清理动作统一收口至「待复核清理」，清理后自动局部重算并按实存分流至「缺集待补」「连载留源」或「齐全可归档」；
   - 连载中存在稳定重复副本时支持先清理重复版本再自动回到「连载留源」，活跃下载/临时文件仅局部延后不阻塞稳定副本；
   - 引入差异版本零删留存结论持久化（`all_distinct_retained`），彻底杜绝「清理返回待复核」死循环（G26）；全链路清除「系统跟踪中无需操作」及模糊「证据待决」话术（G25）。
2. **统一内容等价与版本识别引擎（`app/core/episode_parser.py` + `app/core/review_engine.py`，覆盖 G03、G04、G05、G24）**：
   - 建立统一四维内容等价键 `(episodes, segment_part, content_kind, edit_version)`，严格区分正片普通版、加长版/VIP/未删减版、Vlog/加更/纯享/先导/彩蛋/访谈/E00 特辑及上/中/下分段；
   - 画质优选（含 HEVC/H.265 > H.264 编码破平）仅在完全同内容等价组内执行，中餐厅 S10E01 编码去重不误伤 Vlog/加更，你好时光标准版与加长版各自独立去重，分段与整期互不淘汰且不阻塞其他确定重复组；
   - 生成确定性计划哈希 `plan_id`、规则版本与文件指纹快照，执行前强制校验指纹漂移防超范围删除。
3. **同 TMDB ID 规范目录名、跨作品隔离与多季归并（`app/core/directory_merge.py`，覆盖 G06–G09）**：
   - 支持 `规范剧名 (作品首播年) [tmdbid=ID]` 受控规范目录自动创建与复用，单组多季一次性合并，显式异作品 `[tmdbid=OTHER]` 仅局部隔离争议文件不阻断干净季，英文/别名释放名不误判跨作品冲突；
   - 同内容碰撞择优去重、差异内容保全并存、根目录海报/NFO 资产自动保底迁入。
4. **已归档源端清理独有资产保全与 G22 红线强制（`app/api/archive.py`，覆盖 G10、G22）**：
   - 已归档源端清理前先自动扫描并保全源端独有加更/加长版/Vlog/纯享至归档库，核验落盘后再移入回收站并刷新云盘目录缓存；
   - 彻底取消「缺集待补」删除源端入口，后端 `/api/archive/delete-source-season/preview` 与 `/execute` 对 `download_needed`/`period_missing` 强制返回 HTTP 409。
5. **豆瓣+TMDB 多源融合与结构化空/附件/未识别诊断（`app/core/inspector.py` + `app/core/segments.py` + `app/core/douban_season_ids.json`，覆盖 G11–G16）**：
   - 补齐 `哈哈哈哈哈 S04`、`喜剧之王单口季 S03`、`非正式会谈 S09` 豆瓣季条目绑定，融合豆瓣与 TMDB 播期证据，防止超出常规期数的未播/无日期加更条目（如 E42）推翻完结判定；
   - 结构化区分 `attachments_only`、`empty_dir` 与 `unrecognized_content`（子目录/未解析视频/STRM），仅附件且归档/Emby 无片转「缺集待补」，未识别内容转异常核实不误判为 0 视频缺集。
6. **人工确认物理修正、自动动漫/非动漫识别与统一批量「执行推荐处理」（`app/core/manual_confirmation.py` + `app/api/tasks.py` + `app/api/archive.py`，覆盖 G17–G20、G23、G27、G28）**：
   - 人工确认新增豆瓣链接输入与物理修正预览/执行（改作品身份自动迁移规范目录并更新 NFO、改季号保留同剧其他季并迁移补缺台账、纯资料确认零文件改动、部分失败保留 `correction_incomplete` 可恢复）；
   - 路径自底向上自动跳过宽泛目录识别动漫/非动漫并结合元数据兜底，彻底消除「⚠️ 类型待确认」阻断；
   - 新增 `/api/archive/recommended-plan` 与 `/recommended-execute` 及前端「执行推荐处理」预览弹窗与四类去向结果汇报，并新增 `tests/test_v2545_five_module_refactor.py` 完整覆盖 G01–G28 验收场景。

v2.5.44 重点升级 MoviePilot 电影/剧集智能订阅清理预案 UI 与交互体验：
1. **宽屏视野与容器解构**：弹窗容器最大宽度由 `max-w-2xl` 拓宽至 `max-w-5xl`，移除内层单行挤压滚动条，赋予卡片列表 `max-h-[56vh]` 自适应宽屏展示空间。
2. **海报封面视觉锚定**：待退订列表每项条目引入高清晰度竖版封面缩略图（`w-14 h-20`），并提供电影/电视占位图标与降级支持，实现秒级作品辨识。
3. **元数据立体排版与不截断呈现**：彻底破除单行文本截断限制，标题自动换行显示完整中文剧名/电影名，搭配年份、TMDB ID、订阅 ID、`🎬 电影` / `📺 Sxx` 季播标识、短剧特征、豆瓣榜单标签。
4. **媒体库与连载状态清晰分栏**：直观展示 `🟢 已入媒体库` vs `⚪ 未入库`、`运行中` vs `已暂停`、收集进度（`已收集 X / Y 集` 或上映窗口期）。
5. **智能清理依据独立气泡高亮**：以彩色边框卡片独立呈现【规则名称】与完整详细判定理由，彻底告别文字挤压。
6. **多选控制与弹窗内即时搜索**：新增弹窗内快速过滤搜索框、全选/全不选快捷动作、独立 Checkbox 勾选框与“已选 X 项”动态统计，支持精准选择性批量退订。
7. **后端元数据下发补齐**：`/api/moviepilot/subscriptions/clean-preview` 注入海报、TMDB ID、运行状态及集数进度，打通全链路数据流。

v2.5.43 重点落实《MediaFlow媒体整理智能修复需求与交互方案-v2.5.40.md》（全面覆盖 R01–R33 验收场景）：
1. **接管基线隔离与新失败增量发现（`app/models/transfer_repair.py` + `app/services/transfer_repair_service.py`，覆盖 R01、R29、R30、R32）**：
   - 首次启用建立接管基线并持久化起点历史 ID，历史 670 条失败记录严格隔离，不导入默认待处理列表、不自动重试、不计入待修复数（R01、R29）；
   - 采用分页重叠与增量扫描游标，准确捕获停机或启用后新发生的失败，实例重置或断代异常时重新核对基线（R30、R32）；
   - 实现「历史事件 → 真实文件修复项 → 作品/故障组」三层抽象，相同源文件多次失败聚合为单一处理项。
2. **智能参数推导、编号映射与噪音过滤引擎（`app/core/transfer_repair.py`，覆盖 R03–R10）**：
   - 标准 S02E03 自动识别并就绪；纯 E03 且季号未明时绝不擅自默认 S01，提示补充一次季选择（R03、R04）；
   - 动漫排除 `Ver1.1a`、`v2`、`Build01` 等版本干扰，过滤 2026/1080p/x265 等噪音数字，精准锁定正片集号（R06）；
   - 绝对集号跨季复用有效季映射，offset 严格仅计算一次（R07）；
   - 连集 `E01-E02` 作为一个文件覆盖两集，严禁拆分成两份；加更 `part1/part2` 保持分段与特辑语义，绝不误变成 E01/E02（R09、R10）；
   - 电影类型独立识别，隔离电视剧季集参数与目录结构，避免跨类型误绑（R05）。
3. **合格目标核验与破坏性副作用拦截门禁（`app/core/transfer_repair.py` + `app/clients/moviepilot.py`，覆盖 R11–R15、R31）**：
   - 目标文件已存在且为合格视频时直接「核实结案」（`already_present_verified`），不重新整理，保留原始审计（R11）；
   - 历史含 `dest_fileitem` 引用或同名冲突时前置拦截，禁止直接使用带破坏性副作用的 logid 重整，避免 MP 隐式删除旧目标（R12、R13）；
   - 严格区分存储离线与源文件不存在：存储离线归入 `waiting_environment`，源确认不存在且无目标证据时标记 `skipped/source_missing` 并退出活跃队列，不盲目重试、不触发重新下载（R14、R15、R31）。
4. **MoviePilot v2.15.6 契约适配与逐文件幂等执行（`app/clients/moviepilot.py` + `app/api/moviepilot.py`，覆盖 R16–R26）**：
   - 适配 `ManualTransferItem` 契约载荷（`logid`、`in_path`、`type_name`、`season`、`episode_detail`、`episode_part`），严格显式禁用 `from_history=false` 与 `reorganize=false`，杜绝旧错误回填与目标误删（R16）；
   - 计算计划摘要哈希 `plan_hash`，逐文件生成执行计划，状态变动或冲突漂移自动使计划失效（R17、R18）；
   - 支持任务保护、单计划重试预算控制（最多 3 次退避）与经验复用规则（支持「仅本次」「记住此下载包」「记住此目录同模板」作用域）（R24、R26）；
   - 新增 `tests/test_transfer_repair.py` 专项验收套件，全套 13 组自动化测试 100% 通过。
5. **前端交互与控制面板全面重构（`frontend/index.html`，覆盖第 9 节交互规范）**：
   - 重构「媒体整理智能修复」视图：副标题动态呈现连接版本、接管基线与自动修复模式；
   - 6 项统计指标卡片（待处理、可自动修复、需补充选择、等待环境恢复、今日实际修复、今日核实结案）与 MP 队列状态；
   - 四大标签页分流（待处理、执行与核验中、已解决、规则与记录）；
   - 原生弹窗抽屉支持 5 段式详情展示（问题是什么、系统准备怎么改、依据是什么、逐文件对照、执行与验证）；
   - 交互式「补充一次选择」弹窗与「自动修复设置」面板。

v2.5.42 重点落实《MediaFlow真缺集待补模块需求与交互方案-v2.5.40.md》第 6.1–6.8 节优化规范（全面覆盖 S01–S16 验收场景）：
1. **MoviePilot 站点管理脱敏读取与实例隔离（`app/clients/moviepilot.py` + `app/api/moviepilot.py`，覆盖 S01、S11、S12、S16）**：
   - 接入 MoviePilot 站点目录只读端点，严格白名单清洗，向前端与日志彻底剥离 Cookie、Passkey、Token、AuthURL 或带密钥下载链接，恪守安全红线（S01、S16）；
   - 以「MP 实例标识＋站点 ID」作为跨实例与跨条目唯一关联键，改名保留 ID 绑定，新增站点默认未勾选，停用/失效站点具名标记（S11）；
   - 站点目录读取异常时执行有界降级并返回可解释错误，绝不伪造空目录或退化为全站搜索（S12）。
2. **动漫与非动漫双轨独立站点排序与并发乐观锁（`app/models/gap_fill_site_rule.py` + `app/services/download_service.py`，覆盖 S02、S04、S13）**：
   - 新增独立持久化表 `gap_fill_site_rules`，动漫与非动漫各自维护勾选站点有序列表及生效状态（`active` / `paused` / `uninitialized`）；修改一套规则绝不篡改另一套，亦不触碰 MoviePilot 全局配置（S02）；
   - 规则保存引入 `expected_version` 乐观锁机制，版本冲突拦截返回 HTTP 409 Conflict，防御多窗口覆盖风险（S13）；
   - 严格空规则防御：空规则或未初始化明确提示「暂停该类补缺」或「未配置生效站点」，客户端与服务端显式拦截空 sites 集合，严禁省略 sites 参数发起全站搜索（S04）。
3. **逐季作品分类路由与人工指定优先引擎（`app/core/season_classifier.py` + `app/models/gap_fill_site_rule.py`，覆盖 S03）**：
   - 新增作品级偏好表 `gap_fill_work_preferences`，按「人工指定偏好 > TMDB 动画分类(Genre 16/关键词) > 任务目录类型 > 待确认」四级严格逐季路由；
   - 存在元数据与目录冲突或证据不足时标记为「待确认」，在批量推送确认弹窗中支持用户当场单选分类并持久化，绝不以首条记录或语言草率决定整批。
4. **选种决策严格遵循站点优先级阶梯（`app/services/download_service.py`，覆盖 S05–S10）**：
   - 统一选种决策链：硬条件门禁（身份/季号/画质/做种数/在途去重）→ 策略阶段（缺集>3优先整包，<=3优先散集）→ **站点优先级** → 同站做种档位 → 同档容量 → 稳定键；
   - 同一策略阶段高优先站合格资源绝对优先，低优先站高做种或小体积不得抢占高优先站合格候选（S06）；
   - 高优先站错季、做种不足或质量不符时平滑跳过并具名记录降级原因，合规使用低优先站（S07）；
   - 跨站散集瀑布式组合：高优先站先最大化覆盖目标缺号，后续低优先站仅填补未覆盖缺号，重组去重不重复提交（S08）；
   - 跨站同种去重严格保留高优先站来源及独立凭据（S10）；
   - 别名/原名/整季补搜等所有搜索分支严格携带当前分类对应已选 sites 集合，未选站候选坚决剔除（S05）。
5. **前端交互与控制面板全面升级（`frontend/index.html`，覆盖 S01、S02、S06、S11、S12、S15、S16）**：
   - 真缺集待补工具栏常驻「补缺站点设置」按钮与实时摘要徽章（如 `动漫 5 站 · 非动漫 8 站`）；
   - 原生 Dialog 弹窗支持动漫与非动漫双 Tab 切换、拖拽/上移下移微调站点优先级、快速模糊搜索添加未选站点、一键复制另一套规则、乐观锁冲突告警与重新加载；
   - 待补季卡片展示适用规则徽章（动漫/非动漫/待确认），支持一键快速切换作品偏好；
   - 批量推送确认框清晰展示生效站点列表与规则版本，待确认作品提供单选下拉框；
   - 详情抽屉新增「补缺适用站点规则与路由」卡片，透明展示请求站点范围、响应站点、策略阶段与具体降级原因；
   - 新增 `tests/test_v2540_gap_fill_sites.py` 专项验收套件，全套 10 组自动化测试 100% 通过。

v2.5.41 重点落实《MediaFlow电影订阅智能清理需求与交互方案-v2.5.40.md》与《MediaFlow剧集订阅智能清理需求与交互方案-v2.5.39.md》（覆盖 F01–F15 与 T01–T06 全场景）：
1. **电影与电视剧双轨分离订阅治理引擎（`app/core/subscription_cleaner.py` + `app/services/subscription_service.py`）**：
   - 彻底解耦电影与电视剧的业务模型，取消电影自动注入季号 `S01` 或强制季集号的缺陷；`identity` 与 `resource_check` 区分媒体类型，电影采用 `media_type="movie"` 及纯片名关键词全网检索；
   - 突破盲目按年份拦截的盲区（F01、F02、F10）：当年（2026）或上一年电影只要核实已入库完整文件且满足目标版本，可安全进入退订；解耦 `state=P`，待定状态老片无入库证据不误判已完成，避免虚报与误退订；
   - 院线与家庭发行窗口期绝对保护（F07）：未定档、已定档待上映、院线上映中（数字版待发售）的影片严格锁定保护，清晰展示具体发行阶段与依据；
   - 目标版本与收藏意图保护（F08、F09、F11）：用户要求高阶规格（如 4K 原盘）但库中只有常规数字版时标记「目标版本仍待满足」继续保留；洗版监控 (`best_version=1`) 与白名单关键字坚决拦截；手动添加老片默认保留用户收藏意图；
   - 物理安全与写门禁严格隔离（F04）：电影订阅暂不支持联动删除源视频文件，仅支持取消订阅，彻底杜绝误关联 `SeasonRecord` 或误删剧季源目录；活动下载核对季号与任务状态，正常做种任务不阻塞退订；
2. **TMDB 与 MoviePilot 客户端电影能力全面补齐（`app/clients/tmdb.py` + `app/clients/moviepilot.py`）**：
   - TMDB 客户端增加 `fetch_movie_detail`、`fetch_movie_release_dates`（按地区与类型分类解析首映、院线、数字版、实体蓝光）、`fetch_movie_aliases` 与 `fetch_search_movie`；
   - MoviePilot 客户端增加 `check_mediaserver_movie_exists`（实时对接 `POST /api/v1/mediaserver/notexists` 与 `GET /api/v1/mediaserver/exists` 电影存在性校验），增加 `update_subscription_status`（支持 `PUT /api/v1/subscribe/status/{subid}?state={S|R|P}` 状态变更）；
3. **订阅治理接口与批量交互全面升级（`app/api/moviepilot.py` + `frontend/index.html`）**：
   - 新增单项状态变更接口 `POST/PUT /api/moviepilot/subscriptions/{sub_id}/status` 与批量变更接口 `POST /api/moviepilot/subscriptions/batch-status`，支持一键置为 `S` 暂停观察或 `R` 恢复追更；
   - 新增实时查库核验接口 `GET /api/moviepilot/subscriptions/{sub_id}/mediaserver-check`；
   - 前端智能清理助手升级：移除电影卡片与预案弹窗中的「退订并清理源视频」按钮；恢复「确认执行退订」一键批处理能力，支持真正批量退订计划确认与对账防重；
   - 新增 `tests/test_v2540_subscription_cleaner.py` 专项验收套件，全套 16 组自动化测试 100% 通过。

v2.5.40 重点落实《MediaFlow异常剧集模块需求与交互方案-v2.5.39.md》第 6.5 节（同 TMDB 多目录实际归并、统一前缀、同名资产保全与 CD2 强制刷新，覆盖 M01–M14 验收场景）：
1. **同 TMDB 多目录源端实际合并与前缀统一引擎（`app/core/directory_merge.py` + `app/clients/clouddrive2.py` + `app/api/tasks.py` + `frontend/index.html`，覆盖 M01–M14 验收场景）**：
   - 区分本次源端主目录（`source_target_path`）与未来归档目标（`archive_target_path`），连载剧合并后保持在源端留源，绝不提前跨入完结归档库（M01、M02）；
   - 以代表本季的有效 S 标记（如 `S01E01`、连集 `S01E01-E02`）为精准边界，字母 S 防误判，从 S 开始原文本 100% 逐字保留，伴生外挂字幕（如 `.zh-Hans.srt`）同步采用新基名并保留语言标签（M03、M05）；
   - 自动提取目标已有正片前缀样本 `P_target` 并支持下拉选单；无样本时基于清洗剧名智能建议，绝不擅自拼接年份或 TMDB ID（M04）；
   - 严格前置冲突拦截：错季文件（如 S02 混入 S01）、歧义标记、目标同名冲突与批量改名冲突均在写入前拦截，不覆盖、不静默删源（M06、M07）；
   - 同集不同版本（不同压制组/画质）完整保留合并；公共资产（`tvshow.nfo`、`poster.jpg`）与未知附件妥善保全至目标根或 `合并保留/{旧剧名}/`（M08、M09）；
   - 旧目录若仍有其他季（如 S02）则严格保留旧剧根，仅清理旧季目录（M10）；
   - 移动改名经双端后验、确认为空回收空壳、强制刷新 CloudDrive2 云盘目录缓存（M11、M12）；
   - 合并后自动重算任务摘要与分类，如《谎言》实存 E01–E05（5 集）、全季 12 集、已播 6 集，自动安全回流至「连载留源」（M13）；
   - 弹窗升级为「选择主目录并合并」，主操作为「确认并合并目录」，保留「仅保存目标，不移动」与「标记有意共存」0 移动语义（M14）；
   - 新增 `tests/test_v2539_directory_merge.py` 专项验收套件，全套 18 组自动化测试矩阵 100% 通过。

v2.5.39 重点落实《MediaFlow异常剧集模块需求与交互方案-v2.5.39.md》第 6.1–6.4 节优化规范：
1. **人工确认持久化与逐项独立生效引擎（`app/models/manual_confirmation.py` + `app/core/manual_confirmation.py` + `app/core/inspector.py` + `app/api/tasks.py`）**：
   - 新增独立持久化表 `manual_season_confirmations`（标注来源为 `manual_confirmation`），绝不写入或篡改 TMDB 官方缓存，完整保留原始查询证据与参考说明；
   - 实现逐项独立生效与实时分流预览（`POST /api/tasks/{task_id}/seasons/{record_id}/manual-confirm/preview` / `POST` / `DELETE`）：仅确认作品归属正确时解除候选/未收录质疑但保留「总集数待补充」或「播毕状态待确认」；确认仍在连载时转入「连载留源」；确认总集数与已播毕时结合实物覆盖与门禁分流至「齐全可归档」「真缺集待补」「待复核清理」或「归档已齐可清源」；存在待确认目录组、混放作品或未核实分段等其他阻塞时保留在「异常剧集」并切换主提示为剩余阻塞；
   - 支持跨轮初检自动继承与实质矛盾熔断：相同弱证据不推翻人工确认；当发现新正片超出确认总集数（如确认 4 集后新增 E05）或新增显式异作品 ID 文件时，自动暂停对应字段准入并保留仍有效字段；目录 ID、季号或作用范围变化且不再匹配时，不将旧确认误继承到新作品或新季。
2. **异常三分类互斥拆分、本次保留清单与跨轮指纹差分智能（`app/core/season_classifier.py` + `app/services/task_service.py` + `app/services/gap_fill_tracker.py`）**：
   - 按「需你决定（`decision`）→ 归档已齐，可清源（`cleanable`）→ 证据待决 · 安全保留（`pending_evidence`）」互斥评估唯一子分类，并在首页卡片及任务摘要中输出三项细分计数（`anomaly_decision` / `anomaly_pending_evidence` / `anomaly_cleanable`）；
   - 新增任务级「本次保留，不再提示」（`POST / DELETE /api/tasks/{task_id}/seasons/{record_id}/hold`）与独立「本次保留 H 季」页签：移出当前任务 5 个待办模块计数且保持已分析作品季总数不变，支持随时「恢复处理」，下一次重新初检自动清空保留状态重新评估；
   - 实现跨轮指纹差分智能（Delta Intelligence）：计算季级资产与元数据版本指纹 `asset_fingerprint`，重新初检时对指纹无变化的证据待决项标记 `delta_state = "unchanged_shelved"` 默认静默折叠，指纹变化项标记 `"progressed"` 置顶高亮唤醒。
3. **问题导向按钮矩阵、整剧删除封堵与集数校准解耦（`app/api/archive.py` + `app/core/directory_governance.py` + `frontend/index.html`）**：
   - 移除普通异常卡常驻「重新核查」与整剧级删除入口，服务端 `delete_source_show` 严格拦截异常记录的整剧删除请求，仅开放单季级受控清源；
   - 解耦 `calibrate_episodes` 人工集数校准与完结状态，校准集数不再强制把 `season_finished` 设为 `True`；
   - 统一候选资料提示为「作品资料不完整」（附已识别集号、缺口说明与人工确认引导），按问题精准提供「人工确认」「确认目录」「核对归属」「重试失败项」「删除源端（本季）」及更多菜单（「本次保留，不再提示」「刷新修改结果」「已手动处理」）；
   - 新增 `tests/test_v2539_anomaly_module.py` 专项验收测试套件并扩充前端契约测试，全套 17 组自动化测试矩阵 100% 通过。

v2.5.38 重点落实《MediaFlow真缺集待补模块需求与交互方案-v2.5.38.md》全部优化规范（覆盖 D01–D09 验收场景）：
1. **逐集/逐期诊断精度、综艺连期选种与单季自选集号推送（`app/services/download_service.py` + `app/api/moviepilot.py`）**：
   - 新增单集/单期未覆盖精确诊断 `_diagnose_episode_failure`：按稳定标识去重统计覆盖目标集号的候选数量与最高做种数，生成如 `E09 找到 3 个候选，最高 1 人做种，本次要求至少 2 人（低于最低要求 2）` 的明确原因（D04）；
   - 升级综艺按期选种 `_extract_standalone_episodes(by_period=True)`：支持 `第7-10期` 等连期范围资源与显式季号解析，同时自动跳过带分段（`上/中/下`）或衍生标记（`加更/纯享`）的含混候选，不因个别含混种子提示整季人工核对（D01）；
   - 支持单季推送前用户自选缩小本轮目标集号（`selected_episodes` / `episodes_by_record`），按 `本轮目标 = 用户确认缺号 ∩ 最新确认缺号 - 在途/待确认项` 执行推送，未勾选集继续留在待补清单。
2. **双来源总集数冲突解耦与分段综艺缺期/含混期分离（`app/core/inspector.py` + `app/core/segments.py`）**：
   - 当 TMDB 与豆瓣总集数冲突（如 8 集 vs 9 集）且尾集排播未证实（`partial_listing` / `evidence_pending`）时，对两来源一致范围（1–8 集）内的确认缺号独立开放补缺，尾集（如 `E09`）单列记录于 `evidence.source_total_conflict` 并展示具体季级依据或暂缓原因，杜绝整季卡死在 `period_review`（D02）；
   - 分段综艺在确认缺失期数（`both_missing`）之外若另含衍生或段数待核对期数，在保持确认缺期可补的同时于状态说明中单列暂缓期数。
3. **对账单次未命中防重保護、挂载延迟复核与前后端字段契约对齐（`app/services/gap_fill_tracker.py` + `app/api/tasks.py` + `app/api/archive.py`）**：
   - 将 `POST /api/tasks/{task_id}/reconcile-gap-fill` 默认 `force_release_missing` 调整为 `False`，并在 `reconcile_gap_fill_records` 中维护 `reconcile_miss_count`：单次队列未命中保持在途观察防重，连续 ≥ 2 次对账未命中或 MP 历史明确取消才退回待补；MP 历史显示整理完成但挂载延迟未见实文件时保持 `transfer_pending` 待核实（D08）；
   - 统一 `compute_season_gap_fill_view` 返回字段契约（同时提供 `episode`/`episode_number`、`outcome`/`outcome_code`、`reason`/`sanitized_reason` 及 `unverified_count`、`only_unverified_pending`），修复详情表格集号显示 `E00` 与原因显示 `-` 的缺陷；
   - 在 `preview_delete_source_season` 中补充 `archive_impact="none"` 与归档端零影响说明（D09）。
4. **前端双页签语义、卡片按钮去重、交互式推送确认框与三端覆盖详情（`frontend/index.html` + `tests/`）**：
   - 首页分类卡显示 `N 季待补 · M 季等待入库/回执`；等待页在仅含超时未确认项时自动显示「提交待确认」，卡片实物覆盖数按源端+归档+可信 Emby 并集计算，绝不因已提交下载请求而虚增（D07）；
   - 消除等待页卡片「详情」与「补缺详情」双按钮重复渲染，等待页统一收敛为单个「查看进度」按钮且隐藏删源按钮；待补页根据状态动态显示「推送补缺」「推送剩余 N 集/期」或「重新搜索」；
   - 升级 `downloadModal` 支持单季集号勾选确认、已排除在途项、站点与做种门槛及整季包规则（`>3 集优先整季包，≤3 集优先省容量散集`）展示，升级 `openGapFillDetail` 展示「三端实物覆盖与缺号核定依据」卡片；
   - 新增 `tests/test_v2538_gap_fill_module.py` 验收测试套件并扩充 `tests/test_frontend_logic.js`，全套 16 组自动化测试矩阵 100% 通过。

v2.5.37 修复候选资料误报与异常列表连载条目操作不一致：
1. 目录明确标注 TMDB ID 时，其他搜索候选仅作参考，不借用集数、完结状态，不写入原 ID 的已核实季缓存；候选命中不再描述为「文件来自另一作品」。
2. 旧候选资料误报经只读重算转为「作品资料待核实」，保留原 ID 和实际集号；真实文件显式 ID 冲突及已确认映射继续按原规则处理。
3. 异常列表里的连载目录组仍保持异常主分类，同时携带连载保护状态和多目录合并进度；隐藏不可用的「已手动处理」，主操作直达「确认目录」，并提供只读「重新核查」。
4. 重新核查覆盖同卡所有关联目录，核查失败保留旧判断；扫描中阻止并发核算。修复核查异常路径引用未定义日志对象的问题。
5. 上述规则当时整合入 v2.5.39 方案，原 v2.5.34 方案已更名；现行规则见 [异常剧集模块需求与交互方案 v2.5.45](https://github.com/hailanbb/mediaflow/blob/605f5f6de2bf0beea09fe80da401e9f947474512/MediaFlow异常剧集模块需求与交互方案-v2.5.98.md)，后续修订已替代部分旧交互。本次历史实现的验证范围与环境限制详见 [修正说明](archive/design/MediaFlow异常误报与连载条目操作修正-v2.5.37.md)。

v2.5.36 重点落实《MediaFlow连载留源模块需求与交互方案-v2.5.34.md》全部优化规范（覆盖 L01–L12 验收场景）：
1. **季级播出证据扩充与 180 天/旧布尔推定解耦（`app/core/inspector.py` + `app/core/segments.py`）**：
   - 在 `evidence_json.broadcast_evidence` 中结构化记录季级播出结论（`airing` / `upcoming` / `finished` / `evidence_pending`）、依据来源、取证时间、日期精度、节目表完整性，以及已播集号、今日排播、明确待播、日期未知与已播未见集合；
   - 废除季明细缺失时仅凭首播距今超 180 天直接推定完结的隐患（L04）：当分集明细缺失、集数表无有效日期或仅存旧布尔值 `season_finished=false` 无排期依据时，转入异常剧集「证据待决 · 安全保留」（`system_tracking`），严禁无依据开放写入；
   - 支持已绑定实物源目录的未来待首播季（`待首播 · 正片尚未播出`）单列先导片/预告且正片进度不虚增，支持播出日当天无时刻精度时展示「今日排播」且不生成已播缺集推送（L09）；
   - 分段综艺在节目表未完整公布时清空不可靠总期数，识别并展示单期上段已收、下段待确认（如「第 5 期上段已收，下段播期待确认」），隔离纯享版与 E00，杜绝误报「全 5 期齐全」（L08）。
2. **三组进度合成、多源目录去重与在途对账（`app/core/season_classifier.py`）**：
   - 统一由 `consolidate_seasons_to_work_records` 合成 `airing_view`：将进度拆分为「已播 X 集、已收 Y 集（或已收齐）、后续 Z 集待播」，分离展示源端、归档端与 Emby 分端覆盖集数（L01）；
   - 自动关联 MoviePilot 在途下载集号（如 `E06 已提交下载，等待入库`），并在该集入库重检后自动消除在途提示、更新已收计数（L02）；
   - 支持同作品季多绑定物理目录按正片集号去重计数并记录重叠集号，目录组确认失效时唯一主卡自动移入异常剧集（L07）。
3. **跨库核算防逃逸、取证时间保护与写接口零写入门禁（`app/api/tasks.py` + `app/api/archive.py` + `app/services/download_service.py` + `app/services/task_service.py`）**：
   - 修复 `_apply_in_place_recalculate` 离线核算提前分支漏洞：仅当证实本季已播毕（`finished=True`）时才允许进入 `already_archived` 或 `archive_ready`，确保在播季即使两库合计覆盖当前资料表全部集号也严格保持留源，且缓存核算保留原始取证时间、单独记录重新核算时间（L06）；
   - 建立作品季主分类（`get_record_work_main_category`）统一写入门禁：当作品季主分类为 `airing` 时，即使底层或关联物理记录带 `review_needed`（同集多版本）或 `download_needed`（历史缺集），直接调用归档、清理重复、单季删源、补缺推送或标记手动完成均在外部写入前拦截拒绝，确保外部写入为零（L05）；
   - 支持重新初检时上游请求失败保留上次有效留源结论与取证时间（标明「本次核查未完成」），并在季终转出时记录转出季片名、原因与目标模块（L10、L11、L12）。
4. **前端只读交互、防按钮泄露与全套验收测试（`frontend/index.html` + `tests/`）**：
   - 连载留源列表开放全量只读「查看详情」弹窗（展示季级依据、分端覆盖、已播未见、在途下载、待播排期、重复版本与关联目录明细），彻底封堵因底层状态泄露「删除源端（本季）」「已手动处理」或弹窗内改绑/删源按钮的缺陷；
   - 区分完整核查零条（「本次初检没有需要留源等待播出的季」）、扫描中止（展示已分析范围与上次结果时间，不将未扫描解释为零）与加载失败（「重试加载」）；
   - 新增覆盖 L01–L12 的全矩阵自动化验收测试，全套回归测试 100% 通过。

v2.5.35 重点落实《MediaFlow齐全可归档模块需求与交互方案-v2.5.34.md》全部优化规范（覆盖 A01–A14 验收场景）：
1. **五模块分流准入收敛与多源互补/共存治理（`app/core/season_classifier.py`）**：
   - 彻底消除分类器无依据兜底落入 `archive` 的隐患：将 `conflict`, `failed`, `partial_archived`, `archive_unverified` 纳入异常剧集状态集 `ANOMALY_STATUSES`；缺少总集数或覆盖证据的记录严格转入 `anomaly` 核对；
   - 支持同作品季多源互补目录（已绑定同一归档目标且集数互补无重叠）归并为唯一可归档主卡片，同时对已标记“有意共存（`intentional_coexist`）”的收藏保持各自独立卡片与归档路径，绝不误合并（A06、A13）。
2. **只读归档预检与前置零写入冲突拦截（`app/api/archive.py`）**：
   - 新增只读预检接口 `POST /api/archive/preview`：生成绑定实物快照的 `plan_id`，逐季明示搬移模式（`整季移入` / `增量合并至已有季` / `保留全部版本归档`）、计划迁入文件、先导特辑（E00/SP01）分流去向、预期留源项（同名非视频伴生文件、剧根其他连载季/海报、未知附件）及受阻原因（A01–A04）；
   - 修复先导特辑前置写入顺序缺陷：严格在完成多候选目标季拦截、目标同季同名视频拦截、同集异名版本冲突拦截、跨季/平铺未隔离检查及特别篇目录冲突检查后，方才执行首个写入，确保受阻时 E00 等所有文件 100% 保持原位（A05、A07）。
3. **整季后验、剧根公共资产细分与断点对账续传（`app/api/archive.py`）**：
   - 补齐普通整季移动后的双端后验：显式区分末次读取源剧根失败与成功，并校验目标季计划文件是否完整到位；读失败或漏文件均不得登记 `archived`（A08）；
   - 细分源剧根收尾治理 `_inspect_and_cleanup_source_show_dir`：严格区分已知刮削公共资产（`tvshow.nfo`, `poster.jpg` 等）与未知附件；当剧根存在未知附件或空壳回收失败时，返回 `archived_pending_cleanup`（媒体已归档、收尾待处理），不重复搬移媒体（A12）；
   - 新增批次查询 `GET /api/archive/last-batch/{task_id}` 与双端对账续传接口 `POST /api/archive/reconcile`：支持同一确认计划重复提交幂等返回、外部文件变动漂移拦截，以及中断后仅对剩余未到位文件续传（A09、A10、A11、A14）。
4. **前端预检确认窗、逐季结构化回执与单元测试（`frontend/index.html` + `tests/test_archiver.py` + `tests/test_season_classifier.py`）**：
   - 升级 `archiveModal` 动态呈现只读预检清单、文件明细折叠面板、受阻跳转与可执行季计数按钮；
   - 卡片进度文案将 E00 先导特辑与正片集数解耦（不给正片进度加一），并支持展示跨端增量集数与归档方式标签；
   - 新增覆盖 A01–A14 的自动化验收测试套件，全套回归测试 100% 通过。

v2.5.34 重点修复齐全可归档模块单季一键归档与批量一键归档执行成功后条目残留缺陷：
1. **终态状态集收敛与持久化过滤（`app/api/tasks.py` + `app/services/task_service.py` + `app/services/gap_fill_tracker.py`）**：
   - 将 `archived`（已归档）正式纳入终态集合 `TERMINAL_STATUSES`（与 `manually_handled`, `verified_complete`, `cleaned_redundant`, `source_absent` 对齐）；
   - 在任务季度拉取 `get_task_seasons`、单季只读重算 `recheck_single_season`、任务全量重算 `recheck_task_seasons` 以及入库对账 `reconcile_missing_episodes` 中，全面补充 `archived` 状态排除条件；
   - 在任务汇总统计重算 `refresh_task_summary` 中严格过滤 `archived` 状态，确保归档完成后任务待办总季数与齐全可归档季数正确自减，杜绝数字与条目残留。
2. **互斥分流与主待办归并防线加固（`app/core/season_classifier.py`）**：
   - 在 `classify_single_record` 中增加终态状态判定，针对 `archived` 等已完成剧季直接返回空分类，严禁回退落入 `archive` 待办；
   - 在 `consolidate_seasons_to_work_records` 中，过滤组内仅包含已终态记录的剧集组，不再生成主待办卡片。
3. **前端交互与即时清理闭环（`frontend/index.html`）**：
   - 同步 `seasonCategory` 终态白名单，将 `archived` 判定为非待办空状态；
   - 优化 `confirmArchiveDone` 归档回调机制：在流水线单项执行成功时，即时收集成功归档的记录 ID；
   - 在流水线 `onFinish` 回调中，毫秒级乐观移除本地 `task.categories.archive` 中已成功归档条目，并在重新拉取后端数据后刷新界面；
   - 彻底解决单条“一键归档”与“批量一键归档所选”执行成功后仍停留在“齐全可归档”列表的问题，归档完成后自动清空勾选并更新“批量一键归档所选 (0)”按钮状态。

v2.5.33 重点优化真缺集待补删源整剧级联清理、初检目录云盘强制刷新、缺集大于3集优先整季包下载：
1. **删除源端（本季）空壳剧集目录级联清理与初检目录强制刷新（`app/api/archive.py` + `frontend/index.html`）**：
   - 级联清理空壳剧集根目录：检查当前任务或数据库中该剧目是否已无其他有效剧季记录（过滤 `status != 'source_absent'`）。若已无其他有效季，直接删除该剧集目录（`show_path`），连同 `poster.jpg`、`tvshow.nfo` 等刮削伴生文件一并彻底清理，避免源端残留空文件夹；若仍有其他季，严格保护整剧目录并仅安全删除该季目录（`season_path`）；
   - 初检目录强制刷新：删除完成后，自动在当前任务的初检目录（`task.source_path`，如 `/115/Library_incs/nas/电视剧/香港剧集`）中执行 CloudDrive2 强制刷新操作（`force_refresh=True`），确保网盘目录树即时同步，彻底消除“删除后仍能在上层目录看到该剧”的缓存残留问题；
   - 交互提示增强：预检弹窗针对无其他有效季的剧目醒目展示“拟删整剧目录（已无其他季）”，并明确告知将在初检目录执行云盘刷新。
2. **推送补缺缺集大于 3 集优先整季包下载（`app/services/download_service.py`）**：
   - 智能整季包优先策略：如果要补集的数量大于 3 集（`len(missing) > 3`），优先选择整季包（Season Pack）下载；
   - 自动整季补搜联动：若首轮未命中整季包且尚未进行标题搜索，系统主动触发别名/原名+季号整季补搜；只要检索到合格整季包且与在途队列无重叠冲突，直接选用整季包；
   - 平滑回退机制：若整季包不可用或缺集 $\le 3$ 集时，平滑回退至省容量散集拼包逻辑，兼顾效率与容量占用。

v2.5.32 重点修复初检 100% 后停留在扫描分析中且无数据缺陷、彻底消除页面横向抖动：
1. **彻底解决初检完成 100% 页面卡死在“扫描分析中”与五大模块无数据缺陷（`frontend/index.html`）**：
   - 根因定位：`loadTasks()` 中当 `currentTaskId === targetId` 时错误跳过了 `selectTask(targetId)`，并且重新拉取任务时覆盖了内存中的 `_seasonsLoaded` 与 `categories`，导致任务从 running 转为 completed 终态后，前端未自动发起 `/api/tasks/{id}/seasons` 详情拉取，右侧面板永久冻结在初检中的空态提示；
   - 修复重构：在 `loadTasks()` 中引入已有任务状态映射比对，完整保留已载入的季度与目录组；当目标任务未加载明细（`!targetTask._seasonsLoaded`）时强制触发 `selectTask(targetId)`；
   - 进度闭环：在 `startInspectionWithProgress` 完成与停止回调中显式强制重新选择当前任务，确保初检 100% 完成后毫秒级展示五大分类卡片与剧季清单。
2. **彻底根除页面“左右抖动”与 Layout Jitter（`frontend/index.html`）**：
   - 根因定位：页面根元素缺少稳定滚动条槽位，当页面内容高度在视口临界点（100vh）上下变动时，垂直滚动条反复出现与消失；由于主要内容容器采用 `max-w-7xl mx-auto` 水平居中，视口可用宽度的 17px 骤变引发整页每秒 8px 的反复左右横向摆动；
   - 修复落地：在 `html` 层全局启用 `overflow-y: scroll; scrollbar-gutter: stable;`，在 `body` 层追加 `overflow-x: hidden;`，永久锁定滚动条槽位，100% 消除任何水平位移与排版抖动。

v2.5.31 重点修复自动化测试残留任务无法关闭缺陷，解决任务生命周期自愈与基础防抖：
1. 后端生命周期自愈：在 `app.main` lifespan 启动中增加孤儿 running 任务自愈逻辑；
2. 前端防抖重构：移除 `filterResultCategory` 中的冗余置空，卡片引入脏值比对；
3. 交互死锁解除：在任务卡片上针对 running / stopping / paused 状态始终提供强制删除与关闭入口。

v2.5.30 重点落实《MediaFlow真缺集待补模块需求与交互方案-v2.5.27.md》核心规范，补齐单季删源安全闭环、对账观察期防抖保护、做种门槛动态展示与待补四态子筛选：
1. **真缺集单季删源安全闭环（`app/api/archive.py` + `frontend/index.html`）**：
   - 新增单季放弃补缺预检接口 `POST /api/archive/delete-source-season/preview` 与执行接口 `POST /api/archive/delete-source-season`；
   - 严格安全拦截：仅允许对「真缺集待补」（`download_needed` / `period_missing`）季度执行，严禁删除归档库路径或共享平铺多季目录；
   - 安全联动：删除前自动核验 MoviePilot 是否存在活跃下载任务，若有活跃下载则强制阻断删除；删除时严格执行 CD2 移入回收站（`trash=True`）并主动触发父级目录云盘缓存刷新；
   - 级联注销：删除后自动将季记录置为 `source_absent`，关联待补分集自动更新为 `cancelled_or_failed`（`user_abandoned_deleted`），从真缺集清单自动扣除并刷新任务汇总；
   - 前端在待补单季卡片与详情弹窗中新增【删除源端（本季）】入口，弹窗完整展示拟删除路径、视频/字幕/文件统计、正片分集列表与影响警告。
2. **对账观察期与流水线待确认统计隔离（`app/services/gap_fill_tracker.py` + `frontend/index.html`）**：
   - 修复对账（`reconcile`）机制：针对 `submitted_unverified` 与 `intent_submitting` 状态引入 300 秒观察期保护，防止因 MP/下载器队列瞬时抖动过早退回待补，避免在途防重保护失效；
   - 修复流水线批量推送统计误将 `submitted_unverified`（已投递待对账）混为 `success` 的问题，在前端日志与进度汇报中精确分离「明确提交成功」、「在途待核验」与「失败」三项数据。
3. **动态做种门槛与四态二级子筛选（`app/api/system.py` + `frontend/index.html`）**：
   - 系统配置接口下发 `gap_fill_min_seeders` 与 `gap_fill_extra_sites`，破除前端弹窗硬编码“做种数≥2”文案，动态按配置门槛展示；
   - 待补清单顶部工具栏新增四态二级子筛选：【全部】、【未搜索】、【无合格资源/低做种】、【部分已推】、【接口失败】，支持快速定位需人工决策的剧季；
   - 卡片增强展示上次检索诊断摘要（`last_run.summary_text`），一眼看清种子筛选与决策原因。
4. **全矩阵自动化测试验证（`tests/test_manual_actions.py` + 前端契约审计）**：
   - 补充单季删源预检、正向执行、非真缺集 409 拦截、活跃下载拦截等单元测试；
   - 前端静态契约审计（`node tests/audit_frontend.js`）与逻辑测试（`node tests/test_frontend_logic.js`）100% 通过。

v2.5.29 重点落实《MediaFlow待复核清理模块需求与交互方案-v2.5.27.md》核心规范，彻底消除综艺先导特辑多版本误判与复核清理逻辑假死：
1. **季前先导特辑与特别篇 (E00/SP) 多版本识别解绑（`app/core/inspector.py` + `app/core/season_classifier.py`）**：
   - 彻底修复 `diagnose_season` 粗暴统计全集号导致将 `[0]` 误判为正片重复的缺陷，严格限定正片重复判定为 `regular_duplicates (>=1)`；
   - 确立“正片集齐大于一切”：只要正片 1..total 全部就绪且无正片重复，无论本地存在 1 份还是多份季前特辑/特别企划（如《中餐厅》S06 的正规先导片 E00 与特别企划 SP01），均直接判定为 `archive_ready`（附带第 0 集先导特辑/特别篇，归档时智能移入 Season 0），从源头上杜绝错入清理模块与假死卡死；
   - 五模块分类器 `season_classifier.py` 严格保障 `archive_ready` 优先级，禁止仅因集号 0 导致逆流回 `review` 模块。
2. **复核清理引擎特辑资产绝对保护（`app/core/review_engine.py`）**：
   - 增加 `SPECIAL_E00_REGEX` 严格匹配先导特辑与特别篇，将集号 0 或先导文件与正片 1..total 分组彻底解耦，独立归入 `extra_files` 保护资产；
   - 保证任何情况下均 100% 保护留存先导特辑与特别篇资产，严禁误作为残卷淘汰，清理计划明确展示留存理由并在归档阶段自动分流至 `Season 0`。
3. **前端待复核清理模块与预览交互全面优化（`frontend/index.html`）**：
   - 首页卡片规范化：卡片主数单位统一为“季”（以作品季为聚合基准），副行统一说明“全季已齐，存在可清理的重复正片”，消除“处需清理”等模糊概念；
   - 弹窗呈现升级：清理预览弹窗将保留文件清晰分为“正片最优保留”与“独立受保护资产（先导特辑/特别篇）”，若无冗余正片时给出友好齐备说明；
   - 移除违背规则的【忽略缺失强制清理】按钮，修正批量清理弹窗提示文案，消除硬编码假数据。
4. **单元测试与回归套件健全（`tests/test_cmctv_and_specials.py`）**：
   - 新增 E00 多版本诊断可归档、E00 多版本五模块分流至归档、清理引擎双 E00 文件 100% 保护留存等测试用例，全套测试绿灯通过。

v2.5.28 重点落实异常剧集第一性原理重构、消除“系统跟踪”伪常驻心智、并彻底修复待确认归档目标多目录矩阵渲染异常：
1. **多目录组覆盖对照矩阵与“查看目录”全面排查与彻底修复（`app/core/directory_governance.py` + `frontend/index.html`）**：
   - 彻底修复 `enrich_directory_groups_from_db` 中 `arc_parent_by_show` 变量未初始化导致 500 崩溃的 `NameError` 隐患；
   - 彻底消灭全局跨剧季度严重污染 Bug：修复 `build_group_coverage_matrix` 中未限定当前组记录的问题，严禁将全任务所有剧集的 S00~S49 季号无差别塞入当前组；经修复后《乘风》等 33 组待确认条目从 40+ 异常空季精准恢复为真实涉及的 S06、S07；
   - 统一前后端行契约：修复前端 `index.html` 直接将按季分组数组当作行对象读取导致所有单元格为 `undefined`、空路径、候补目录的严重显示异常；全面支持逐路径、逐季覆盖与缺号对照表；
   - 自动化验证 33 组待确认目录组 101 行矩阵记录 100% 校验通过，跨剧污染率为 0。
2. **异常剧集概念重塑与三分类落地（`MediaFlow异常剧集模块需求与交互方案-v2.5.27.md` + `frontend/index.html`）**：
   - 从第一性原理出发，确立 MediaFlow 离散快照与即时一次性操作定位，彻底废除“系统跟踪”这一暗示长周期维持的修辞，重塑为客观时点结论「证据待决 · 安全保留」；
   - 异常剧集全面落地三分类：`需你决定`（优先展示）、`归档已齐可清源`、`证据待决 · 安全保留`，消除用户认知焦虑；
   - 修复前端二级标签切换函数 `switchAnomalyTab` 调用未定义函数及状态过滤失效的问题；
   - 首页卡片副行精准展示“需决定 N · 待决 M · 清源 K（涉及 G 组待办）”。

v2.5.27 重点治理压制组特典误杀、清理预览与初检信息割裂、以及先导特辑 (E00) 智能分流特别篇 Season 0：
1. **清理引擎压制组特典误杀彻底修复（`app/core/review_engine.py`）**：
   - 彻底修复 `episodes_from_name` 中粗暴的特典正则缺陷，增加严格词边界 `(?![a-zA-Z0-9])` 与右分隔符，杜绝将国内主流影视发布组 `CMCTV`、`CMCT`、`PreviewX` 等错误识别为广告特典 (CM)；
   - 确立正片最高优先级保护：凡文件名中带有明确 `SxxExx`、`Exx` 等正片编号（>=1）的文件，坚决禁止被任何特典过滤规则作废；
   - 解决《百万秘宝攻防战》S02（第 7、8 集）与《青春环游记》S05（第 11、12 集）在清理引擎中被误判为“缺失”，导致安全熔断触发、“清理预览显示无需清理任何文件”而与初检结论严重冲突的问题；
   - 补充 `EXTRA_REGEX`：将先导片、超前企划、`E00`、`SPxx` 特辑纳为绝对受保护花絮资产，冗余清理时坚决不误删；
2. **季前先导特辑 (E00) 智能识别与归档分流至 `Season 0`（`app/core/inspector.py` + `app/api/archive.py`）**：
   - 初检解绑：当正片 1..total 全部就绪且无重复版本，即使本地多出集号 `[0]`（如 `SxxE00`、先导片），不再机械阻断整季流转，而是判定为 `archive_ready`（附带第 0 集先导特辑，可归档）；
   - 归档智能分流：在归档执行通道中新增 `_migrate_specials_to_season_0` 管道，自动将源季中的先导片视频及其伴生刮削文件（`.nfo`、`.jpg` 等）智能迁移至媒体库对应的 `Season 0`（特别篇 Specials 目录）；
   - 正片纯净入库：先导片移出后，源端正片整季干净归档至 `Season X`，实现媒体库 Emby/Jellyfin 正片与特别篇 100% 规范刮削，免除用户手动整理负担；
3. **前端动作按钮语义精准分流（`frontend/index.html`）**：
   - 修复待复核清理卡片动作按钮一刀切缺陷：仅当确实存在同集重复版本时才挂载【清理冗余】与【清理预览】；
   - 若不存在重复集（仅有待核实项或未定项），动作按钮精准展示为【查看依据】，彻底消除无重复集却提示“清理冗余”的幽灵按钮；
4. **自动化测试套件完善（`tests/test_cmctv_and_specials.py`）**：
   - 新增 CMCTV 压制组解析免误杀、纯特典过滤、E00 诊断归档、E00 存在重复集保护、CMCTV 完整版本优选与残卷淘汰等测试用例，全量 5/5 测试通过，回归测试全部全绿。

v2.5.26 重点落实综艺节目编号自动核验与免人工打扰分流（基于《MediaFlow综艺编号自动核验与免人工处理方案-v2.5.25-2026-11-14.md》）：
1. **重构分段/期数自动核验决策器（`app/core/segments.py`）**：
   - 彻底破除脆弱的文件名全字符模板依赖，模板归一化剥离分辨率/编码/压制组标签，全面支持跨 1080p/2160p 正片合法序列组合（如《亚洲新声》S01）；
   - 正片与衍生版本精确隔离：精准识别加码/Plus/投递/纯享/陪看/日记/EX/AI档案/E00等衍生版本，独立隔离留存，杜绝污染正片总集数，严禁依靠衍生文件判定正片已齐（如《偏爱之恋》S01）；
   - 建立双重解释核验模型：整期期号解释（1..total）与分段流水号解释（1..N）并行互证。当两种解释下均确实缺失相同的期数时，精准判定为真缺集待补（`period_missing`，如《令人心动的offer》S07 缺 8, 9, 10），仅推送确实缺失的期号；
   - 彻底铲除“请打开同一版本的样片，确认一集包含整期还是其中一段”骚扰提示，争议或待定条目在异常模块内客观标注“系统跟踪，无需操作”；
2. **两端覆盖分别核验（`app/core/inspector.py`）**：
   - 源端与归档端分别独立计算覆盖情况，避免将两端文件简单混加掩盖独有内容；在 `evidence["period_evidence"]` 中完整记录两端覆盖证据，有独有衍生版或未定文件时不开放整目录删除；
3. **前端降噪与折叠分组呈现（`frontend/index.html`）**：
   - `anomaly` 异常剧集模块支持“需人工查明”与“系统跟踪，无需操作”二级视图分流，单列跟踪项数量，消除用户认知负担；
   - 系统跟踪条目呈现静默状态徽章，不挂载任何误导性操作按钮，批量复选框自动置灰保护；
4. **测试与保障**：
   - 新增 `tests/test_segments_auto_verify.py`，全量覆盖真实案例场景（跨清晰度、衍生版隔离、双重确认缺失、分段齐全）；全部测试及前端静态审核 100% 通过。

v2.5.25 修正停止请求竞争写入导致的状态滞留，提前结束在途作品资料查询，减少进度页面重复渲染。

v2.5.24 重点落实初检五模块互斥分流与操作纠错（基于《MediaFlow五模块互斥分流与操作纠错方案-v2.5.23-2026-11-14.md》）：
1. **解决切换页签卡片残留与前端抛错（`frontend/index.html`）**：
   - 修复 `renderEpisodesList` 中局部变量作用域丢失引发的 `ReferenceError: isAnomaly is not defined`，消除渲染中断导致的旧分类卡片残留假象；
   - 切换分类时立即清空渲染容器与复选框选择，并在渲染主循环外层增加全局 `try...catch` 容错卡片保护，彻底根绝旧卡片残留；
2. **卡片按钮全面纠偏与防呆门禁（`frontend/index.html` + `app/api/archive.py`）**：
   - 真缺集待补：彻底移除“删除源端”（不得提供整剧删除入口），移除“清理预览”，仅保留补缺与详情；
   - 齐全可归档：仅保留“一键归档”与“详情”，无删除按钮、无清理预览；
   - 待复核清理：仅提供“清理预览/冗余”与“详情”，无一键归档按钮；
   - 连载留源：仅展示“连载中，文件已留在源目录”只读提示与详情，移除批量与清理按钮；
   - 异常剧集：承接目录组确认、“已手动处理”与未收录项的“删除源端”，无批量归档；
   - 后端门禁加固：在 `/api/archive/delete-source-show` 中增加拦截，对真缺集待补或非未知元数据的条目严禁整剧物理删除源端；
3. **作品季维度唯一主待办互斥归并机制（`app/core/season_classifier.py` + `app/services/gap_fill_tracker.py` + `app/api/tasks.py`）**：
   - 展示单位定义为“作品季” `(tmdb_id, season_number)`，同一作品季无论存在几个物理目录，在初检主界面只显示 1 处主待办卡片；
   - 严格按优先级（异常 > 连载 > 缺集 > 清理 > 归档）短路互斥判定唯一归属，选出 1 个主记录代表作品季展示，关联物理目录信息挂载于 `associated_records` 并在卡片与弹窗中透视展示；
   - 消除“缺集兼重复”时两个物理目录分别落入待复核与待补缺互相打架的现象，缺集属实优先补齐；
4. **目录组入口迁移至「异常剧集」与数学不变量闭环（`frontend/index.html` + `app/services/gap_fill_tracker.py`）**：
   - 将目录组唯一确认入口与面板从“待复核清理”迁移至“异常剧集”，与多目录待核实语义严格对齐；季卡跳转定位同步更新；
   - 右上角计数规范：异常剧集显示 `X 季异常 · Y 组待确认`，待复核清理仅显示 `X 处需清理`；
   - 统计数学不变量：五模块唯一季数相加严格等于待处理作品季总数，目录组数绝不与季数混加；
5. **配套自动化测试套件更新（`tests/test_season_classifier.py` + `tests/test_frontend_logic.js`）**：
   - 新增作品季唯一主待办互斥归并与数学不变量单元测试；
   - 更新前端逻辑与卡片渲染契约测试全部 PASS。

v2.5.23 重点落实初检提速与停止状态一致性保护（基于《MediaFlow初检提速与结果一致性优化方案-v2.5.22-2026-11-14.md》）：
1. **停止状态一致性与旧结果保护（P0 级修复，`task_service.py` + `tasks.py` + `inspection.py`）**：
   - 停止请求引入 `stopping` 优雅过渡态，后端保存与落库完成前不提前标记终态；
   - 零产出中止保护：当任务在中途或目录发现阶段被停止导致本轮产出为 0 时，严禁清空数据库中已有的历史季记录与目录组，完整保留上轮已发布的季明细与汇总快照；
   - 部分完成安全合并：任务部分完成中止时，仅更新已扫描剧目范围，未扫描范围的已有历史季记录完好留存；
   - 异常事务安全回滚：发生异常时先回滚当前事务，再用独立事务记录 failed，防止脏写；
2. **初检性能提速四项组合拳（`inspector.py` + `identity_resolver.py`）**：
   - 按需拉取分集详情：底层查询仅对当前所需季（`needed_seasons`）请求 `get_tmdb_episodes` / `fetch_season_detail`，其余季仅保留摘要，长寿多季剧分析大幅提速；
   - 目录发现结果复用：`_discover_shows` 列出的目录项在剧目发现时挂载至 `entries` 并在 `_inspect_single_show` 中直接消费并释放，消除 350+ 次重复的 `list_files` 调用；
   - 任务内共享 TMDB ID 媒体服务器（Emby）核查结果：将 `task_ms_cache` 提升至任务级，同一任务同 ID 别名目录仅核查一次 Emby；
   - 跨任务元数据缓存复用与 TTL：完结季设置 7 天 TTL，连载季设置 1 小时 TTL，过期自动重算，有效时直接命中缓存；
3. **前端去伪存真与平滑交互（`frontend/index.html`）**：
   - `selectTask` 只要任务存在已发布结果（`completed` / `stopped` / 总数 > 0）均正常加载明细与目录组，杜绝“stopped 有数字无列表”假象；
   - 细化无记录空态显示，明确区分“本轮尚无已分析剧季”、“该分类无条目”、“明细加载失败，可重试”；
   - `triggerStopTask` 平滑等待后台轮询完成，状态提示支持 `stopping`（显示保存中进度条与文案）。

v2.5.22 重点落实异常剧集自动核查与多目录逐季覆盖安全清理：
1. **初检主链路自动打通 Emby 媒体服务器分集核查（`moviepilot` + `inspector`）**：彻底取代卡面手动点击。对带 TMDB ID 且正片为 0（如仅剩 NFO 的空壳目录）或正片有缺失的目录，初检时自动远程核查 Emby。若 Emby 全无直接转入「真缺集待补」；若 Emby 部分收录则精准扣减已收录集仅补差集（如 1–8 集已在 Emby 中则仅补 9–12 集）；若各端并集已齐全则从待补清单移出并明确标注文案，无需人工反复探测；
2. **多目录组展开渲染逐季覆盖对照表与安全门禁矩阵（`directory_governance` + `tasks` + `frontend`）**：在展开已确认目录组时，按季度直观展示源端物理路径、归档目标路径、正片覆盖范围、缺号情况及可清理判定（如 `可删除（已完全覆盖）` / `不可删除（归档目标自身缺失）`）；
3. **单季安全覆盖清理严密门禁（`tasks.py`）**：提供 `POST /api/tasks/{task_id}/directory-groups/{group_id}/clean-source-season` 接口，执行严格物理安全校验：必须已指定归档目标、选定归档目标自身必须单独全季齐全（1..total）、归档目标必须完全覆盖源端现有集数，且源端独有的外挂字幕自动安全迁移至归档目标后，才允许物理删除源端单季目录，防止任何误删；
4. **前端交互降噪与去伪存真（`frontend/index.html`）**：清洗历史数据中无意义的引导文案（如“想保留这些内容可直接标记已手动处理”）；移除异常卡片上的冗余主按钮（“查 Emby 转待补”与“处理说明”）；将卡面外层“人工映射”收纳进“详情”弹窗，界面保持极简紧凑；
5. **修复目录组重算 500 与异步 Session 属性懒加载隐患（`directory_governance.py`）**：解决 SQLAlchemy 异步刷新下读取 ORM 属性可能抛出的 `MissingGreenlet` 异常，保证批量重算与目录组序列化高可靠性。

v2.5.21 重点治理同作品多目录组重复展示，将处理入口统一收口于「待复核清理」：
1. **多目录确认入口唯一收口于「待复核清理」（`frontend/index.html`）**：彻底解决跨分类切换时共用面板全量平铺霸屏问题；在「待复核清理」内提供可折叠的「待确认归档目标」独立专区，与逐季重复清理彻底分开计数（如 `0 处需清理 · 33组待确认`），且目录组卡片不参与“全选清理冗余”批量勾选；
2. **「真缺集待补」等其他分类隐藏大容器并支持季卡跨页精准定位（`frontend/index.html`）**：在真缺集、连载留源等分类中彻底隐藏整批目录组面板，使无待补季的作品不再错误出现；对确实关联待确认组的季卡展示「归档目标待确认 · 查看目录」徽章，点击无缝切换至待复核清理并平滑滚动高亮展开对应卡片，顶部提供「返回原清单」便捷按钮；
3. **支持待处理/已处理分栏查看与折叠收起**：默认紧凑展示待处理组，支持一键切换查看已确认或有意共存的已处理历史，并可在单组卡片内展开查看多路径明细与覆盖季集信息。

v2.5.20 重点打通 0 视频 NFO 空壳的 Emby 媒体服务器联动核查与直转真缺集待补：
1. **0 视频 `[tmdbid=...]` 空壳目录 Emby 联动核查与自动分流（`moviepilot` + `inspector`）**：当源季目录 0 个视频文件（无子目录、如仅剩 `.nfo` 等附件）、目录带有明确 `[tmdbid=...]`、已取得正式完结季集数且归档库未找到对应正片时，自动调用 MoviePilot 实时接口 `/api/v1/mediaserver/exists_remote` 探测 Emby 入库状态；若确认 Emby 同样 0 集，直接归入「真缺集待补 (`download_needed`)」，若 Emby 已有剧集或接口不可达则安全保留在 `archive_check` 并注明原因；
2. **历史异常卡片一键「查 Emby 转待补」与详情核查展示（`frontend/index.html`）**：为历史已扫 0 视频带 TMDB ID 的异常卡片增加一键 `查 Emby 转待补` 按钮，实时核查后原位转入「真缺集待补」或展示 Emby 已存集数，并在详情弹窗显示媒体服务器核查回执。

v2.5.19 重点优化多目录确认交互体验与无冲突详情降噪：
1. **同一 TMDB 多目录确认改为单选勾选并关联 TMDB 页面默认推荐（`directory_governance` + `tasks` + `frontend`）**：废除繁琐的纯手工文本框输入，改为展示归档库现有目录 / 按源端目录映射生成的目标候选单选列表（保留可选自定义路径单选开关），并自动查询 `MetadataCache` 与 `matched_work` 在顶部高亮提示「TMDB 官网页面 (tmdbid=...) 当前显示名称」，默认勾选与 TMDB 页面当前正名一致的目标目录（兼顾新初检任务与历史已保存任务）；
2. **无归属冲突详情弹窗降噪（`frontend/index.html`）**：当季诊断仅存在重复版本/常规别名证据且不存在真实身份冲突拦截（`conflict.blocking`、冲突原因及集标题冲突均为空）时，不再误显示红色「识别证据与冲突拦截」警告框，改为中性参考卡「作品识别与别名参考（无归属冲突）」。

v2.5.18 重点消除外文发行名误报并建立同一 TMDB 多目录组级确认与安全门禁：
1. 外文发行名/双语前缀防误报与真错配保留（`identity_resolver` + `inspector` + `tmdb`）：严格落实判决优先级，当目录带有明确且有效 TMDB ID 且当前季已收录时，不因中韩日英译名、标点差异或同季多字幕组双语前缀触发 `identity_review` / `mixed_works`；接入并缓存 TMDB 英文译名与多语言别名展示证据（译名接口失败或缺失时安全降级不误报）；保留文件内显式冲突 `[tmdbid=...]`、未收录季真实错配（如 `Gravesend S08`）与短词重名（如 `Kingdom S06`）拦截；修复撤销单季映射时不按最新规则重估而盲目恢复旧误报的问题，并在任务详情页提供只读「重新评估本任务归属提示」与核算前后对比；
2. 同一 TMDB ID 多目录索引与组级确认门禁（`directory_governance` + `DirectoryGroup` + `archive`/`subscription_service`）：按同分类+已核实 TMDB ID 构建物理剧集目录索引（不因大小写/全半角/标点或未创建的计算目标路径误报，也不跨 TMDB ID 混淆）；同侧出现 ≥2 个物理目录（如 `307478`）或双库同 ID 异名目录合并生成 1 张组级复核确认卡（不按季刷屏），未确认目标或有意共存前统一暂停自动归档、冗余清理、「删除源端（本季）」、整剧删除及退订联动清理；确认本身绝不自动移动/删除文件，并在目录新增第 3 目录、目标消失或 ID 变更时实时自动失效并重新提示（可通过 `MF_ENABLE_MULTI_DIR_GOVERNANCE` 开关控制）。

v2.5.17 重点落地作品身份/季号错配核对与批量补缺持久化闭环：
1. 作品身份冲突与跨条目季号核对（`identity_resolver` + `season_mappings.json`）：区分发布组线索触发的 `identity_review` 冲突与脱壳目录 `not_listed`/`unknown`（拒绝豆瓣错配小季）；短标题重名（如《王国》）严格阻断清理/归档/补缺且绝不自动改绑，仅允许单季可逆人工映射并保持其余季口径完全独立；内置与人工可扩展跨条目拆条映射（如《极地恶灵 S03》`75191/S03 <-> douban:36768839 <-> tmdb:323903/S01`），打通双库别称取证与映射后补缺过滤错剧；显式区分 `fetch_failed` / `no_candidate` / `episodes_tba` / `not_listed` 元数据失败态并复用 `MetadataCache` 已核实快照；同目录混部作品拦截为 `mixed_works`，新增只读 `/recalculate`（完整保留 `manually_handled`）；
2. 批量补缺完成刷新与真实待补清单持久化（`gap_fill_episodes` + `gap_fill_season_runs`）：推种前先落盘 `intent_submitting` 并立即持久化脱敏回执（严禁存储 `passkey/authkey/token`）；按真实未受理集逐集部分扣减，支持默认“真缺集待补”与同页“已推送待入库”视图切换；覆盖 `submitted_unverified` 超时锁与 `aborted_unstarted` 中止标定，支持一键“核对入库”（联合 MP 队列/整理队列/下载与转移历史 + CD2 双库实物核对，已入库收口、已删种无文件退回待补），重检保留同一身份推种记忆并隔离改绑身份，“完成并刷新”直接读取后端持久态而不重推或串任务。

v2.5.16 重点重构 MoviePilot 补缺选种、默认站点扩展与整季安全回退机制：
1. 做种同档内省容量优先：以本轮最高做种数 H 计算同档边界 `H - seeders <= max(1, floor(H * 10%))`，同档内严格按实际需下载总字节升序选种，大小为零或空值视为未知排在已知大小之后；支持跨站同种去重（保留可用站点来源），多集补缺采用 Pareto 剪枝与有界搜索优先最大化覆盖再比总字节（连集包容量仅计一次）；
2. 将“天空”“观众”自动纳入补缺默认搜索范围：动态从 MP 读取默认索引配置 `IndexerSites` 与站点状态（禁止写死 ID），仅将已启用有效站点合并并一致传入 TMDB 精确搜索、标题回退与整季补搜；当 MP 默认为空代表全部站点时保留全部范围，读取失败不缩窄范围并标明原因；
3. 散集补不全时安全回退整季包并保护已有集：合格散集能补齐时优先散集；存在未覆盖缺号且无同季活跃下载重叠时，经文件清单、完整分集表或显式全集说明严格核验 `1..total_episodes`（拒收仅标 `S03`、缺段综艺或未含全集资源）后触发最多一次整季补搜与整季提交；提交前仅清理真实缺号的明确冲突整理记录，绝不传 `episodes=None` 清空已有集历史，提交超时先核查 MP 下载队列防止重复推整包。

v2.5.15 重点落实批量一键归档加速、完成判断修正与安全并发机制：
1. 增量合并完成条件修正（P0）：显式区分“读取成功且为空”与“读取失败”。当读取源端失败时，记为待核实，保存已处理文件并安全保留源季，坚决杜绝误标已归档或误删源目录；
2. 杜绝盲目删除非视频资产（P0）：严禁仅凭同名盲删源端字幕/海报/NFO，默认两端保留并列出冲突，未知附件严格留源；
3. 归档写入统一启用跳过同名策略（P0）：整季移动、单文件增量移动及公共资产迁移统一使用 `skip_existing=True`，杜绝同名覆盖；
4. 目标多候选安全熔断（P0）：当目标库匹配到多个候选季目录时安全停止，展示候选路径转入人工复核；
5. 路径规范化红线（P0）：写入前规范化源、目标及父路径，拒绝相同或互相包含的路径，严密保护平铺单季；
6. 剧级后端互斥与父目录快照复用（P1）：引入剧目级规范化路径互斥锁，同剧多季串行化并复用父目录与季名列表快照，剧根空壳检查合并在该剧全部所选季处理完毕后安全执行一次。

v2.5.14 重点落地批量冗余清理加速与 MoviePilot 补缺优雅中止机制：
1. 批量冗余清理剪除重复网络强读，改为单次实物重读做双向核验，遵循主视频优先、伴生文件严格从属的安全删除顺序；
2. 批量流水线引入独立批次会话隔离（Session Isolation）与 AbortController 网络层熔断，中止时瞬间中断在途请求，消除永久转圈伪死锁并实时解禁弹窗；
3. 严格保障各类季数与总选定季数的数学不变量（成功+暂缓+取消+失败≡总季数），单季多种子按 1 季成功结算；
4. 后端引入 MoviePilot 活跃下载队列 30 秒短时 TTL 快照复用，并建立本地已受理待确认清单（`_recently_submitted_tasks`），彻底杜绝并发推送时的重复提交。

v2.5.13 按实际缺号精准检索补缺，支持非分段标记容错与批量补缺状态分类。

当前联合清理以已初检、能唯一关联到订阅作品及季的独立源季目录为依据。共享目录、无法定位或含子目录的情形保留手工核对入口。字幕及元数据保留，源季目录不自动删除。MoviePilot 搜索接口没有返回完整站点健康信息时，搜索未命中会标注“站点完整性未知”。


## 发布与恢复规则

- 应用版本以 app/config.py 的 VERSION 为准，首页由后端注入版本。更新 README、版本记录、需求文档与回归测试后再发布附注标签。
- 主仓 hailanbb/mediaflow 使用 master 和根目录源码。镜像 hailanbb/media-tools 使用 main，保留 mediaflow-win 与 mediaflow-docker 两个目录。两仓提交哈希独立，按同名标签核对。
- 运行数据、私有配置和日志不随发布分发。升级与降级按 [恢复手册](RECOVERY.md) 操作。历史版本与旧仓库结构查询 [版本索引](VERSIONS.md)。
