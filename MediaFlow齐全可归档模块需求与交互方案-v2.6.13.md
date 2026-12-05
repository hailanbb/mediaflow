# MediaFlow「齐全可归档」模块需求与交互方案 v2.6.13

> **当前基线**　MediaFlow v2.6.13，2026-12-05。延续既有验收编号，新增 A33–A37（对应 `v2.6.13` 日韩动漫归档附件核查闭环专项 `C01–C10`）。

## v2.6.13 · 剧根公共背景刮削统一保全、同名差异零删源与只读复查收尾对齐（2026-12-05）

- **公共刮削附件分类单一事实源与背景图完整迁移（R1–R2）**　统一 `app/core/auxiliary_inventory.py`、`app/core/source_cleanup_assets.py`、`app/services/show_root_cleanup_service.py` 与 `app/api/archive.py` 的剧根公共刮削判定入口（`_is_known_show_public_asset` 直接委托 `is_standard_scrape_asset`）。在精确图片扩展名约束下新增 `background.<img_ext>`、`show4kbackground.<img_ext>` 与 `seasonXX-background.<img_ext>`（严禁 `*background*` 泛化匹配或放宽至视频／字幕／压缩包）。同时移除剧根顶层对 `is_disposable_legacy_aux_file` 的复用，未知 `.jpg/.txt/.nfo` 在触碰任何子目录前零写入阻断，杜绝将未识别背景图当作遗留辅助文件误删。
- **同名附件四级核验分流与差异冲突默认双端保全（R2）**　通过 `classify_root_attachment_pair` 将源剧根与归档剧根同名文件精确划分为：`missing_migrate`（目标缺同名且 `size > 0` → `move_file` 迁入并强读核对到达字节数）、`same_content_verified`（内容哈希一致）、`same_size_unverified`（无哈希仅字节数相同，预览与回执显式声明「同名同大小不单独代表内容相同」）及 `same_name_conflict`（字节数或哈希不同，如《冻牌》`tvshow.nfo` 源 `2,581B` vs 归档 `2,577B`）。默认 `conflict_policy="preserve_both"` 支持先将缺失公共附件补齐至归档剧根，同时双端完整保留冲突副本、不覆盖目标、不默认删源，维持可见待办；在收尾预览弹窗切换策略将自动重新请求新 `plan_id` 令牌。
- **`POST /api/archive/reconcile` 只读复查分离与五处状态同步（R3）**　修复点击「复查收尾」返回 `outcome="archived_pending_cleanup"` 时误将 `SeasonRecord.status` 写为终态 `archived`（导致《冻牌》从待办隐藏）的缺陷。只要源剧根仍存在待核验附件，`reconcile` 严格保持只读检查（零私自搬图、零删源），将状态写回或保持为可见 `already_archived`（`source_root_followup=True`、`root_cleanup_state="root_cleanup_pending"`，完整保留原 `evidence_json` 证据字段），同步更新 `DirectoryCleanupAudit`、`SourceDirectoryLedger` 与批次 `archive_receipt`（`GET /api/archive/last-batch/{task_id}`），并在前端引导打开最新剧根收尾预览。
- **对账证据收紧与规则版本／双端快照门禁（R4）**　`reconcile` 按 `created_at DESC, rowid DESC`（而非随机 UUID）读取最新归档日志；源季仅在明确 `NOT_FOUND` 且父目录强读核实不存在时才判为已移走，读取超时或异常一律返回 `archive_unverified`；严格校验 `planned_files` 全量在目标季到位。归档预检与剧根收尾计划均写入 `attachment_rules_version = "v2.6.13"` 并保存归档剧根附件快照，旧版令牌或预览后双端附件漂移立即阻断并要求重预览。

| 验收 | 操作与预期 |
|---|---|
| A33 | 源剧根含 `background.jpg`、`show4kbackground.jpg` 且归档缺同名时，预检与收尾均识别为标准公共刮削并迁入归档剧根；含 `custom_photo.jpg`、`background.mkv/.srt/.zip` 或 `.!qb` 时零删除阻断（专项 `C01 / C04`）。 |
| A34 | 同名 `tvshow.nfo` 或图片字节数不同（如 `2581B` vs `2577B`）判为 `same_name_conflict`，默认补齐其余缺失图后保留双方不覆盖、不删源；无哈希同名同大小标为 `same_size_unverified` 并支持策略切换重出新计划（专项 `C02–C03`）。 |
| A35 | 对含残留剧根附件的记录（含曾被误标 `archived` 的《冻牌》）调用 `POST /api/archive/reconcile`，保持网盘零改动，恢复 `already_archived + source_root_followup=True` 并同步目录审计、实盘账本与 `last-batch` 回执（专项 `C05–C06 / C09`）。 |
| A36 | 源季读取超时、父目录仍见源季、`planned_files` 未全量到位或旧 UUID 日志干扰时，`reconcile` 返回 `archive_unverified / partial_archived` 绝不误标 `archived`；旧规则版本令牌或归档剧根快照漂移均拒绝执行（专项 `C07–C08`）。 |
| A37 | 日韩动漫 5 剧根 53 附件（`47` 缺同名 + `5` 同名同大小 + `1` 同名异大小）全量回放：默认执行安全清退 4 个无冲突剧根并为《冻牌》补齐 3 张缺图保留冲突（`88 完成 + 1 待收尾`），显式确认冲突策略重新预览执行后 `89 季` 全部收口且父目录强刷为零（专项 `C10`）。 |

## v2.6.12 · 分段保留版本归档与同剧多季归档外层自动收尾闭环（2026-12-05）

- **保留全部版本归档（`preserve_versions`）打通剧根自动收尾**　修复分段综艺 `period_ready` 走 `preserve_versions` 整季迁出后永久跳过剧根收尾的问题。单季迁出且源剧根已无其他季与视频时，自动将缺失公共刮削资产（`tvshow.nfo`、`poster.jpg`、`fanart.jpg`、`logo.svg` 等，`size > 0`）补齐至归档剧根、原地销毁同名同大冗余与临时垃圾、删除空源剧根并强刷父目录核减实盘目录数。
- **同剧多季同批归档 `show_root_plans` 合并收尾**　`POST /api/archive/preview` 按 `show_path` 聚合本批全部选中季计算统一的 `show_root_plans`（记录 `planned_season_record_ids` 与 `will_cleanup_show_root=True`），消除 `S01` 与 `S02` 同批预检或执行时因互见对方季目录而双双跳过删根的死锁；同时兼容单次提交 `[S01, S02]` 与前端批量流水线按季串行提交 `[S01] -> [S02]`，仅在计划内全部季均成功归档后触发一次剧根收尾。
- **季状态与剧根状态解耦及失败显式转待收尾**　严格区分 `season_state`（`season_archived`）与 `root_state`（`root_cleaned` / `root_retained_expected` / `root_cleanup_pending`）。若仅选部分季或同批他季失败则保留剧根并记 `root_retained_expected`；若预检后新增视频／字幕／子目录／活跃下载临时文件（`.!qb/.aria2/.part` 等），或外层删除失败／父目录强刷后仍可见，本季媒体保持已归档不重搬，但代表记录置为可见 `already_archived`（`source_root_followup=True`，`季已归档，外层待收尾`）留驻「待复核清理」，绝不静默藏入终态 `archived`。
- **同 ID 祖孙嵌套路径对齐与删任务失效旧计划**　显式同 `[tmdbid=ID]` 嵌套目录（如《死亡游戏》）自动对齐标准一级归档目标并在全部关联季完成后由内到外回收空壳；删除旧任务立即作废 `previewed` 归档计划令牌，同时永久保留 `directory_cleanup_audits` 与 `source_directory_ledgers`。

| 验收 | 操作与预期 |
|---|---|
| A28 | 单季 `period_ready` 保留全部版本归档后，自动补齐缺失剧根刮削并删除空源剧根，父目录强刷确认消失（专项 `A01`）。 |
| A29 | 同剧 `S01 + S02` 同批预检与执行（含单次提交与逐季串行提交）合并收尾 1 次，不再残留空剧根（专项 `A02`）。 |
| A30 | 同剧含 `S01 + S02` 仅选 `S01` 或 `S02` 失败时，安全保留源剧根与剩余季，审计记 `root_retained_expected`（专项 `A03`）。 |
| A31 | 预检后源剧根新增 `.!qb` 临时文件或父目录强刷仍见残留时，回执记 `archived_pending_cleanup` / `root_cleanup_pending`，卡片保留在「待复核清理」可见（专项 `A04–A05`）。 |
| A32 | 同 `[tmdbid]` 祖孙嵌套目录归档路径对齐一级标准剧根并由内到外收尾；删除旧任务作废未执行 `plan_id` 并保留独立审计回执（专项 `A08 / A11`）。 |

## v2.6.7 补充修订（2026-12-03）

已核实整期口径时，同一期满足资料映射所要求的全部 Part 分段可与其他期整期文件共同覆盖全季。仅有部分分段继续核对，三段期必须满足三段。齐全且播毕的季按现有归档规则分流，跨库内容继续版本核验。新增实际初检入口回归及边界回归通过，生产卡片重算待运行验收。

全局导航展示顺序统一为：**待复核清理 → 异常剧集 → 缺集待补 → 齐全可归档 → 连载留源**。  
分流短路计算遵循**“清理优先、异常次之、播期先于缺集与归档”**原则：存在同内容可替代副本、同 TMDB ID 多目录规范化归并或归档已齐待清源动作（含同名／异名纯刮削源季与无季剧根外壳）时，优先进入「待复核清理」；具体身份／口径／读取争议进入「异常剧集」；已确认连载或待播季进入「连载留源」；完结且存在真实缺口（含某集仅存孤立残缺单分段、缺少完整正片）进入「缺集待补」；**身份可信、确认已播毕、主集数及正片分段覆盖齐全且源端有待迁入媒体内容的作品季进入本模块**。

各模块共用作品身份、期／集／段、内容类别、剪辑版本和技术副本的统一识别结果。CD2 源目录数、作品季数、物理目录记录数、目录组数与计划迁移文件数严格分开统计并实时透明对账，绝不混加。一次归档操作完成后自动执行双端实物后验、源剧根安全收尾、任务摘要刷新与五模块重算，无需另点整任务重新初检。

- **总体架构依据**：[五模块处理流程重构与智能清理方案 v2.5.44](MediaFlow五模块处理流程重构与智能清理方案-v2.5.44.md)
- **五模块关联方案**：[待复核清理](MediaFlow待复核清理模块需求与交互方案-v2.6.12.md) · [异常剧集](MediaFlow异常剧集模块需求与交互方案-v2.6.12.md) · [缺集待补](MediaFlow缺集待补模块需求与交互方案-v2.6.12.md) · [齐全可归档](MediaFlow齐全可归档模块需求与交互方案-v2.6.13.md) · [连载留源](MediaFlow连载留源模块需求与交互方案-v2.6.12.md)
- **跨模块联动方案**：[剧集订阅智能清理](MediaFlow剧集订阅智能清理需求与交互方案-v2.6.2.md) · [电影订阅智能清理](MediaFlow电影订阅智能清理需求与交互方案-v2.6.2.md) · [媒体整理智能修复](MediaFlow媒体整理智能修复需求与交互方案-v2.6.4.md)

---

## v2.6.2 · 初检核实范围保护与多目录互补轻量分类

初检遇到根目录或部分子目录读取异常时，保留未核实范围上次确认的 `archive_ready` 季记录及核实时间戳，并在任务顶栏说明哪些「齐全可归档」数字沿用上次结果，提供「重试此目录」操作。季列表在轻量分类阶段完整保留同 TMDB ID 跨目录互补全集的全局归并判断，确定命中本模块后再生成完整卡片明细。

| 验收 | 操作与预期 |
|---|---|
| A26 | 已有齐全可归档记录的任务在根目录超时后仍保留原记录，不因单次读取失败变为 0 季；单目录重试成功后仅更新目标目录范围。 |
| A27 | 大任务中包含同作品双源目录互补凑齐全集样本时，轻量分类准确归入 `archive` 页签，且仅对该作品季生成 1 次完整卡片明细。 |

## v2.6.0 · 预检、执行边界和最近批次

先预检源与实际目标目录，确认页展示本批可执行项与受阻项。服务端保存本次任务、模式、参与记录和文件快照。已确认的互补目录属于本次计划，新发现的目录应另行预检。连载保护优先于强制模式。

| 验收 | 操作与预期 |
|---|---|
| A23 | 执行必须携带有效 `plan_id`，且只处理属于该计划的可执行季。受阻季、模式变更及过期计划需要重新预检。 |
| A24 | 旧译名剧根已有 S01，预检 S02 后同名文件被替换。系统在创建目录、给旧剧根改名、移动或删除前拦截，保留原有目录树。 |
| A25 | 多批次执行后重启，按真实批次时间定位最近结果。61 季的批次可读回全部逐季结果，完成、已归档待清源、部分归档、待核验、受阻分别计数。 |

## 一、模块职责、准入边界与跨模块互斥分流规范

### 1.1 核心职责与跨模块协作边界

用户从初检任务进入「齐全可归档」，可单季归档，也可勾选多季批量归档。系统通过 CloudDrive2（CD2）按季将源端媒体与伴生资产安全迁入归档成品库（`MF_ARCHIVE_ROOT`）。一部剧的 `S01` 已播毕齐全、`S02` 仍在连载时，支持单独归档 `S01` 并自动保护源剧根公共海报与 `S02` 目录。

| 业务情形 | 模块归属与协作分工 |
| :--- | :--- |
| 同集技术副本淘汰、同 TMDB ID 异名多目录全季归并（`v2.5.83 ~ v2.5.95`） | **待复核清理**先行执行多目录全季归并或冗余清理；归并凑齐全部集数后**当场重算状态直入本模块**（无需二次重跑整库初检） |
| 归档库已独立覆盖本季全部正片，源端仅剩同名／异名纯刮削附件或无季剧根外壳（`v2.5.95`） | 统一判为 `already_archived` 进入 **待复核清理** 执行缺失字幕／海报补移与源目录清理，本模块不重复搬移已齐媒体，亦不静默隐藏源端空壳 |
| 作品身份冲突、季映射未核实、大幅超号或跨作品混放 | **异常剧集**通过「手动复核」补充事实或修正映射；若人工核实文件无误，也可直接发起强制归档预检（`v2.5.84`） |
| 尚在连载或待首播（即便当前已播集数全齐） | **连载留源**继续保护源端接收后续更新，常规归档与强制归档入口均严格屏蔽 |
| 已播毕但存在真实正片缺号、**某集仅存孤立残缺单分段（如仅存 `S03E01-part4` 而无整集／前序分段，`v2.5.97`）**，或处于补缺下载「等待入库／补缺后待复核」 | **缺集待补**自动寻源补齐完整正片并执行「核对入库」，经 `post_download_review` 完整实物复核补齐后自动转入本模块 |
| **已播毕且主集数覆盖齐全（含合法附随扩展集、多内容独立保留版、双源收敛伪尾集后集齐，以及衍生分段／整期分段共存／成套配齐分段／英文篇章标题 `Part` 核验齐全季）** | **齐全可归档**执行只读预检、智能分段完整性核验、异名归档目录原地重命名对齐、整季移入／增量去重合并／保留版本归档、先导片分流与源剧根空壳回收 |
| 媒体已确认迁入目标库，仅余源剧根存在未知附件、同名差异冲突附件或空壳回收待处理（`v2.5.89 ~ v2.6.13`） | 自动持久化回执并置为 `already_archived` 留驻 **待复核清理**（展示「预览收尾 / 继续清理剧集外层」），绝不进入盲区或重搬已到位媒体 |

### 1.2 准入条件、智能分段免手动核验与分类—执行单一事实源铁律（v2.5.84 ~ v2.5.97）

1. **一作品季一主卡**：以 `build_work_key(rec)`（优先 `tmdb:{id}:S{season}`，无 ID 时按规范剧名＋季号回退）聚合，满足全局互斥不变量 `review + anomaly + download + archive + airing + held == total_work_seasons`。
2. **分类器与归档接口准入完全对齐（v2.5.84）**：
   - 五模块分类器 `get_record_work_main_category(db, rec)` 与归档接口 `/api/archive/preview`、`/api/archive/execute` 共用同一权威准入判定：
     $$\text{常规可归档} \iff \text{status} \in \{\texttt{archive\_ready}, \texttt{period\_ready}\} \;\lor\; \text{work\_cat} == \texttt{"archive"}$$
   - 对于原始诊断状态为 `review_needed`，但经分类器权威核实属于 **附随相邻扩展集保留（`supplemental_coverage_preserved`）** 或 **多内容／多剪辑独立版本保留（`all_distinct_retained`）** 的完结齐全季，常规预检与执行直接放行，并在预检摘要中显式提示附随扩展集一并迁入。
3. **智能分段完整性自动核验与孤立残缺单分段自动转「缺集待补」（v2.5.97 核心升级）**：
   - 彻底废除旧版 `any(segment_number(name) is not None)` 不分青红皂白拦截「源季含分段编号文件」的粗糙门禁，统一由 `analyze_regular_segment_integrity`（贯通 `episode_parser.py`、`segments.py`、`inspector.py`、`archive.py`）执行全自动语义核验：
     - **自动放行 4 类合法分段形态（0 人工干预）**：
       1. **非正片衍生与附件分段自动隔离**：如《盲盒旅行局》S01 正片 `1..10` 集全为完整无分段单集，仅 `加更 (Extra.Version)`、`福利局 (Plus)`、`纯享`、`花絮` 等衍生视频或 `.nfo/.jpg` 含 `Part1/Part2`，直接放行整季归档；
       2. **整集正片兜底 + 同集分段共存**：如《女子推理社》S01、《忙忙碌碌寻宝藏》S01 各集已具备无分段完整正片，同时保留同集 `Part1+Part2` 版本（`all_distinct_retained=True`），直接放行一并归档；
       3. **成套连续分段配齐（集内配对／跨集顺序配对／跨库互补）**：如《无限超越班》S01 各集内部均具备从 `Part1` 起的连续配对（`Part1+Part2` 或 `上+下`），或跨相邻集按 `E01→Part1, E02→Part2` 顺序成对，或源端 `Part2` 与归档库既有 `Part1` 互补凑齐，直接放行归档；
       4. **欧美剧分集英文篇章副标题独立成集**：如《厨艺大师》S16 的 `S16E18.Finale.Part.2`、`S03E08.Elevation.Part.1`（在集号与 `Part N` 之间含明确英文剧情副标题词），精准识别为独立正片单集而非半集切分，同时加固词边界杜绝将 `Party` / `Parts` / `Apartment` 等英文单词误吸为分段。
     - **孤立残缺单分段全自动导流「缺集待补」**：
       - 如《喜剧之王单口季》S03 官方 41 集完结，`E02..E41` 完整，但 `E01` **仅存孤立 `S03E01-part4`**（既无无分段整集，也缺 `Part1..3`）：初检与清理后重算自动将 `E01` 从已收齐集合剔除并判为 `download_needed`（缺 `[1]` 集）；若存量历史记录此前误标 `archive_ready` 进入归档预检／执行，系统当场**自动自愈改写状态为 `download_needed`**、刷新任务统计并在前端静默同步列表，同时不阻塞同批其余合格剧集一键归档。
4. **TMDB 尾部无日期占位空壳自动收敛完结直通（v2.5.95）**：当双源融合检测到 `douban_total < tmdb_total` 且争议尾集全部属于无播出日期占位集时，自动收敛有效总集数为豆瓣核实集数，集齐即入本模块。
5. **补缺入库后的实物复核前置约束（v2.5.58）**：补缺到货后必须经 `review_after_download` 强读双端实物确认唯一补齐且无未决重复后，方可进入本模块。

| 当前已核实事实 | 五模块去向与展示动作 |
| :--- | :--- |
| 源季独立齐全（含衍生分段、整集+分段共存、成套上下段、英文篇章副标题 `Part`），或与唯一目标季互补／重叠集齐 `1..total` | 进入 **齐全可归档**（`archive_ready` 或 `work_cat == "archive"`），主按钮显示 **「一键归档」** |
| 已播毕分段综艺，按期号分段表核实整期或必需上下段齐全，需完整保留多版本 | 进入 **齐全可归档**（`period_ready`），主按钮显示 **「保留全部版本归档」** |
| 完结季某集仅存孤立残缺单分段（如仅存 `Part4`，无整集且缺前序分段） | 自动归入 **缺集待补**（`download_needed`）排队寻源补齐完整正片，补齐后自动回流归档 |
| 同作品季多个源目录指向唯一归档目标且集数互补无重叠、合集覆盖全季 | 自动聚拢入本模块同一归档计划（`_expand_complementary_records`），预检明示关联源目录数 |
| 同 TMDB ID 存在未确认多目录组，或仍含可淘汰的同内容重复副本 | 留驻 **待复核清理**，先执行全季智能归并或冗余清理 |
| 已完成归档（`archived`）、清理冗余源端（`cleaned_redundant`）、核对源目录是否还在（`source_absent`） | 归入终态 `TERMINAL_STATUSES` 从待办列表中剔除，并在顶栏源目录对账条中计入已结案终态目录数 |

---

## 二、工作台界面布局、卡片减负交互与预检确认流

### 2.1 模块视图与批量操作栏

- **顶栏源目录对账与模块卡片**：顶栏 `#taskDirectoryReconcileBar` 透明展示 CD2 源目录总数与五模块待办季数、终态结案目录数的实时对账；「齐全可归档」主卡展示当前任务就绪作品季总数。
- **批量操作与最近回执（v2.6.13 联动刷新）**：
  - 列表顶部支持「全选」本页可归档剧季，实时统计已勾选季数，点击批量按钮打开统一预检确认窗；
  - 切换任务、执行复查对账或完成独立剧根收尾后，自动同步拉取 `GET /api/archive/last-batch/{task_id}` 更新本任务最近一次归档批次的结构化回执（`archived`、`archived_pending_cleanup`、`partial_archived`、`archive_unverified` 等计数与卡片状态实时一致）。

### 2.2 季条目卡片信息与操作按钮（v2.5.88 校准）

1. **卡片视觉减负要素**：
   - 展示作品名称、季号、正片集数覆盖进度、`TMDB ID`、单行 **源端路径** 与简洁状态结论（`v2.5.88` 统一移除卡片表面重复渲染的默认 `归档目标` 行，完整归档目标收拢至详情抽屉与归档预检弹窗）。
2. **卡片右侧按钮**：
   - **「详情」**：打开 `#gapFillDetailDialog` 诊断抽屉，首屏展示当前结论、下一步建议、可一键点击核实的 **TMDB 剧集页／本季页外链**（`v2.5.88`）、资料总集数、播期状态、源端与目标路径及豆瓣多通道核验摘要；
   - **「一键归档」／「保留全部版本归档」**：打开 `#archiveModal` 执行单季只读预检；
   - **「核对源目录是否还在」**：仅用于用户已在 CD2 / 115 外部手动移走或删除该源季目录后的只读核实；强读确认 `NotFound` 后记为 `source_absent` 移出待办。

### 2.3 归档预检确认弹窗（`#archiveModal`）、智能分段摘要与自愈联动（v2.5.84 ~ v2.6.13）

点击单季或批量归档后，前端绝不直接改写网盘，必须先调用 `POST /api/archive/preview` 渲染只读计划（绑定 `attachment_rules_version = "v2.6.13"`）：

1. **可执行项展示**：
   - 批量时顶部汇总 `共选 N 季：可执行 X 季 · 受阻 Y 季` 及唯一 `plan_id`；主确认按钮动态显示 `确认归档可执行的 X 季`（或 `确认归档 X 季`）；
   - 每季卡片右上角标注模式徽章（`整季移入` / `增量合并至已有季` / `增量去重合并` / `异名目录对齐 · 整季移入` / `异名目录对齐 · 增量合并` / `保留全部版本归档`），逐行展示：
     - `✓` 正片视频数、总文件数与实际目标路径（当归档库同分类存在唯一旧异名目录时，醒目展示 **将先把归档库旧目录原地重命名为标准剧名并保留既有季，再归档本季**）；
     - `• 智能分段核验`（明示整期正片兜底保留分段、上下段成套配齐、篇章标题 `Part` 独立成集或衍生分段随季保留，v2.5.97）、`• 附随扩展集一并归档`、`• 先导特辑分流`（迁往 `Season 0`）、`• 入库核验后自动去重清理` 与 `• 源剧根处理` 预告；
     - 折叠面板 `查看 N 个计划迁入文件及完整路径`。
2. **受阻项精准模块导航与存量残缺单分段静默自愈刷新（v2.5.84 ~ v2.5.97）**：
   - 后端 `_resolve_blocked_next_step` 为每条预检项返回真实所属分类 `current_category` 与精准 `next_step`，前端按真实所属模块渲染唯一准确的跳转入口（位于 `review` 跳「待复核清理」，位于 `anomaly` 跳「异常剧集」，位于 `download` 或 `goto_download` 跳「缺集待补」，已在当前模块直接打开「查看本季详情与依据」）；
   - 当批量预检将存量残缺单分段记录自动自愈转入「缺集待补」（`auto_routed_to_download=true`）时，前端在保持当前预检窗可立即一键归档其余合格季的同时，后台静默刷新任务模块计数与列表，使该残缺季自动从「齐全可归档」移入「缺集待补」。

---

## 三、只读预检引擎、异名防分裂、三种迁入模式与源剧根收尾

### 3.1 前置零写入安全门禁、智能分段核验与异名归档目录原地对齐（A05, A07, v2.5.94 ~ v2.5.97）

无论预检还是正式执行，系统严格遵循**“全部前置检查 100% 通过后才允许发出首个写操作”**铁律：

$$\text{① 终态与路径边界} \to \text{② 分类/冲突/目录组门禁} \to \text{③ 同分类异名归档目录核查} \to \text{④ 源季强读与跨季/平铺检查} \to \text{⑤ 特辑/目标同季/分段完整性核验} \to \text{⑥ 开始写入}$$

1. **受控根路径与遗留 `合并保留` 前置自洁（v2.5.85）**：源季路径必须严格位于 `source_root/` 下，目标季路径必须严格位于 `archive_root/` 下；若源季内存在旧版遗留的纯刮削 `合并保留` 子目录，在整季搬移前先强读核实并原地销毁，绝不随整季带入归档成品库。
2. **同分类同 `[tmdbid]` 异名归档目录防分裂门禁（v2.5.94）**：若归档库同分类存在唯一旧异名同 ID 目录，执行阶段在创建／移入新季前，先通过 `rename_dir_robust` 将归档库旧目录原地重命名为标准剧名并强读核验通过，使新旧全部季度 100% 集中于同一标准目录；`≥2` 个同 ID 目录歧义严格拦截。
3. **跨季、平铺未隔离、多候选季目录与真残缺分段零写入拦截（v2.5.97）**：源季为平铺剧根且含子目录、常规视频含跨季集号、目标存在多个同季／`Season 0` 候选、或结合已有目标季后仍存在无集号分段／孤立残缺单分段时，在 `mkdir` 前完成只读核查与零写入停止。

### 3.2 三种物理归档模式

前置门禁（及必要的归档异名目录原地改名、先导特辑 `E00 / SP01` 迁入 `Season 0`）通过后，按目标目录实况分流执行：

| 归档模式（`mode`） | 触发条件 | 物理执行策略与防覆盖机制 |
| :--- | :--- | :--- |
| **整季移入**<br/>（`full_season_move`） | 目标剧根下尚无本季目录，且非保留版本综艺 | 写入 `in_progress` 操作日志后，对整个源季目录调用 `cd2.move_file(source_season_path, target_parent, skip_existing=True)`，并在内存更新 `target_parent_files_cache`（使同剧第 2 个互补源目录自动平滑走增量合并） |
| **增量合并／增量去重合并**<br/>（`incremental_merge`，`v2.5.90 ~ v2.5.97`） | 目标剧根下已存在唯一同季目录（含互补目录、上下段跨库互补汇入，或「缺集待补」下载整季包补齐局部已归档季） | 调用 `_plan_cross_library_incremental_merge`：归档库既有正片 100% 保护不删不改；支持同集不同 `segment_part`（如目标有 `Part1`、源端补 `Part2`）无冲突互补汇入；当源端携带新增增量集且重叠集在目标季已完整覆盖、属同一 4D 内容单元时，自动迁入新增分集与独有字幕，并在**强读核验目标季全集正片到位后**自动清理源端重复视频、重叠集分集刮削及同名标准刮削，回收源季空壳 |
| **保留全部版本归档**<br/>（`preserve_versions`） | `rec.status == "period_ready"`（分段综艺多版本共存就绪） | 执行前实时调用 `run_inspection` 二次复核期段状态与目标路径未漂移，通过后以 `skip_existing=True` 整季迁入，完整保留上下段、整期版及全部伴生文件 |

### 3.3 批次聚合 `show_root_plans`、公共刮削统一保全与同名差异分流（v2.5.89 ~ v2.6.13）

同一部剧在当前批次的所有选中季度处理完毕后（含 `full_season_move`、`incremental_merge` 与 `preserve_versions` 三种模式），按预检聚合的 `show_root_plans` 执行源剧根收尾并写入独立审计表 `directory_cleanup_audits`：

1. **多季留源与批次完整性保护（v2.6.12）**：若源剧根存在未纳入本批计划的其他季度（如连载中的 `Season 2`）、同批任一关联季未成功落盘或存在任何视频／活跃下载临时文件（`.!qb/.aria2/.part` 等），立即保留源剧根及公共海报／NFO，按实况登记 `root_retained_expected` 或 `root_cleanup_pending`。
2. **统一公共刮削白名单与同名附件四级核验（v2.6.13）**：
   - 顶层仅认可 `is_standard_scrape_asset` 精确白名单（含 `tvshow.nfo`、`poster`、`fanart`、`backdrop`、`background`、`show4kbackground`、`banner`、`landscape`、`thumb`、`clearart`、`clearlogo`、`logo`、`characterart`、`keyart`、`disc`、`seasonXX-poster/banner/fanart/landscape/thumb/background` 等合法图片／矢量后缀）与临时垃圾（`<UUID>.jpg/.nfo` 等），**严禁在剧根顶层复用季内 `is_disposable_legacy_aux_file` 删除未知 `.jpg`**；
   - 归档缺同名且 `size > 0` 的公共附件通过 `move_file` 迁入归档剧根并强读核对到达字节数；同名同大小附件区分 `same_content_verified` 与 `same_size_unverified`（支持在独立收尾预览中选择保留双方或核对字节后清源）；同名但大小／哈希不同的附件（`same_name_conflict`）默认双端完整保留、零覆盖、零删源。
3. **未知附件、差异冲突与删根未确认显式留痕（v2.5.89 ~ v2.6.13）**：若源剧根存在未知附件、默认保留的同名差异冲突副本、预检后新增文件或父目录强刷后仍可见，严禁静默标为终态 `archived`，自动将代表记录置为可见 `already_archived`（`source_root_followup=True`，`季已归档，外层待收尾`），并同步批次 `archive_receipt` 留驻「待复核清理」单卡供「剧根收尾预览」核验处理。

---

## 四、「人工复核无误 · 强制归档」安全闭环规范（v2.5.84 ~ v2.5.97）

### 4.1 设计定位与适用场景

针对冷门剧集官方集数录入滞后／缺失、本地正式加更集超出默认 `≤3` 集自动放行阈值、残缺／无集号特殊分段文件经人工确认即为全部现存版本、或希望 `1080p` 与 `4K 导演剪辑版` 同季双版共存等**经人工核实无误**的场景，提供只读预检二次确认的受控强制归档通道。

### 4.2 软性放行项 vs 物理安全硬红线对照表

| 检查维度 | 常规归档（`force_archive=False`） | 强制归档（`force_archive=True`） |
| :--- | :--- | :--- |
| **软性状态门禁**（`review_needed / unknown / period_review / archive_check / identity_review / download_needed` 等非终态） | 拦截（返回 `can_force_archive=True`） | **允许放行**（摘要标注 `状态限制(...)`） |
| **作品身份／归属告警**（`conflict_info.blocking`）与 **未确认同 ID 多目录组** | 拦截（返回 `can_force_archive=True`） | **允许放行**（按当前记录明确预览的 `target_path` 迁入） |
| **孤立残缺单分段／无集号分段**与 **已有目标季同集异名多剪辑版** | 合法分段自动放行；残缺分段自动转缺集待补或拦截（`can_force_archive=True`） | **允许放行**（`skip_existing=True` 零覆盖双版本并存） |
| **终态记录、受控根路径越界、源目录读失败或无任何有效视频** | **硬拦截**（`can_force_archive=False`） | **硬拦截**（100% 零写入） |
| **平铺剧根含未隔离子目录、多候选目标季／多 `Season 0` 歧义** | **硬拦截**（`can_force_archive=False`） | **硬拦截**（落点歧义必须先消解） |
| **目标季或 `Season 0` 已存在无新增集的同名视频冲突、或预检后文件漂移** | **硬拦截** | **硬拦截**（严防覆盖或搬移未经确认的文件） |

### 4.3 四处前端交互入口与全链路审计

连载卡片与连载详情**严禁**挂载强制归档按钮；仅在 **① 归档预检受阻弹窗**、**② 非连载本季详情弹窗**、**③ 异常剧集手动复核弹窗**、**④ 待复核清理单季卡片** 四处提供入口，全部必经 `#archiveModal` 清单二次确认，并在 `OperationLog.detail_json` 与 `SeasonRecord.status_detail` 完整写入强制归档审计标记。

---

## 五、同剧互斥锁、双端实物后验、六态回执与只读复查／断点续传

1. **有序双锁、规则版本门禁与快照防漂移（v2.6.0 ~ v2.6.13）**：`execute_archive` 与 `execute_show_root_cleanup_plan` 按规范化路径字典序认领 `(norm_src_show, norm_target_parent)` 双锁，校验 `attachment_rules_version == ROOT_ATTACHMENT_RULES_VERSION` 及源端／归档剧根文件快照；一旦规则升级、源端文件增减或归档剧根同名附件被外部改动，立即阻断并要求重新生成预览。
2. **双端强读后验与六态回执**：严禁单凭 `move_file` 返回成功即结案，必须强读确认源端移出且目标端计划文件 100% 在位，按 `archived`、`archived_pending_cleanup`、`partial_archived`、`archive_unverified`、`blocked`、`cancelled_not_started` 六态枚举驱动前端更新。
3. **只读复查收尾与断点续传严格分离（`POST /api/archive/reconcile`，v2.6.13）**：
   - 按 `created_at DESC, rowid DESC` 读取最新归档计划，仅当源季明确 `NOT_FOUND` 且父目录强读确认不存在、同时 `planned_files` 100% 在目标季核实到位时，才判定季级归档完成（读取超时返回 `archive_unverified`，剩余未迁文件在 `resume_remaining=True` 时逐个续传）；
   - 若源剧根仍含任何附件，复查接口一律执行只读检查（零移图、零删源），保持或恢复 `SeasonRecord.status = "already_archived"` + `source_root_followup=True`，同步更新 `DirectoryCleanupAudit`、`SourceDirectoryLedger` 与批次 `archive_receipt`，并引导进入 `show-root-cleanup/preview` 经用户确认新计划令牌后再执行物理收尾。

---

## 六、核心接口契约与架构模块落点

- **核心 REST 接口**：`POST /api/archive/preview`（只读预检、批次聚合 `show_root_plans`、绑定 `attachment_rules_version` 与存量残缺分段自动导流）、`POST /api/archive/execute`（执行归档、异名对齐与双状态外层收尾）、`POST /api/archive/show-root-cleanup/preview` & `/execute`（支持 `same_size_policy` / `conflict_policy` 的独立剧根收尾预览与执行）、`GET /api/archive/last-batch/{task_id}`（查询与剧根收尾联动同步的最近批次回执）、`POST /api/archive/reconcile`（只读复查收尾与剩余项断点续传）、`POST /api/tasks/{task_id}/seasons/{record_id}/reconcile-source`（核对源目录是否还在对账）。
- **核心源码落点**：[app/core/auxiliary_inventory.py](app/core/auxiliary_inventory.py) · [app/core/source_cleanup_assets.py](app/core/source_cleanup_assets.py) · [app/services/show_root_cleanup_service.py](app/services/show_root_cleanup_service.py) · [app/api/archive.py](app/api/archive.py) · [app/core/segments.py](app/core/segments.py) · [app/core/episode_parser.py](app/core/episode_parser.py) · [app/core/season_classifier.py](app/core/season_classifier.py) · [app/services/directory_ledger_service.py](app/services/directory_ledger_service.py) · [app/models/directory_audit.py](app/models/directory_audit.py) · [app/core/directory_governance.py](app/core/directory_governance.py) · [app/core/directory_merge.py](app/core/directory_merge.py) · [app/core/inspector.py](app/core/inspector.py) · [frontend/index.html](frontend/index.html)。

---

## 七、核心验收标准（A01–A37）与自动化测试映射索引

### 7.1 基础全场景验收矩阵（A01–A22，A23–A37 见上方各版本章节表）

| 编号 | 验收场景 | 可观察通过标准 |
| :---: | :--- | :--- |
| **A01** | 同剧多季部分完结归档（`S01` 完结、`S02` 连载） | 仅选 `S01` 归档成功；源端 `S02` 与剧根 `poster.jpg` 完整留源；`S01` 移出待办、`S02` 仍在「连载留源」 |
| **A02** | 已有唯一目标季增量合并与同名字幕双端保留 | 源新增集落入既有 `Season 01`（不建第二个同季目录），同名字幕双端保留且登记 `archived` |
| **A03** | 季内先导特辑（`E00 / SP01`）及伴生文件智能分流 | 特辑不抵扣正片集数；归档时自动将 `E00` 及同干字幕／缩略图迁入目标 `Season 0` |
| **A04** | 分段综艺保留版本归档与预检快照漂移保护 | `period_ready` 完整保留上下段与整期版；预检后源端文件增减、同名替换或目标新出现同季目录立即拦截 |
| **A05** | 目标同名视频冲突与多候选季目录前置零写入拦截 | 目标存在冲突或多候选季／`Season 0` 时，在首个写操作前拦截，源端 100% 原地不动 |
| **A06** | 同作品季互补多源目录聚拢与有意共存隔离 | 指向同一目标且集数互补的多源目录自动纳入同一计划；标记“有意共存”保持独立目标 |
| **A07** | 同集异名版本冲突（常规模式）与平铺跨季拦截 | 常规模式下同集异名或平铺剧根含子目录／跨季视频安全拦截零写入，不影响同批其他合格季 |
| **A08** | 整季移动末次读源失败或目标缺计划文件防虚报 | 末次读源异常记 `archive_unverified`，目标缺计划文件记 `partial_archived`，严禁登记为 `archived` |
| **A09** | 中断后 `reconcile` 双端对账与仅续传剩余文件 | 仅对源端未到位文件续传，零覆盖、零重搬，全齐后自动完成收尾并转 `archived` |
| **A10** | 批量流水线中途停止与跨任务切换保护 | 已完成季计成功、未派发季记 `cancelled_not_started` 保留勾选资格；切换任务不串视图 |
| **A11** | 同计划重复提交幂等与跨请求同剧互斥锁 | 同一 `(plan_id, record_id)` 重复提交直接幂等返回；同源或同目标剧根并发请求按序串行无死锁 |
| **A12** | 源剧根公共刮削同步、UUID 临时垃圾自洁与未知附件留痕（`v2.5.89 ~ v2.6.13`） | 末季归档自动补齐缺失公共刮削（含 `logo.svg`、`background.jpg`、`show4kbackground.jpg`）、原地销毁 Emby UUID 刮削临时残留并删除空剧根；含真实未知附件或同名差异冲突时自动置 `already_archived` 留驻待复核清理 |
| **A13** | 终态剔除、五模块守恒与源目录实时对账（`v2.5.95`） | 终态记录不进入待办且计入顶栏对账条 `terminal_dir_count`；同名纯附件已归档源壳归入待复核清理，不静默隐藏 |
| **A14** | 批量混合结果展示与刷新异常韧性 | 成功与受阻分别清晰展示，`last-batch` 支持刷新后恢复查阅并与后续收尾状态联动 |
| **A15** | 附随扩展集／多内容保留季常规归档直通（`v2.5.84`） | 如《奇迹少女》S06（官方 26 集完结、本地 `1..27` 集完整无重复）无需强制归档即可常规归档 |
| **A16** | 预检受阻项精准模块导航（`v2.5.84`） | 受阻项按真实 `current_category` 精准跳转对应模块或打开本季详情，绝不误跳「异常剧集」 |
| **A17** | 人工复核无误后强制归档与双版本增量共存（`v2.5.84`） | `force_archive=True` 放行软门禁与同集异名多剪辑版共存，完整记录强制归档审计标记 |
| **A18** | 强制归档下的物理安全硬红线零妥协（`v2.5.84`） | 即使 `force_archive=True`，对同名覆盖、多候选歧义、越界路径、无视频空目录与快照漂移仍 100% 零写入硬拦截 |
| **A19** | 整季包补缺跨库重叠集自动去重合并（`v2.5.90`） | 归档库已有早期分集、源端整季包补齐时自动迁入增量集与独有字幕，强读核验目标全集到位后自动清理源端重复集与空壳 |
| **A20** | 异名归档目录原地重命名对齐防跨季分裂（`v2.5.94`，如 TMDB 253797） | 归档库同分类存在唯一旧异名目录（如已存 S01）时，归档 S02 自动先原地重命名旧目录为标准剧名再移入本季，使 S01+S02 共处同一目录；`≥2` 个同 ID 目录歧义严格拦截 |
| **A21** | TMDB 无日期占位尾集双源收敛与多目录归并后即刻入列（`v2.5.95`，如 TMDB 326139） | 豆瓣 9 集完结而 TMDB 挂无日期 `[10, 11]` 空壳时，集齐 `1..9` 立即收敛为 `9/9 archive_ready` 直入本模块归档 |
| **A22** | 智能分段完整性免手动归档与孤立残缺单分段自动转缺集（`v2.5.97`） | 衍生分段（《盲盒旅行局》S01）、整期+分段共存（《女子推理社》《忙忙碌碌寻宝藏》S01）、上下段成套配齐（《无限超越班》S01）及英文篇章副标题（《厨艺大师》S16 `Finale.Part.2`）100% 免手动直接归档；孤立残缺分段（《喜剧之王单口季》S03 `S03E01-part4`）全自动剔除伪齐全并自愈转入「缺集待补」寻源补齐 |

### 7.2 自动化回归测试套件映射

- [tests/test_v2613_anime_root_attachments_and_reconcile.py](tests/test_v2613_anime_root_attachments_and_reconcile.py)（A33–A37：`background.jpg` / `show4kbackground.jpg` 统一识别迁移、未知图片零误删、同名异大小双端保留、只读 `reconcile` 状态修复与五处同步、规则版本／归档剧根快照漂移门禁及日韩动漫 5 剧根 53 附件全量回放）
- [tests/test_v2612_directory_ledger_and_root_cleanup.py](tests/test_v2612_directory_ledger_and_root_cleanup.py) · [tests/test_v2612_ledger_ui.js](tests/test_v2612_ledger_ui.js)（A28–A32：`period_ready` 保留全部版本归档删根、`S01+S02` 同批/串行合并收尾、`.!qb` 与假删显式转待收尾、同 ID 嵌套对齐与删任务作废旧计划回归）
- [tests/test_v262_batch1_inspection_and_sub_gap.py](tests/test_v262_batch1_inspection_and_sub_gap.py) · [tests/test_v262_batch3_large_task_tab_perf.py](tests/test_v262_batch3_large_task_tab_perf.py)（A26–A27：初检超时保留既有齐全记录、单目录重试与跨目录互补归档按需明细一致性回归）
- [tests/test_v2597_smart_segment_auto_archive.py](tests/test_v2597_smart_segment_auto_archive.py)（A22：衍生分段、整集+分段共存、成套分段、英文篇章副标题自动放行，孤立 `part4` 自动转 `download_needed`、跨库上下段互补与 `Party` 词边界）
- [tests/test_v2596_uuid_scrape_temp_cleanup.py](tests/test_v2596_uuid_scrape_temp_cleanup.py)（A12：Emby 原子保存残留 UUID 刮削临时文件识别、归档预检剧根过滤与清源收尾）
- [tests/test_v2595_reconcile_batch_and_undated_tail.py](tests/test_v2595_reconcile_batch_and_undated_tail.py) · [tests/test_inspection.py](tests/test_inspection.py)（A13、A21：TMDB 326139 无日期尾集收敛完结直通、多目录归并后当场转 `archive_ready`、源目录对账恒等式）
- [tests/test_v2594_alias_archive_rename_and_merge.py](tests/test_v2594_alias_archive_rename_and_merge.py)（A20：TMDB 253797 归档库唯一旧异名目录原地重命名防跨季分裂及多目录歧义拦截）
- [tests/test_v2590_cross_library_overlap_archive.py](tests/test_v2590_cross_library_overlap_archive.py)（A19：《大追踪》S02 整季包跨库重叠增量去重合并与后验到位强门禁）
- [tests/test_v2589_svg_and_shell_followup.py](tests/test_v2589_svg_and_shell_followup.py) · [tests/test_v2585_eliminate_hebing_baoliu.py](tests/test_v2585_eliminate_hebing_baoliu.py) · [tests/test_v2560_source_root.py](tests/test_v2560_source_root.py)（A12 / A34：源剧根 `logo.svg` 补齐、零新建「合并保留」、同名异大小冲突保全与未知附件外层留痕）
- [tests/test_v2584_archive_alignment_and_force.py](tests/test_v2584_archive_alignment_and_force.py)（A15–A18：附随扩展集直通、受阻精准导航、强制归档审计与物理安全红线）
- [tests/test_archiver.py](tests/test_archiver.py) · [tests/test_cmctv_and_specials.py](tests/test_cmctv_and_specials.py) · [tests/test_governance.py](tests/test_governance.py) · [tests/test_season_classifier.py](tests/test_season_classifier.py) · [tests/audit_frontend.js](tests/audit_frontend.js) · [tests/test_frontend_logic.js](tests/test_frontend_logic.js)

---

## 附录：关键版本演进脉络（v2.5.36 ~ v2.6.13）

| 版本 | 日期 | 本模块关键演进摘要 |
| :---: | :---: | :--- |
| **v2.6.13** | 2026-12-05 | **剧根公共背景刮削统一保全、同名差异零删源与只读复查收尾对齐**：统一 `background.jpg` / `show4kbackground.jpg` 公共图片白名单并移除剧根顶层遗留辅助图删除复用，新增四级同名附件核验与默认双端保留冲突策略，修复 `reconcile` 误写终态 `archived` 并同步五处状态与计划令牌版本门禁 |
| **v2.6.12** | 2026-12-05 | **分段保留版本与同剧多季归档外层自动收尾闭环、双状态回执与同 ID 嵌套对齐**：解除 `preserve_versions` 跳过剧根清理限制，新增批次聚合 `show_root_plans` 消除同剧多季互锁，分离 `season_state` 与 `root_state` 杜绝外层未清静默记 `archived`，支持同 ID 祖孙嵌套对齐与删任务失效旧计划 |
| **v2.6.7** | 2026-12-03 | **整期文件与完整 Part 分段混合覆盖全季核验对齐** |
| **v2.6.2** | 2026-12-02 | **初检核实范围保护与跨目录互补轻量分类**：目录超时保留上次已核实的齐全可归档记录并支持单目录重试；两阶段分类保留多源目录互补归档判定并按命中页签生成卡片明细 |
| **v2.6.0** | 2026-12-02 | **归档预检计划绑定、旧译名剧根漂移前置拦截与大批次历史回执顺序恢复** |
| **v2.5.97** | 2026-12-01 | **智能分段完整性免手动自动归档与残缺单分段自动转「缺集待补」闭环**：废除一刀切 `segment_number` 拦截，统一自动识别并放行衍生分段（加更／福利局）、整期+分段共存、集内／跨集连续配齐分段及英文篇章标题 `Part`（如 `Finale.Part.2`），修复 `Party` 英文词误吸并支持跨库上下段互补合并；孤立残缺单分段（如仅存 `S03E01-part4`）全自动剔除伪齐全并自愈转入「缺集待补」排队补齐；本方案升级至 `v2.5.97` |
| **v2.5.96** | 2026-12-01 | **源剧根 Emby 原子写 UUID 刮削临时文件过滤与清源收尾对齐**：归档预检与外层清源自动识别 `<UUID>.jpg/.nfo` 等刮削临时垃圾（不误报未知附件留源、不污染归档库） |
| **v2.5.95** | 2026-12-01 | **TMDB 无日期尾集收敛直通、多目录归并后即刻入列与源目录透明对账**：双源融合自动收敛超出豆瓣集数的 TMDB 无播出日期占位尾集（根治《律政节拍：逆转法庭》9/9 集齐却误判缺集），多目录归并凑齐后当场重算转入 `archive_ready`；同名纯附件已归档源壳统一归入待复核清理并在顶栏展示源目录实时对账条 |
| **v2.5.94** | 2026-11-29 | **同分类唯一异名归档目录原地重命名对齐防跨季分裂**：归档预检与执行自动识别同分类唯一旧异名归档目录（如已存 S01 的旧译名目录），先原地重命名为标准剧名再归档本季，使跨季 100% 集中于同一目录 |
| **v2.5.90** | 2026-11-28 | **整季包跨库重叠集自动去重与增量归档闭环**：支持保护归档库既有早期分集、迁入源端新增分集与独有字幕，并在强读核验目标全集到位后自动清理源端重叠视频与标准刮削 |
| **v2.5.85–89** | 2026-11-28 | **彻底废除「合并保留」、移除卡片重复目标路径、补齐 `logo.svg` 白名单与外层留痕**：归档前置原地清理遗留纯刮削 `合并保留`，卡片视觉减负并补齐详情 TMDB 外链，统一矢量刮削白名单，遇未知附件自动转 `already_archived` 留痕收尾 |
| **v2.5.84** | 2026-11-28 | **分类准入统一、受阻精准导航与「人工复核无误 · 强制归档」**：统一认可权威分类 `work_cat == "archive"`，受阻项按真实 `current_category` 导航，新增四入口只读预检二次确认的强制归档通道 |
| **v2.5.83** | 2026-11-27 | **前置多目录全季智能合并与纯空壳自动回收**：修复非 `S01` 多季目录合并卡死，顺畅上游齐全入列链路 |
| **v2.5.74–80** | 2026-11-24~25 | **豆瓣三通道熔断回切与续季跨年容差**：强化完结播期与官方集数核验准确度 |
| **v2.5.57–62** | 2026-11-20~21 | **补缺到位完整实物复核与外部移删对账**：到货后强制重跑实物分析唯一补齐才放行归档；卡片按钮统一更名为「确认源已移删」 |
| **v2.5.36–53** | 2026-11-10~20 | **五模块「清理优先」重构、附随扩展集保留、预检快照与断点续传奠基**：建立 `preview / execute / last-batch / reconcile` 闭环、`E00` 特辑分流 `Season 0` 与同剧有序双锁 |
