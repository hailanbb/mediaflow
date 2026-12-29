"""MediaFlow 工业级自动化全矩阵测试套件总运行器 (Master Test Suite Runner).

汇总执行以下核心测试套件：
1. [前端静态契约] audit_frontend.js (DOM ID、Inline 事件、模态框 100% 映射)
2. [初检诊断矩阵] test_inspection.py (集号解析、状态诊断、异常剧集分类)
3. [复核清理矩阵] test_review_cleaner.py (画质仲裁、残卷淘汰、孤儿伴生清理、熔断保护)
4. [归档迁移矩阵] test_archiver.py (路径映射、同季冲突、削刮资产迁移、源端彻底销毁)
5. [订阅治理矩阵] test_moviepilot.py (双轨分离决策、完结判定、活跃追更保护)
6. [系统集成矩阵] full_system_test.py (端到端 FastAPI REST API 与并发生命周期集成测试)
"""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.stdout.reconfigure(encoding='utf-8')

SUITES = [
    {"name": "v2.6.48 Open API v1 I02 批量工单方案 B 结构化错误明细与只读预校验全量收集验收", "cmd": [sys.executable, "tests/test_v2648_i02_batch_validation.py"], "type": "python"},
    {"name": "v2.6.48 单管理员(admin)登录、首次设密、24h/30d会话、改密与CLI热重置后端验收", "cmd": [sys.executable, "tests/test_v2648_admin_auth.py"], "type": "python"},
    {"name": "v2.6.48 单管理员登录页、记住我、修改密码弹窗与会话过期拦截前端验收", "cmd": ["node", "tests/test_v2648_admin_auth_ui.js"], "type": "node"},
    {"name": "v2.6.47 整剧异常工单、cd2spect 兼容只读模式、逐文件 NFO、受控复验与重启恢复", "cmd": [sys.executable, "tests/test_v2647_show_tree_issues.py"], "type": "python"},
    {"name": "v2.6.47 整剧工单工作台、只读重查与开放 Key 工单策略前端验收", "cmd": ["node", "tests/test_v2647_show_tree_ui.js"], "type": "node"},
    {"name": "v2.6.46 网关契约、工单并发幂等、批次原子性与回调恢复", "cmd": [sys.executable, "tests/test_v2646_open_gateway.py"], "type": "python"},
    {"name": "v2.6.46 只读查询、增量与审计分页", "cmd": [sys.executable, "tests/test_v2646_open_reads.py"], "type": "python"},
    {"name": "v2.6.46 目录工单体检、内部核处与精准联动", "cmd": [sys.executable, "tests/test_v2646_open_issues.py"], "type": "python"},
    {"name": "v2.6.46 PT 检索、快照与异步任务", "cmd": [sys.executable, "tests/test_v2646_open_pt.py"], "type": "python"},
    {"name": "v2.6.46 外部工单核处交互", "cmd": ["node", "tests/test_v2646_open_ui.js"], "type": "node"},
    {"name": "CD2 外网/浏览器网页直达地址 (cd2_web_url)、自动推断、热保存同步与系统图标对外抓取专项验收", "cmd": [sys.executable, "tests/test_v2645_cd2_web_url_and_brand_icon.py"], "type": "python"},
    {"name": "v2.6.44 待复核清理确定性排序、稳定ID对象对齐、带Emby刮削交换一步直清与写前核验后端验收", "cmd": [sys.executable, "tests/test_v2643_review_clean_stability.py"], "type": "python"},
    {"name": "v2.6.44 待复核清理极简两步闭环、快选竞态防护与简明白话回执前端验收", "cmd": ["node", "tests/test_v2643_review_clean_ui.js"], "type": "node"},
    {"name": "v2.6.40 系统配置中心、网盘实盘治理下线、防自锁与接口状态全链路后端验收", "cmd": [sys.executable, "tests/test_v2640_system_settings_and_decommission.py"], "type": "python"},
    {"name": "v2.6.40 系统配置中心无障碍交互、草稿防落盘与定时器停启前端验收", "cmd": ["node", "tests/test_v2640_system_settings_ui.js"], "type": "node"},
    {"name": "v2.6.39 外部系统开放 API (OpenAPI 3.1 / data-meta / 黑盒异常工单 / PT站脱敏检索与裁决) 全链路验收", "cmd": [sys.executable, "tests/test_v2639_open_api_v1.py"], "type": "python"},
    {"name": "v2.6.37 单季核对故障修复、共享构卡与实盘目录/清理审计后端验收 (R01-R04/L01-L05/L09/P01-P03/P06-P07)", "cmd": [sys.executable, "tests/test_v2637_recheck_and_ledger_backend.py"], "type": "python"},
    {"name": "v2.6.37 单季核对弹性恢复、卡片按钮概率排序与双入口实盘目录审计前端验收 (R03-R07/U01-U06/L01-L08/P01-P07)", "cmd": ["node", "tests/test_v2637_cards_buttons_and_ledger_ui.js"], "type": "node"},
    {"name": "v2.6.36 综艺排期观察分流、多源集数、跨模块守卫与异步分层复核验收 (A01-A08/B01-B05/C01-C04/D03/D09)", "cmd": [sys.executable, "tests/test_v2636_variety_routing_and_recheck.py"], "type": "python"},
    {"name": "v2.6.36 剧集卡片平铺操作、9 主题内联子卡、双端直达与关联模块验收 (B01-B06/C04/D01-D07)", "cmd": ["node", "tests/test_v2636_cards_and_direct_links_ui.js"], "type": "node"},
    {"name": "v2.6.35 剧集卡片信息与交互优化后端结构化字段与零漂移验收 (V03/V04/V06/V07)", "cmd": [sys.executable, "tests/test_v2635_season_card_backend.py"], "type": "python"},
    {"name": "v2.6.35 剧集卡片统一视图模型、五模块/订阅/整理/资源与交互验收 (V01-V10)", "cmd": ["node", "tests/test_v2635_season_card_view_ui.js"], "type": "node"},
    {"name": "v2.6.33 NeoDB 按需跨源 ID 桥接与季集快照兜底验收 (N01-N06)", "cmd": [sys.executable, "tests/test_neodb_fallback.py"], "type": "python"},
    {"name": "CD2 读接口指数退避/连接池重置与初检末尾瞬断目录自动串行补扫回归", "cmd": [sys.executable, "tests/test_cd2_transient_retry.py"], "type": "python"},
    {"name": "v2.6.31 订阅、补缺、清理、状态与恢复回归", "cmd": [sys.executable, "tests/test_v2631.py"], "type": "python"},
    {"name": "v2.6.34 PT 站点自动签到全天窗口顺延、连续3日异常过滤与 NeoDB 连通探测验收", "cmd": [sys.executable, "tests/test_pt_signin_health.py"], "type": "python"},
    {"name": "v2.6.34 顶部栏豆瓣后 NeoDB 状态与 PT 连续3日异常看板前端契约验收", "cmd": ["node", "tests/test_pt_signin_ui.js"], "type": "node"},
    {"name": "v2.6.29 实盘目录与清理审计全局聚合、目录透视、零视频空壳清理与历史回执清理验收", "cmd": [sys.executable, "tests/test_directory_ledger_audit_upgrade.py"], "type": "python"},
    {"name": "v2.6.29 实盘目录与清理审计侧边栏分区、动态徽标与交互前端契约验收", "cmd": ["node", "tests/test_directory_ledger_audit_ui.js"], "type": "node"},
    {"name": "v2.6.28 媒体整理修复已解决自动补刮削、近3/7/30天筛选与批量清除防回灌验收", "cmd": [sys.executable, "tests/test_transfer_repair_resolved_auto_scrape_and_cleanup.py"], "type": "python"},
    {"name": "v2.6.28 媒体整理修复已解决筛选工具栏与自动补刮削前端契约验收", "cmd": ["node", "tests/test_transfer_repair_resolved_ui.js"], "type": "node"},
    {"name": "v2.6.26 媒体整理修复跳过与搁置记录批量删除与防回灌验收", "cmd": [sys.executable, "tests/test_transfer_repair_skipped_batch_delete.py"], "type": "python"},
    {"name": "v2.6.26 媒体整理修复跳过与搁置记录批量删除前端契约验收", "cmd": ["node", "tests/test_transfer_repair_skipped_delete_ui.js"], "type": "node"},
    {"name": "v2.6.25 GitHub Issues #1/#2：一致版本优先、手工干预、外部刷新与 TMDB 剧集分组处置验收 (V01-V17)", "cmd": [sys.executable, "tests/test_v2625_github_issues.py"], "type": "python"},
    {"name": "v2.6.25 副本预览策略切换、按组手工干预与状态同步前端契约验收", "cmd": ["node", "tests/test_v2625_clean_override_ui.js"], "type": "node"},
    {"name": "v2.6.24 媒体整理修复 copy 失败主动目标核查与预览/执行前防重拷去重验收", "cmd": [sys.executable, "tests/test_v2624_transfer_repair_copy_probe_and_movie_ux.py"], "type": "python"},
    {"name": "v2.6.24 媒体整理修复电影表单动态显隐与卡片预览/核实/搁置交互验收", "cmd": ["node", "tests/test_v2624_transfer_repair_ui.js"], "type": "node"},
    {"name": "v2.6.22 订阅二级快速筛选栏、退订删源并发提速与实时进度弹窗、补缺推送假失败队列对账验收", "cmd": [sys.executable, "tests/test_v2622_quick_filter_fast_cleanup_and_push_reconcile.py"], "type": "python"},
    {"name": "v2.6.21 Emby官方命名规范全覆盖与重名刮削副本原地清理验收", "cmd": [sys.executable, "tests/test_v2621_emby_naming_and_duplicate_scrape_copies.py"], "type": "python"},
    {"name": "v2.6.19 订阅删源孤儿多目录组免疫、实盘单目录自愈放行与过期站点资源一键重查验收", "cmd": [sys.executable, "tests/test_v2619_orphan_group_and_site_recheck.py"], "type": "python"},
    {"name": "v2.6.18 订阅治理衍生占号集数识别、单卡退订删源连删纯刮削剧根与活跃连载已播缺集补缺验收", "cmd": [sys.executable, "tests/test_v2618_subscription_variety_and_active_gap.py"], "type": "python"},
    {"name": "v2.6.17 媒体整理修复存储500溯源、CD2归档跨库核验、失败回流与批量交互验收", "cmd": [sys.executable, "tests/test_v2617_transfer_repair_archive_and_storage500.py"], "type": "python"},
    {"name": "v2.6.14 符合归档条件剧集全量移入归档库、源剧根自动清除与一键收尾验收", "cmd": [sys.executable, "tests/test_v2614_auto_archive_root_cleanup.py"], "type": "python"},
    {"name": "v2.6.10 综艺缺集计数与尾项口径", "cmd": [sys.executable, "tests/test_v2610_gap_basis.py"], "type": "python"},
    {"name": "v2.6.9 核查完成与真实分类回执", "cmd": [sys.executable, "tests/test_v269_recheck_receipts.py"], "type": "python"},
    {"name": "v2.6.8 异常复核期段编号与连载附件分流", "cmd": [sys.executable, "tests/test_v268_anomaly_recheck.py"], "type": "python"},
    {"name": "v2.6.8 智能核对所选与逐季回执", "cmd": ["node", "tests/test_v268_anomaly_recheck_frontend.js"], "type": "node"},
    {"name": "v2.6.7 整期文件与完整分段混合覆盖回归", "cmd": [sys.executable, "tests/test_v267_mixed_period_coverage.py"], "type": "python"},
    {"name": "v2.6.6 CloudDrive2 网页端真实路由参数与未创建/空壳目录智能降级回归", "cmd": [sys.executable, "tests/test_v266_cd2_deeplink_routing.py"], "type": "python"},
    {"name": "v2.6.5 归档分段与拆分版覆盖核验、同剧外层收敛及归并目标刮削刷新豁免回归", "cmd": [sys.executable, "tests/test_v265_segmented_clean_and_merge_nfo_drift.py"], "type": "python"},
    {"name": "v2.6.4 媒体整理修复刮削配置自动透传与目标季目录补刮削验收", "cmd": [sys.executable, "tests/test_v264_transfer_repair_scrape.py"], "type": "python"},
    {"name": "v2.6.3 媒体整理修复两阶段异步投递、防丢单核验与搁置恢复验收", "cmd": [sys.executable, "tests/test_v263_transfer_repair_execution_and_ux.py"], "type": "python"},
    {"name": "v2.6.2 第一批：初检已核实范围增量更新、单目录重试与订阅补缺单种回执验收", "cmd": [sys.executable, "tests/test_v262_batch1_inspection_and_sub_gap.py"], "type": "python"},
    {"name": "v2.6.2 第二批：整理失败历史断点续扫与存储格式异常待核实验收", "cmd": [sys.executable, "tests/test_v262_batch2_transfer_backfill_and_storage.py"], "type": "python"},
    {"name": "v2.6.2 第三批：大任务先分类再按需生成页签明细与全页签一致性基准", "cmd": [sys.executable, "tests/test_v262_batch3_large_task_tab_perf.py"], "type": "python"},
    {"name": "v2.6.1 MoviePilot 运维页与手动下载回执", "cmd": ["node", "tests/test_v261_moviepilot_ui.js"], "type": "node"},
    {"name": "v2.6.0 归档和清理计划、连载与回执恢复", "cmd": [sys.executable, "tests/test_v260_archive_plans.py"], "type": "python"},
    {"name": "v2.6.0 季清单预取和整季包取证", "cmd": [sys.executable, "tests/test_season_query_and_pack_evidence.py"], "type": "python"},
    {"name": "v2.6.0 前端预览、计数与订阅预选", "cmd": ["node", "tests/test_v260_workflow_ui.js"], "type": "node"},
    {"name": "v2.5.99 缺集部分在途余集无源转入等待回执、入库后自动收口无资源与新增缺号筛选回归", "cmd": [sys.executable, "tests/test_v2599_partial_exhausted_gap_routing.py"], "type": "python"},
    {"name": "v2.5.98 综艺七大类异常系统治理、Emby花絮智能命名、站点整季包探针与CD2目录直达回归", "cmd": [sys.executable, "tests/test_v2598_variety_anomalies_and_cd2_links.py"], "type": "python"},
    {"name": "v2.5.97 智能分段完整性识别、免手动自动归档与残缺单分段转缺集回归", "cmd": [sys.executable, "tests/test_v2597_smart_segment_auto_archive.py"], "type": "python"},
    {"name": "v2.5.96 Emby原子写UUID刮削临时文件识别与外层清源闭环回归", "cmd": [sys.executable, "tests/test_v2596_uuid_scrape_temp_cleanup.py"], "type": "python"},
    {"name": "v2.5.95 源目录对账、批量清源防限流与TMDB无日期尾集收敛回归", "cmd": [sys.executable, "tests/test_v2595_reconcile_batch_and_undated_tail.py"], "type": "python"},
    {"name": "v2.5.94 确认合并与归档执行自动原地重命名对齐异名归档目录防分裂回归", "cmd": [sys.executable, "tests/test_v2594_alias_archive_rename_and_merge.py"], "type": "python"},
    {"name": "v2.5.93 核对入库断连提示、轮询瞬态重试与重启状态自愈回归", "cmd": [sys.executable, "tests/test_v2593_reconcile_resilience.py"], "type": "python"},
    {"name": "v2.5.92 异常剧集手动复核立体按钮组与单季删除源端闭环回归", "cmd": [sys.executable, "tests/test_v2592_manual_review_buttons_and_discard.py"], "type": "python"},
    {"name": "v2.5.91 待复核目录组卡片差异高亮诊断、归档季集探测与僵尸组收敛回归", "cmd": [sys.executable, "tests/test_v2591_dir_group_card_clarity.py"], "type": "python"},
    {"name": "v2.5.90 整季包跨库重叠集自动去重与增量归档闭环回归", "cmd": [sys.executable, "tests/test_v2590_cross_library_overlap_archive.py"], "type": "python"},
    {"name": "v2.5.89 剧根SVG刮削资产补齐收尾与未知附件待处理留痕回归", "cmd": [sys.executable, "tests/test_v2589_svg_and_shell_followup.py"], "type": "python"},
    {"name": "v2.5.87 异名归档路径自愈对齐与刮削临时文件清源回归", "cmd": [sys.executable, "tests/test_v2587_alias_archive_and_scrape_temp.py"], "type": "python"},
    {"name": "v2.5.86 缺集放弃删源无他季连删剧根与双目录刷新回归", "cmd": [sys.executable, "tests/test_v2586_discard_show_dir.py"], "type": "python"},
    {"name": "v2.5.85 废除合并保留目录与历史遗留原地清理回归", "cmd": [sys.executable, "tests/test_v2585_eliminate_hebing_baoliu.py"], "type": "python"},
    {"name": "v2.5.84 归档分类准入对齐、精准导航与人工强制归档回归", "cmd": [sys.executable, "tests/test_v2584_archive_alignment_and_force.py"], "type": "python"},
    {"name": "v2.5.83 多目录全季合并、空壳自愈与双批量按钮分流回归", "cmd": [sys.executable, "tests/test_v2583_merge_empty_shell_and_batch_split.py"], "type": "python"},
    {"name": "v2.5.53 当前任务识别与附件保全回归", "cmd": [sys.executable, "tests/test_v2553_task_audit.py"], "type": "python"},
    {"name": "v2.5.53 详情与阻塞项展示回归", "cmd": ["node", "tests/test_v2553_frontend.js"], "type": "node"},
    {"name": "v2.5.51 核对队列与批次结果交互", "cmd": ["node", "tests/test_v2551_frontend.js"], "type": "node"},
    {"name": "v2.5.51 推荐处理闭环专项回归", "cmd": [sys.executable, "tests/test_v2551_review_closure.py"], "type": "python"},
    {"name": "v2.5.52 推荐处理与豆瓣通道", "cmd": [sys.executable, "tests/test_v2552_recommended.py"], "type": "python"},
    {"name": "分段及订阅联合操作", "cmd": [sys.executable, "tests/test_governance.py"], "type": "python"},
    {"name": "外文发行名防误报与同TMDB多目录治理验收", "cmd": [sys.executable, "tests/test_release_alias_and_multi_dir.py"], "type": "python"},
    {"name": "补缺选种、站点扩展与整季回退验收", "cmd": [sys.executable, "tests/test_gap_fill_optimization.py"], "type": "python"},
    {"name": "作品归属冲突、跨条目映射与缓存状态验收", "cmd": [sys.executable, "tests/test_identity_and_mapping.py"], "type": "python"},
    {"name": "补缺持久化回执、部分扣减、对账与中止验收", "cmd": [sys.executable, "tests/test_gap_fill_persistence.py"], "type": "python"},
    {"name": "手动处理隐藏与缺集源端删除", "cmd": [sys.executable, "tests/test_manual_actions.py"], "type": "python"},
    {"name": "孤儿任务自愈与生命周期容错", "cmd": [sys.executable, "tests/test_orphan_and_task_lifecycle.py"], "type": "python"},
    {"name": "1. 前端静态契约与 DOM 事件审计", "cmd": ["node", "tests/audit_frontend.js"], "type": "node"},
    {"name": "2. 前端分类决策与卡片渲染契约测试", "cmd": ["node", "tests/test_frontend_logic.js"], "type": "node"},
    {"name": "3. 业务领域核心不变量与用户心智回归测试", "cmd": [sys.executable, "tests/test_domain_invariants.py"], "type": "python"},
    {"name": "4. 初检诊断与异常剧集引擎测试", "cmd": [sys.executable, "tests/test_inspection.py"], "type": "python"},
    {"name": "5. 复核清理与孤儿伴生仲裁测试", "cmd": [sys.executable, "tests/test_review_cleaner.py"], "type": "python"},
    {"name": "6. 归档迁移与源端零残留测试", "cmd": [sys.executable, "tests/test_archiver.py"], "type": "python"},
    {"name": "7. MoviePilot 智能治理双轨分离测试", "cmd": [sys.executable, "tests/test_moviepilot.py"], "type": "python"},
    {"name": "9. 物理安全底线与字幕保护专项测试", "cmd": [sys.executable, "tests/test_phase1_security.py"], "type": "python"},
    {"name": "10. 领域算法多集识别与增量合并测试", "cmd": [sys.executable, "tests/test_phase3_domain.py"], "type": "python"},
    {"name": "11. 跨库集数差分与前端契约审计测试", "cmd": [sys.executable, "tests/test_amw_and_cross_diff.py"], "type": "python"},
    {"name": "12. 执行手册全规范覆盖专项测试", "cmd": [sys.executable, "tests/test_manual_full_coverage.py"], "type": "python"},
    {"name": "13. 压制组防误杀与季前先导特辑归档测试", "cmd": [sys.executable, "tests/test_cmctv_and_specials.py"], "type": "python"},
    {"name": "14. 五模块互斥分流与作品季归并测试", "cmd": [sys.executable, "tests/test_season_classifier.py"], "type": "python"},
    {"name": "15. 真缺集待补模块全场景验收测试 (D01-D09)", "cmd": [sys.executable, "tests/test_v2538_gap_fill_module.py"], "type": "python"},
    {"name": "16. 异常剧集模块全场景验收测试 (v2.5.39)", "cmd": [sys.executable, "tests/test_v2539_anomaly_module.py"], "type": "python"},
    {"name": "17. 同TMDB多目录源端合并与前缀统一验收 (M01-M14)", "cmd": [sys.executable, "tests/test_v2539_directory_merge.py"], "type": "python"},
    {"name": "18. 电影与剧集智能订阅清理验收测试 (v2.5.40)", "cmd": [sys.executable, "tests/test_v2540_subscription_cleaner.py"], "type": "python"},
    {"name": "19. 媒体整理智能修复全场景验收测试 (R01-R33)", "cmd": [sys.executable, "tests/test_transfer_repair.py"], "type": "python"},
    {"name": "20. 离线 P0 安全探针 (8/8 核心防线)", "cmd": [sys.executable, "-B", "p0_probe.py", "."], "type": "python"},
    {"name": "21. 五模块流程重构与智能清理验收 (v2.5.45 G01-G28)", "cmd": [sys.executable, "tests/test_v2545_five_module_refactor.py"], "type": "python"},
    {"name": "24. 异常误报桥接、跨分类归档定位与详情TMDB外链验收 (v2.5.88)", "cmd": [sys.executable, "tests/test_v2588_anomaly_and_cross_archive.py"], "type": "python"},
    {"name": "25. 剧根收尾闭环、同ID嵌套治理与实盘目录账本验收 (v2.6.12 A01-A11)", "cmd": [sys.executable, "tests/test_v2612_directory_ledger_and_root_cleanup.py"], "type": "python"},
    {"name": "26. 实盘账本原生弹窗与外层待收尾前端契约验收 (v2.6.12)", "cmd": ["node", "tests/test_v2612_ledger_ui.js"], "type": "node"},
]

LIVE_SUITES = [
    {"name": "8. 全系统端到端真实服务生命周期测试", "cmd": [sys.executable, "tests/full_system_test.py"], "type": "python"},
    {"name": "22. 真实服务只读契约与并发无锁探针 (18080)", "cmd": [sys.executable, "tests/smoke_real_server.py"], "type": "python"},
    {"name": "23. 原生 Edge Playwright 无头浏览器 E2E 冒烟巡检", "cmd": [sys.executable, "tests/e2e_browser_smoke.py"], "type": "python"},
]

def run_suite(include_live: bool = False, extended: bool = False, jobs: int = 1):
    print("=" * 70)
    print("🚀 启动 MediaFlow 全矩阵自动化回归测试流水线")
    print("=" * 70)

    start_total = time.time()
    results = []
    target_suites = SUITES + (LIVE_SUITES if include_live else [])

    project_root = Path(__file__).resolve().parents[1]
    registered = {Path(arg).name for suite in SUITES for arg in suite["cmd"]}
    extra = [p for p in sorted((project_root / "tests").glob("test_*")) if p.suffix in (".py", ".js") and p.name not in registered]
    if extended:
        for path in extra:
            exe = "node" if path.suffix == ".js" else sys.executable
            target_suites.append({"name": path.name, "cmd": [exe, str(path)], "type": path.suffix})
    else:
        print(f"另有 {len(extra)} 个历史专项，可用 --extended 一并执行。")

    def run_one(s):
        print(f"\n▶ 正在执行套件: 【{s['name']}】...")
        t0 = time.time()
        suite_tmp_dir = tempfile.mkdtemp(prefix="mf-suite-")
        sub_env = os.environ.copy()
        sub_env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(project_root), sub_env.get("PYTHONPATH")]))
        if s not in LIVE_SUITES:
            sub_env = {k: v for k, v in sub_env.items() if not k.startswith("MF_")}
            sub_env.update(MEDIAFLOW_ISOLATED_TEST="1", MF_TMDB_API_KEY="", MF_SOURCE_ROOT="/src",
                           MF_ARCHIVE_ROOT="/dst", MF_LIBRARY_ROOT="/dst")
        sub_env["MF_DATA_DIR"] = suite_tmp_dir
        sub_env["PYTHONIOENCODING"] = "utf-8"
        cmd = s["cmd"]
        if s not in LIVE_SUITES and cmd[0] == sys.executable:
            cmd = [sys.executable, "-B", "tests/offline_suite.py", *(x for x in cmd[1:] if x != "-B")]
        try:
            res = subprocess.run(
                cmd,
                timeout=600,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=sub_env,
                cwd=project_root,
            )
        except subprocess.TimeoutExpired:
            res = subprocess.CompletedProcess(cmd, 124, "", "单套测试超过 600 秒")
        finally:
            shutil.rmtree(suite_tmp_dir, ignore_errors=True)
        cost = time.time() - t0
        passed = (res.returncode == 0)

        results.append({
            "name": s["name"],
            "passed": passed,
            "cost": cost,
            "stdout": res.stdout,
            "stderr": res.stderr
        })

        if passed:
            print(f"  ✓ 测试通过！(耗时 {cost:.2f}s)")
        else:
            print(f"  ✗ 测试失败！(耗时 {cost:.2f}s)")
            print("  --- 错误详情 ---", s["cmd"][-1])
            print(res.stderr or res.stdout)

    with ThreadPoolExecutor(max_workers=1 if include_live else jobs) as pool:
        list(pool.map(run_one, target_suites))
    total_cost = time.time() - start_total
    all_passed = all(r["passed"] for r in results)

    print("\n" + "=" * 70)
    print("📊 MediaFlow 全矩阵自动化测试执行报告卡")
    print("=" * 70)
    for r in results:
        status_symbol = "🟢 PASS" if r["passed"] else "🔴 FAIL"
        print(f"{status_symbol}  {r['name']:<42} ({r['cost']:.2f}s)")

    print("-" * 70)
    print(f"总计耗时: {total_cost:.2f}s | 状态: {'全部通过 (100% PASS)' if all_passed else '存在未通过项'}")
    print("=" * 70)

    if not all_passed:
        sys.exit(1)

if __name__ == "__main__":
    jobs = int(sys.argv[sys.argv.index("--jobs") + 1]) if "--jobs" in sys.argv else 1
    run_suite(jobs=jobs, include_live="--live" in sys.argv[1:], extended="--extended" in sys.argv[1:])
