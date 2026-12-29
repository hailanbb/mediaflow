# MediaFlow 系统配置与网盘实盘治理下线需求与交互方案（v2.6.40）

> 适用版本：`v2.6.40` · [返回需求总索引](README.md) · [项目首页](../../README.md)

## 1. 概述与入口位置

自 `v2.6.40` 起，左侧导航第三分组由原「网盘实盘治理」替换为独立的 **「系统配置」**（无需先选择或创建任务即可进入），统一承接以下 4 个分区：

1. **外部服务**：管理 CloudDrive2（CD2）、MoviePilot（MP）、TMDB、豆瓣主备通道与 NeoDB 的连接参数、隔离只读草稿测试、热生效保存与一键恢复上一版。
2. **补缺站点**：作为动漫 / 非动漫补缺站点优先级与启停规则的唯一编辑入口（原工具栏独立弹窗移除，保留「补缺站点」快捷跳转按钮）。
3. **开放 API**：在线签发、启停、配置终态 Webhook 与删除 `/api/open/v1` 开放 API Key，支持每把 Key 单独设置权限，环境变量来源只读。
4. **接口状态**：独立展示上半区「外部服务连通状态」与下半区「开放 API 近 15 分钟进程运行统计 + 全库工单/检索作业只读快照」。

同时，原内部「实盘目录与清理审计」入口、任务目录对账条及 8 条内部实盘账本 HTTP 接口正式下线（返回 `404`）；剧季卡片的 **「预览外层收尾」** 保留并解耦为独立原生 `<dialog id="showRootCleanupDialog">`，且后端强制校验请求必须绑定真实业务剧季记录或任务范围。开放 API `/api/open/v1/directory-ledger`、`/anomalies` 及 `GET /api/tasks/audit/orphan-directory-groups` 保持兼容不变。

---

## 2. 外部服务热配置与安全护栏

### 2.1 覆盖存储与白名单
- CD2 / MoviePilot / TMDB / NeoDB 配置保存在 `${MF_DATA_DIR}/service_overrides.json`（豆瓣继续沿用 `${MF_DATA_DIR}/douban_gateway.json`），采用同目录临时文件 + `fsync` + `os.replace` 原子写入，并配跨进程文件锁。
- 严格白名单字段：`cd2_url`、`cd2_token`、`mp_url`、`mp_token`、`tmdb_api_key`、`neodb_enabled`、`neodb_base_url`、`neodb_timeout_seconds` 及豆瓣反代/Cookie/冷却秒数；**业务网盘根路径**（`source_root`、`archive_root`、`library_root`）仅只读展示，禁止在网页端改写。
- **显式清空与恢复继承**：清除 `tmdb_api_key` 会显式落盘 `""` 并优先于环境变量和代码内置默认值（切换为 MoviePilot 代查），进程重启后保持生效；点击「恢复继承」移除本地覆盖键并回落至环境变量或代码默认值。

### 2.2 隔离测试、任务并发锁与回滚
- **隔离只读测试**（`POST /api/system/settings/services/{service_id}/test`）：不写盘、不污染全局健康缓存与 NeoDB 限流退避；CD2 同步校验 3 个业务根路径的只读可读性（仅返回 `readable / not_found / permission_denied / timeout / not_configured / not_tested` 状态，绝不返回文件列表、不自动建目录）；TMDB 直连 Key 校验失败绝不按 MP 代查记为成功。
- **防凭据泄漏**：变更 CD2、MoviePilot 或豆瓣反代 URL 时，禁止沿用旧令牌发往新目标（返回 `400 TOKEN_REQUIRED_ON_URL_CHANGE`），必须重新输入、明确清除或恢复继承；拒绝内嵌账号密码的 URL。
- **运行中任务守卫**：当存在运行中初检任务时，与任务启动共用临界区，仅阻断归一化后实际发生地址变化的 `cd2_url` 或 `mp_url` 修改（返回 `409 TASKS_RUNNING`）；单改令牌以及修改 TMDB、豆瓣、NeoDB 均放行。
- **热生效与恢复上一版**：保存后原子重载并核验生效值、失效受影响的运行缓存并推进服务代次（防晚到旧探测覆盖新结果）；页面立即触发定向复测，若复测异常会提示「已生效，但连接异常」并提供「一键恢复上一版」按钮。

---

## 3. 补缺站点收口与实例碰撞保护

- 工具栏「补缺站点」快捷按钮位于「核对入库」右侧，点击直达「系统配置 → 补缺站点」，点「返回原任务 / 返回原位置」可恢复滚动位置且不自动触发搜索。
- `gap_fill_site_rules` 表新增 `mp_origin` 字段（启动自动幂等迁移）：
  - 当 64 字符截断后的 `instance_key` 命中已存记录但完整 `mp_origin` 不同时，标记 `instance_collision=true`，阻断静默覆盖，需人工核对后勾选确认重绑（`confirm_rebind=true`）方可保存。
  - 首存与并发保存统一执行乐观锁（`expected_version` / `is_initial_save`），冲突返回 `409` 且前端保留用户草稿。
  - MoviePilot 离线导致站点目录不可验证（`catalog_verified=false`）时，仅展示最后已保存规则，允许将类别切换为「暂停」，禁止盲目覆盖启用态规则。

---

## 4. 开放 API Key 管理与访问控制

### 4.1 端点与格式兼容
- 内部管理端点（仅受内部管理员策略保护，不纳入 `/api/open/v1`）：
  - `GET /api/system/settings/open-keys`（支持 `?request_id=...` 断网查验是否已生效，绝不回显明文）
  - `POST /api/system/settings/open-keys`（HTTP `201`，附带 `Cache-Control: no-store`，仅本次返回 32 字节随机明文 Key，落盘只存 SHA-256 摘要）
  - `PATCH /api/system/settings/open-keys/{key_id}/state`（一键启停）
  - `PATCH /api/system/settings/open-keys/{key_id}/webhook`（编辑终态回调 URL 与 HMAC-SHA256 密钥；变更 URL 须重新输入或明确清除旧密钥）
  - `DELETE /api/system/settings/open-keys/{key_id}`（永久移除并记入退休 ID 列表防止复用）
- 兼容 `MF_OPEN_API_KEYS_FILE` 自定义路径以及数组/对象两种 JSON 结构；写盘前自动固定存量缺 `key_id` 条目，避免删除造成编号漂移；环境变量注入的 Key 标记「环境变量只读」，与环境同 ID 的文件条目标记「被遮蔽只读」。

### 4.2 访问控制说明（v2.6.42 调整）
- 自 `v2.6.42` 起，已移除启用开放 API Key 后对内部网页/管理路由的来源 IP 白名单严格隔离拦截（`403`）与首把 Key 防自锁拦截（`409 ADMIN_LOCKOUT_RISK`）：从局域网、Docker 网桥或反向代理地址可直接生成、启停与删除开放 API Key，不影响网页管理面访问。
- 如需保护内部管理面，可配置全局 `MF_AUTH_TOKEN`（开放 API Key 仍不可用于访问内部接口），或在 Nginx / Lucky 等反向代理层启用认证。
- 停用或删除最后一把启用中的开放 Key 后，`/api/open/v1` 自动回归 `503` 关闭态。

### 4.3 终态通知、整剧工单策略与内部核处（v2.6.46 / v2.6.47）

- 启用推送需要固定接收地址和签名密钥。提交时锁定目标，终态时重新检查权限、有效期和地址。仅尝试投递一次，不跟随重定向。密钥缺失或推送失败时请主动查询结果。
- 自 `v2.6.47` 起，支持在 **系统配置 → 开放 API** 为具备 `issue:submit` 权限的文件来源 Key 配置 **工单策略**（`PATCH /api/system/settings/open-keys/{key_id}/issue-policy`）：可选传统单季模式（`legacy`）、**整剧核查 · 兼容现版 cd2spect（`show_tree_compat`）** 或整剧正式模式（`show_tree_strict`），显式绑定允许核查的 TV 路径前缀与存储域，并默认保持全部受控自动动作关闭（纯只读核查）。
- 在 **系统配置 → 接口状态 → 待核处的外部工单** 支持按粒度与存储域筛选并点击 **查看或刷新工单**。整剧工单按剧根与分季展示核查明细、覆盖度与核实后的双端路径，支持只读 **重新核查**（不新建外部工单、不操作文件）与附带乐观版本检查的 **填写结论**（并发冲突返回 409 并保留草稿）。
- 详见 [开放 API 接入与交互方案（v2.6.48）](MediaFlow外部系统开放API需求与交互方案-v2.6.48.md)。

---

## 5. 接口状态监控面板

- `GET /api/system/settings/api-status` 返回四组独立数据：
  1. **外部服务状态**：复用共享健康探测元数据（CD2 / MoviePilot / TMDB / 豆瓣 / NeoDB）。
  2. **开放 API 总览**：挂载路径、文档开关、有效/启用/总数 Key、运行状态（`disabled / no_valid_keys / ready_no_requests / active`）、当前 `process_pid`、统计起点与近 15 分钟窗口汇总（空窗口 2xx 成功占比为 `null`，前端展示 `—`，绝不误报 `100%`）。
  3. **分接口调用统计**：基于 `OpenApiMetricsCollector` 纯内存 15 分钟轮转槽位 × 固定 18 个开放路由模板 + `UNMATCHED` 桶（排除 `/openapi.json` 与 `/docs`，零写盘、有界内存，提供 2xx/4xx/5xx 与 P95 延迟估算）。
  4. **全库业务快照**：外部异常工单 6 态计数（`queued / processing / pending_internal / resolved / rejected / failed`）与异步 PT 检索作业 4 态计数（`queued / running / completed / failed`，另行展示已完成但含部分查询失败的 `partial_failed_jobs`，不重复计入 `failed`）；数据库异常时优雅降级为「暂不可用」。
- 前端「接口状态」页签仅在当前处于该页签、页面可见且窗口聚焦时每 30 秒刷新，切离页签、隐藏页面或窗口失焦立即停表。

---

## 6. 独立「外层收尾」与下线核验

- 剧季卡片（如待复核清理中的「归档后剧集外层还有附件」或批次卡中的 `archived_pending_cleanup`）点击 **「预览外层收尾」** 直接打开 `<dialog id="showRootCleanupDialog">`：
  - 每次新预览立即递增版本号并作废旧计划，失败或取消全选时禁用确认按钮。
  - 执行阶段若发生断网或异常，立即作废当前计划且严禁自动重发，引导用户点击「重新预览核对」核实网盘最新状态。
- 回归与验收套件：
  - 后端验收：`tests/test_v2640_system_settings_and_decommission.py`、`tests/test_v2639_open_api_v1.py`、`tests/test_directory_ledger_audit_upgrade.py`、`tests/test_v2637_recheck_and_ledger_backend.py`
  - 前端验收：`tests/test_v2640_system_settings_ui.js`、`tests/test_directory_ledger_audit_ui.js`、`tests/test_v2612_ledger_ui.js`、`tests/test_v2637_cards_buttons_and_ledger_ui.js`、`tests/test_frontend_logic.js`、`tests/audit_frontend.js`
