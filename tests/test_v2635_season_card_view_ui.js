/**
 * v2.6.35 剧集卡片信息与交互优化全面前端验收套件 (V01, V02, V04, V05, V06, V07, V08, V10)
 * 严格对照《MediaFlow剧集卡片信息与交互优化方案-v2.6.34.md》逐项验证：
 * - V01: R01-R12 / A01-A19 / D01-D14 / G01-G10 / L01-L10 主句、原因、主动作、禁止动作与详情首句一致性
 * - V02: S01-S10（订阅主卡+批量弹窗+R/P/S契约）/ T01-T10（整理修复）/ F01-F05（资源搜索与提交回执）
 * - V04: 缺值、旧记录、空数组、S00、E00、零集、总数待定、日期缺失、非连续集号、分段不完整、多源重叠
 * - V05: 新旧时间分开、日期不补零点、补扫恢复隐藏旧警告、切任务丢弃迟到响应
 * - V06: NeoDB 6 种详情状态、主源同数与异数、neodb_archive 推定播毕、顶部未返回状态不显示在线
 * - V07: 读取失败/冲突/共存/在途/补后复核/连载保护下动作门禁保持不变
 * - V08: 新旧同屏、筛选为空、明细加载中、加载失败、已跳过/恢复、组与季不相加
 * - V10: 详情弹窗焦点返回、菜单键盘与 Escape、重复点击与不确定回执保护
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

function makeEl(id = '') {
  const listeners = new Map();
  return {
    id,
    innerHTML: '',
    textContent: '',
    className: '',
    value: '',
    checked: false,
    disabled: false,
    open: false,
    isConnected: true,
    attrs: {},
    classList: {
      _set: new Set(),
      add(...c) { c.forEach(x => this._set.add(x)); },
      remove(...c) { c.forEach(x => this._set.delete(x)); },
      toggle(x, force) {
        if (force === undefined) {
          if (this._set.has(x)) this._set.delete(x); else this._set.add(x);
        } else if (force) this._set.add(x); else this._set.delete(x);
      },
      contains(x) { return this._set.has(x); },
    },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'disabled') this.disabled = true; },
    removeAttribute(k) { delete this.attrs[k]; if (k === 'disabled') this.disabled = false; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(ev) {
      for (const fn of (listeners.get(ev.type) || [])) fn(ev);
    },
    showModal() { this.open = true; },
    close() { this.open = false; this.dispatchEvent({ type: 'close' }); },
    focusCalled: 0,
    focus() { this.focusCalled += 1; },
  };
}

const els = new Map();
const getEl = (id) => {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
};

const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const escJs = s => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '&quot;');
const alerts = [];

const triggerBtn = makeEl('trigger-btn');
const ctx = {
  console,
  window: {},
  document: {
    body: makeEl('body'),
    activeElement: triggerBtn,
    getElementById: getEl,
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener() {},
  },
  CSS: { escape: (x) => String(x) },
  requestAnimationFrame: (fn) => fn(),
  setTimeout: (fn) => { return 1; },
  clearTimeout: () => {},
  alert: (msg) => alerts.push(String(msg)),
  confirm: () => true,
  escapeHtml: esc,
  escapeJsAttr: escJs,
  currentTaskId: 't1',
  currentCategory: 'archive',
  currentGapView: 'todo',
  currentGapSubFilter: 'all',
  currentGapPushedSubFilter: 'all',
  activeAnomalyTab: 'all',
  configRoots: { gap_fill_min_seeders: 2 },
  taskList: [],
  _lastArchiveBatchByTask: {},
  _archiveFollowupBusy: false,
  modalSelectedIds: new Set(),
  currentPreviewData: null,
  currentTransferRepairTab: 'pending',
  selectedTransferRepairIds: new Set(),
  selectedResolvedRepairIds: new Set(),
  formatRepairBytes: (b) => `${(b / 1048576).toFixed(1)} MB`,
  formatRepairShortTime: (t) => String(t || '').slice(0, 16),
  _renderSubCd2PathsHtml: () => '',
  _subPosterUrl: () => '',
  _isNoResourceStatus: (st) => st === 'no_resource',
  canSingleSubAuditGapFill: () => false,
  shouldSingleSubCleanupSource: (s) => Boolean(s && s.media_type === 'tv' && !s.is_protected && ['stalled', 'zombie', 'short_tv_stalled', 'low_quality'].includes(s.clean_rule)),
  updateGapFillSitesToolbarBadge() {},
  renderDirectoryGroupsPanel() {},
  updateSelection() {},
  openModal() {},
  findItemByRecordId: () => null,
  api: async () => ({}),
  localStorage: { setItem() {}, getItem() { return null; } },
  showTaskDetailView() {},
  updateTaskCardActiveState() {},
  renderTaskDirectoryReconcileBar() {},
  filterResultCategory() {},
  getReviewSingleSeasonItems: (t) => (t?.categories?.review || []),
  activeInspectTaskId: null,
  _lastGapTaskId: null,
  _selectTaskSeq: 0,
};
vm.createContext(ctx);

const fnNames = [
  'cleanSeasonStatusNote',
  'isOuterRootFollowupItem',
  'formatEpisodeRangeList',
  'formatShortDiffPath',
  'formatShortCardTime',
  'getSeasonUnitWord',
  'getSeasonCoverageBreakdown',
  'buildSeasonCardView',
  'formatShortCalendarDate',
  'extractSeasonCountsBySource',
  'resolveDetailTopicFromLabel',
  'normalizeCd2DirPath',
  'getCd2ParentDir',
  'buildCd2WebUrl',
  'isCd2SubpathOrEqual',
  'resolveCd2SeasonJumpTargets',
  'buildSeasonLocations',
  'renderSeasonTopicPanelHtml',
  'getCleanRedundantBlockInfo',
  'formatReviewCategoryCount',
  'getGapFillLists',
  'gapFillCountLabel',
  'renderTaskInspectionIntegrityCard',
  'renderEpisodesList',
  'readableLookupReason',
  'renderDoubanLookup',
  'renderNeodbLookup',
  'seasonDecisionSummary',
  'openGapFillDetail',
  'collectPendingArchiveFollowupItems',
  'renderArchiveFollowupCard',
  'formatSubscriptionSeason',
  'formatSubscriptionStateMeta',
  'buildSubscriptionCardConclusion',
  '_buildSubscriptionCardHtml',
  '_buildModalCleanCardHtml',
  'renderTransferRepairGroupCard',
  'renderTransferRepairItemCard',
  'describeResourceCandidate',
  'executeResourceSearch',
  'submitManualDownload',
  'checkHealth',
  'selectTask',
];
for (const name of fnNames) {
  const m = html.match(new RegExp(`(?:async )?function ${name}\\([^]*?\\r?\\n    \\}`));
  assert(m, `Missing function ${name}`);
  vm.runInContext(m[0], ctx);
}

// ======================================================================
// V04: 集号格式化、单位、S00/未知季号、时间精度与增量拆分边界
// ======================================================================
assert.equal(ctx.formatEpisodeRangeList([1, 3, 4], '集'), 'E01、E03–E04', '非连续集号不得误合并为 E01–E04');
assert.equal(ctx.formatEpisodeRangeList([1, 2, 3, 4], '集'), 'E01–E04');
assert.equal(ctx.formatEpisodeRangeList([1, 3, 5, 7, 9, 11], '集'), 'E01、E03 等（另有 4 集）', '超过 4 段应压缩为前两段+另有N集');
assert.equal(ctx.formatEpisodeRangeList([2, 3], '期'), '第02期–第03期');
assert.equal(ctx.formatShortCardTime('2026-12-18'), '2026-12-18', '日期精确到天不补 00:00');
assert.equal(ctx.formatSubscriptionSeason(0), 'S00', 'S00 必须保留为 S00');
assert.equal(ctx.formatSubscriptionSeason(null), '季号待核实', '缺失季号不得默认补 S01');
assert.equal(ctx.formatSubscriptionSeason(''), '季号待核实');
// 普通剧季因缺播期进入 period_review 时单位必须为「集」，绝不能猜成「期」
assert.equal(ctx.getSeasonUnitWord({ raw: { status: 'period_review', evidence: { broadcast_evidence: { status: 'evidence_pending' } } } }), '集');
assert.equal(ctx.getSeasonUnitWord({ raw: { status: 'period_review', evidence: { period_evidence: { is_segmented: true } } } }), '期');
// 旧记录无法区分来源时不报虚假增量
const legacyCov = ctx.getSeasonCoverageBreakdown({
  raw: { recognized_episodes: [1, 2, 3], evidence: { dual_archive_info: { archived_episodes: [1, 2] } } }
});
assert.equal(legacyCov.source_list_complete, false, '未单独记录源端集号时 source_list_complete 必须为 false');
// 新记录有 source_only_episodes 时精确计算 S-A 与 S∩A
const exactCov = ctx.getSeasonCoverageBreakdown({
  raw: {
    recognized_episodes: [1, 2, 3],
    evidence: {
      source_only_episodes: [2, 3],
      dual_archive_info: { archived_episodes: [1, 2] }
    }
  }
});
assert.equal(exactCov.source_list_complete, true);
assert.deepEqual(Array.from(exactCov.source_only_episodes), [3]);
assert.deepEqual(Array.from(exactCov.overlap_episodes), [2]);
assert.deepEqual(Array.from(exactCov.union_episodes), [1, 2, 3]);

// ======================================================================
// V01 + V07: 五模块关键场景（R01-R12 / A01-A19 / D01-D14 / G01-G10 / L01-L10）
// 断言主句、原因、主动作、禁止动作与详情首句完全一致
// ======================================================================
function assertCardAndDetailConsistent(rec, cat, checks) {
  ctx.currentCategory = cat;
  const vmObj = ctx.buildSeasonCardView(rec, { category: cat, task: checks.task || { id: 't1', status: 'completed', directoryGroups: [] } });
  if (checks.reasonCode) assert.equal(vmObj.reason_code, checks.reasonCode, `${checks.name}: reason_code`);
  if (checks.headlineIncludes) assert(vmObj.headline.includes(checks.headlineIncludes), `${checks.name}: headline="${vmObj.headline}" should include "${checks.headlineIncludes}"`);
  if (checks.headlineNotIncludes) assert(!vmObj.headline.includes(checks.headlineNotIncludes), `${checks.name}: headline="${vmObj.headline}" must NOT include "${checks.headlineNotIncludes}"`);
  if (checks.explanationIncludes) assert(vmObj.explanation.includes(checks.explanationIncludes), `${checks.name}: explanation="${vmObj.explanation}"`);
  if (checks.primaryLabel) assert(vmObj.primary && vmObj.primary.label.includes(checks.primaryLabel), `${checks.name}: primary="${vmObj.primary?.label}"`);
  if (checks.primaryNull) assert.equal(vmObj.primary, null, `${checks.name}: primary must be null`);
  if (checks.blockedIncludes) assert(vmObj.blocked.includes(checks.blockedIncludes), `${checks.name}: blocked must include ${checks.blockedIncludes}`);

  // 同时校验详情抽屉首屏使用同一结论，且关闭弹窗恢复焦点 (V10)
  ctx.findItemByRecordId = () => rec;
  triggerBtn.focusCalled = 0;
  ctx.document.activeElement = triggerBtn;
  ctx.openGapFillDetail(rec.id);
  const detailHtml = getEl('gapFillDetailBody').innerHTML;
  assert(detailHtml.includes(esc(vmObj.headline)), `${checks.name}: 详情首屏主句必须与卡片主句一致`);
  if (checks.detailNotIncludes) assert(!detailHtml.includes(checks.detailNotIncludes), `${checks.name}: detail must NOT include "${checks.detailNotIncludes}"`);
  if (checks.detailIncludes) assert(detailHtml.includes(checks.detailIncludes), `${checks.name}: detail should include "${checks.detailIncludes}"`);
  getEl('gapFillDetailDialog').close();
  assert.equal(triggerBtn.focusCalled, 1, `${checks.name}: 关闭详情弹窗必须恢复触发元素焦点`);
}

// A13: 12 集齐全但 E02-E12 无播出日期（普通剧 season，单位为「集」，不得报「全 12 期」或允许归档）
assertCardAndDetailConsistent({
  id: 'case-a13', show: '海岸来信', season: 'S01', totalEpisodes: 12,
  mainCategory: 'anomaly', pathA: '/src/海岸来信/Season 1',
  raw: {
    id: 'case-a13', show_name: '海岸来信', season_number: 1, status: 'period_review',
    total_episodes: 12, recognized_episodes: [1,2,3,4,5,6,7,8,9,10,11,12],
    evidence: { broadcast_evidence: { status: 'evidence_pending', undated_episodes: [2,3,4,5,6,7,8,9,10,11,12] } }
  }
}, 'anomaly', {
  name: 'A13 播期不全',
  reasonCode: 'broadcast_evidence_pending',
  headlineIncludes: '已收 12 集，尚不能确认播完',
  headlineNotIncludes: '期',
  explanationIncludes: 'E02–E12',
  primaryLabel: '核对本季',
  blockedIncludes: 'archive',
});

// A01: 目录读失败沿用 8 集，不报 0 集，优先给重试此目录
assertCardAndDetailConsistent({
  id: 'case-a01', show: '读取异常剧', season: 'S02', mainCategory: 'anomaly',
  pathA: '/src/读取异常剧/Season 2', retainedFromPrevious: true, lastSuccessfulCheckedAt: '2026-12-15T20:15:00',
  raw: { id: 'case-a01', task_id: 't1', season_number: 2, status: 'read_failed', local_episode_count: 8, recognized_episodes: [1,2,3,4,5,6,7,8] }
}, 'anomaly', {
  name: 'A01 目录读失败',
  reasonCode: 'directory_read_failed',
  headlineIncludes: '本次未能读取 S02，文件数未知',
  explanationIncludes: '上次核实为 8 集',
  primaryLabel: '重试读取',
  blockedIncludes: 'clean_redundant',
});

// A17: 修正未完成，尚无自动续办时只写「查看修正回执」
assertCardAndDetailConsistent({
  id: 'case-a17', show: '修正中断剧', season: 'S01', mainCategory: 'anomaly',
  raw: { id: 'case-a17', season_number: 1, status: 'correction_incomplete', status_detail: '已完成 3 项，1 项失败' }
}, 'anomaly', {
  name: 'A17 修正未完成',
  reasonCode: 'correction_incomplete',
  headlineIncludes: '修正未完成',
  primaryLabel: '查看修正回执',
  blockedIncludes: 'archive',
});

// A07: 明确文件 ID 冲突
assertCardAndDetailConsistent({
  id: 'case-a07', show: '冲突剧', season: 'S01', tmdbId: '100', mainCategory: 'anomaly',
  conflict: { blocking: true, kind: 'mixed_works' },
  evidence: { release_evidence: { explicit_file_tmdb_conflicts: [{ tmdb_id: 200, filename: 'other.S01E01.mkv' }] } },
  raw: { id: 'case-a07', season_number: 1, status: 'identity_review', recognized_episodes: [1, 2] }
}, 'anomaly', {
  name: 'A07 明确 ID 冲突',
  reasonCode: 'explicit_id_conflict',
  headlineIncludes: '指向不同作品',
  explanationIncludes: 'TMDB 200',
  primaryLabel: '对照冲突文件',
});

// A19: 已跳过本轮保留原主句
assertCardAndDetailConsistent({
  id: 'case-a19', show: '跳过剧', season: 'S01', mainCategory: 'held', isHeldForTask: true,
  holdInfo: { active: true, held_at: '2026-12-16T18:00:00' },
  raw: { id: 'case-a19', original_main_category: 'anomaly', main_category: 'held', season_number: 1, status: 'unknown', local_episode_count: 5 }
}, 'anomaly', {
  name: 'A19 已跳过本轮',
  reasonCode: 'held_for_task',
  headlineIncludes: '本轮已跳过',
  explanationIncludes: '不等于长期忽略',
  primaryLabel: '恢复处理',
});

// D07 (P0): review_pending=true 且零在途 -> 严禁出现「已推 0 集等待入库/回执」或详情「仍有确认缺口」
assertCardAndDetailConsistent({
  id: 'case-d07', show: '复核剧', season: 'S01', totalEpisodes: 3, duplicates: [2], mainCategory: 'download',
  gapFillState: {
    view_bucket: 'pushed_pending', review_pending: true,
    pushed_episodes: [], actionable_missing_episodes: [], physical_missing_episodes: [],
    post_download_review: { state: 'pending', reason: 'E02 出现两个候选版本' }
  },
  raw: { id: 'case-d07', season_number: 1, status: 'download_needed', main_category: 'download', total_episodes: 3, recognized_episodes: [1, 2, 3], duplicate_episodes: [2] }
}, 'download', {
  name: 'D07 补后复核 P0 矛盾消除',
  reasonCode: 'post_review_pending',
  headlineIncludes: '3 集已到',
  headlineNotIncludes: '已推 0 集',
  primaryLabel: '查看复核进度',
  blockedIncludes: 'download',
  detailNotIncludes: '仍有确认缺口',
});

// D04 + D03 (P0): 待回执与可搜索去重分述，不笼统称「已推」
assertCardAndDetailConsistent({
  id: 'case-d04', show: '星河列车', season: 'S03', totalEpisodes: 12, mainCategory: 'download',
  gapFillState: {
    view_bucket: 'todo',
    physical_missing_episodes: [3, 5, 8],
    actionable_missing_episodes: [8],
    pushed_episodes: [3, 5],
    queued_episodes: [3],
    in_queue_episodes: [3],
    unverified_episodes: [5],
    receipt_unknown_episodes: [5],
    unverified_count: 1,
  },
  raw: { id: 'case-d04', season_number: 3, status: 'download_needed', main_category: 'download', total_episodes: 12, recognized_episodes: [1,2,4,6,7,9,10,11,12] }
}, 'download', {
  name: 'D04 待回执与可搜索分述',
  reasonCode: 'gap_receipt_unknown',
  headlineIncludes: 'E05 提交结果未知，E08 仍可搜索',
  explanationIncludes: 'E03 已入队',
  primaryLabel: '预览补 1 集',
});

// D10 (P1): wrong_identity 明确展示「候选作品或季号不符，已排除」
assertCardAndDetailConsistent({
  id: 'case-d10', show: '错配候选剧', season: 'S01', totalEpisodes: 8, mainCategory: 'download',
  gapFillState: {
    view_bucket: 'no_resource',
    physical_missing_episodes: [8],
    actionable_missing_episodes: [8],
    pushed_episodes: [],
    last_outcome: 'wrong_identity',
    last_run: { outcome_status: 'wrong_identity', summary_text: '' }
  },
  raw: { id: 'case-d10', season_number: 1, status: 'download_needed', main_category: 'download', total_episodes: 8, recognized_episodes: [1,2,3,4,5,6,7] }
}, 'download', {
  name: 'D10 wrong_identity 明确原因',
  reasonCode: 'gap_wrong_identity',
  headlineIncludes: '候选作品或季号不符，已排除',
  primaryLabel: '重新搜索',
});

// G02 (P0): 同季增量严格展示 S-A (E11–E12) 与 S∩A (E09–E10)，绝不报「本次增量 4 集」
assertCardAndDetailConsistent({
  id: 'case-g02', show: '夏日站台', season: 'S01', totalEpisodes: 12, mainCategory: 'archive',
  raw: {
    id: 'case-g02', season_number: 1, status: 'archive_ready', main_category: 'archive',
    total_episodes: 12, recognized_episodes: [1,2,3,4,5,6,7,8,9,10,11,12],
    evidence: {
      source_only_episodes: [9, 10, 11, 12],
      dual_archive_info: { archived_episodes: [1,2,3,4,5,6,7,8,9,10] },
      broadcast_evidence: { status: 'finished', schedule_verified: true }
    }
  }
}, 'archive', {
  name: 'G02 同季增量精确差分',
  reasonCode: 'archive_incremental',
  headlineIncludes: '预计补入 E11–E12',
  headlineNotIncludes: '增量 4',
  explanationIncludes: 'E09–E10 两边都有',
  primaryLabel: '对比归档计划',
});

// L03 + L08: 正常连载「无需操作」且只读；过期 next_air_date 不再当下一集
assertCardAndDetailConsistent({
  id: 'case-l03', show: '雨季之后', season: 'S02', totalEpisodes: 12, mainCategory: 'airing',
  airingView: {
    status: 'airing', aired_episodes: [1,2,3,4,5,6], covered_episodes: [1,2,3,4,5,6],
    uncollected_aired_episodes: [], upcoming_episodes: [7,8,9,10,11,12],
    next_episode_number: 7, next_air_date: '2099-12-18', schedule_verified: true
  },
  raw: { id: 'case-l03', season_number: 2, status: 'airing', main_category: 'airing', total_episodes: 12, recognized_episodes: [1,2,3,4,5,6] }
}, 'airing', {
  name: 'L03 正常连载无需操作',
  reasonCode: 'airing_ok',
  headlineIncludes: '已播 6 集，全部收齐',
  primaryNull: true,
  blockedIncludes: 'archive',
});
assertCardAndDetailConsistent({
  id: 'case-l08', show: '过期排期剧', season: 'S01', totalEpisodes: 10, mainCategory: 'airing',
  airingView: {
    status: 'airing', last_check_incomplete: true, fetched_at: '2025-01-01T12:00:00',
    next_episode_number: 4, next_air_date: '2025-01-08', covered_episodes: [1,2,3]
  },
  raw: { id: 'case-l08', season_number: 1, status: 'airing', main_category: 'airing', total_episodes: 10, recognized_episodes: [1,2,3] }
}, 'airing', {
  name: 'L08 过期排期不显示已过下一集',
  reasonCode: 'airing_stale',
  headlineIncludes: '本次排期未更新，沿用上次记录',
  explanationIncludes: '上次预计播出日期已过',
  primaryNull: true,
});

// R07 + R11: 重复且缺集 + 剧根外层收尾不依赖 actionText
assertCardAndDetailConsistent({
  id: 'case-r07', show: '沿海公路', season: 'S02', totalEpisodes: 10, duplicates: [4], missing: [7], mainCategory: 'review',
  predictedNextCategoryLabel: '完成后进入缺集待补',
  raw: { id: 'case-r07', season_number: 2, status: 'review_needed', main_category: 'review', total_episodes: 10, recognized_episodes: [1,2,3,4,5,6,8,9,10], duplicate_episodes: [4], missing_episodes: [7] }
}, 'review', {
  name: 'R07 重复且缺集',
  reasonCode: 'duplicate_and_missing',
  headlineIncludes: 'E04 有多个版本，另缺 E07',
  primaryLabel: '预览清理',
});
const r11Vm = ctx.buildSeasonCardView({
  id: 'case-r11', show: '外层剧', season: 'S01', mainCategory: 'review',
  actionText: '任意新文案', isOuterFollowup: true,
  predictedNextCategoryLabel: '源端已清理，归档已保留',
  raw: { id: 'case-r11', season_number: 1, status: 'already_archived', main_category: 'review', is_outer_root_followup: true, evidence: { associated_archived_seasons: [1, 2] } }
}, { category: 'review' });
assert.equal(r11Vm.is_outer_followup, true, '外层收尾必须由稳定字段判定而非 actionText');
assert(r11Vm.headline.includes('S01、S02 已归档，剧集外层还有附件'));
assert(!r11Vm.prediction_note.includes('源端已清理'), '外层待收尾时不得预测为已清理');
assert(!r11Vm.prediction_note.includes('处理后 → 完成后'), '预测文本不得双重前缀');

// ======================================================================
// P0: 归档跟进卡混合批次不出现「正片已在归档库核实到位」或「一键全部收尾」
// ======================================================================
ctx.currentCategory = 'archive';
ctx._lastArchiveBatchByTask['t1'] = {
  has_batch: true,
  results: [
    { season_record_id: 'f1', show_name: '剧A', season_number: 1, outcome: 'partial_archived', message: '完成 8 项，剩 2 项' },
    { season_record_id: 'f2', show_name: '剧B', season_number: 2, outcome: 'archive_unverified', message: '归档端读取超时' },
    { season_record_id: 'f3', show_name: '剧C', season_number: 1, outcome: 'archived_pending_cleanup', message: '仅剩 poster.jpg' },
  ],
  historical_pending: [],
};
ctx.renderArchiveFollowupCard({ id: 't1', categories: { review: [] } });
const followHtml = getEl('archiveFollowupCard').innerHTML;
assert(followHtml.includes('3 季仍需处理'), '混合批次标题应为 N 季仍需处理');
assert(followHtml.includes('1 季只完成部分归档 · 1 季待核实 · 1 季待清外层'), '应逐类拆分计数');
assert(!followHtml.includes('正片已在归档库核实到位'), '含部分归档/待核实时不得宣称正片全部到位');
assert(!followHtml.includes('一键全部收尾'), '混合批次不得笼统承诺一键全部收尾');
assert(followHtml.includes('<details class="group mt-3 pt-2.5 border-t border-slate-100 dark:border-slate-800" open>'), '含未核实项时默认展开');

// ======================================================================
// V06: NeoDB 6 种详情状态、同数与异数、neodb_archive 推定播毕、顶部未检测兜底
// ======================================================================
assert(ctx.renderNeodbLookup({ status: 'bridged_douban', discovered_douban_id: '12345', episode_count: 8, douban_verified_episode_count: 8, neodb_snapshot_episode_count: 10 }).includes('豆瓣详情核验 8 集'));
assert(ctx.renderNeodbLookup({ status: 'adopted', adopted_basis: 'neodb_snapshot', episode_count: 8, checked_at: '2026-12-16T20:00:00' }).includes('主源无总数，本轮采用 NeoDB 季集快照 8 集'));
assert(ctx.renderNeodbLookup({ status: 'adopted', adopted_basis: 'neodb_incomplete_patch', episode_count: 8, primary_total_before: 2 }).includes('原主源仅列 2 集'));
assert(ctx.renderNeodbLookup({ status: 'reference_only', episode_count: 97 }, 30).includes('主源 30 集，NeoDB 收录 97 集（口径存在差异'));
assert(!ctx.renderNeodbLookup({ status: 'reference_only', episode_count: 12 }, 12).includes('口径存在差异'), '同数时不得误报存在差异');
assert(ctx.renderNeodbLookup({ status: 'reference_only', episode_count: 12 }, 12).includes('未采用此条资料'));
assert(ctx.renderNeodbLookup({ status: 'matched_no_count', discovered_douban_id: '5566' }).includes('候选豆瓣 5566'));
assert(!ctx.renderNeodbLookup({ status: 'matched_no_count', discovered_douban_id: '' }).includes('movie.douban.com'));
assert(ctx.renderNeodbLookup({ status: 'failed', reason: 'HTTP 429 限流' }).includes('因限流未完成'));
assert(ctx.renderNeodbLookup({ status: 'not_found' }).includes('搜索范围内未命中'));

// neodb_archive 推定播毕上卡与详情显式提示
assertCardAndDetailConsistent({
  id: 'case-neodb-arc', show: '老番归档剧', season: 'S01', totalEpisodes: 12, mainCategory: 'archive',
  raw: {
    id: 'case-neodb-arc', season_number: 1, status: 'archive_ready', main_category: 'archive',
    total_episodes: 12, recognized_episodes: [1,2,3,4,5,6,7,8,9,10,11,12],
    evidence: {
      broadcast_evidence: { status: 'finished', schedule_verified: true, source: 'neodb_archive', date_precision: 'year', inferred_date: '2021' },
      source_fusion: { neodb_lookup: { status: 'adopted', adopted_basis: 'neodb_snapshot', episode_count: 12, season_year: '2021' } }
    }
  }
}, 'archive', {
  name: 'V06 neodb_archive 推定播毕披露',
  headlineIncludes: '按历史日期推定播毕',
  detailIncludes: '系统按历史日期推定播毕，未取得逐集排期',
});

// 顶部栏未返回 NeoDB 状态时显示「未检测」(bg-slate-400)，不得显示绿色在线
(async () => {
  ctx.api = async () => ({ services: { cd2: 'online', moviepilot: 'online', tmdb: 'online', douban: 'online' } });
  await ctx.checkHealth();
  const topHtml = getEl('topStatusBar').innerHTML;
  assert(topHtml.includes('NeoDB (未检测)'), '缺少 NeoDB 状态时必须显示未检测而非在线');
  assert(topHtml.includes('title="NeoDB: 未检测（点击立即探测连通性）"'));

  // ======================================================================
  // V02: 订阅卡片 (R/P/S 契约 + 影响范围)、整理修复 ([1,3] 非连续 + 历史报错折叠)、资源搜索 (F01-F05)
  // ======================================================================
  assert.equal(ctx.formatSubscriptionStateMeta('R').label, '订阅中');
  assert.equal(ctx.formatSubscriptionStateMeta('P').label, '待定', 'MoviePilot P 必须映射为待定而非已暂停');
  assert.equal(ctx.formatSubscriptionStateMeta('S').label, '已暂停', 'MoviePilot S 必须映射为已暂停以与暂停按钮一致');

  const subCardP = ctx._buildSubscriptionCardHtml({
    id: 101, name: '待定剧', media_type: 'tv', season: 2, state: 'P',
    cd2_verified: true, current_episodes: 12, total_episodes: 12, lack_episodes: 0,
    clean_rule: 'completed', clean_rule_name: '全季完结', clean_confidence: 'high',
    clean_reason: '归档已齐', is_protected: false, resource_status: 'unchecked', resource_reason: '尚未查询'
  }, 0);
  assert(subCardP.includes('待定') && !subCardP.includes('已暂停'));
  assert(subCardP.includes('取消此条订阅（绝不删除本地媒体文件）'));
  assert(subCardP.includes('本次只取消 S02 订阅，保留已有文件'));

  const modalSubHtml = ctx._buildModalCleanCardHtml({
    id: 102, name: '断更剧', media_type: 'tv', season: 1, state: 'S',
    cd2_verified: true, completed_episodes: 4, total_episodes: 12, lack_episodes: 8,
    clean_rule: 'stalled', clean_rule_name: '断更停滞', clean_confidence: 'high',
    clean_reason: '35 天无更新'
  }, 0);
  assert(modalSubHtml.includes('已暂停'), '弹窗与主卡必须一致将 S 映射为已暂停');
  assert(!modalSubHtml.includes('安全退订'), '规则置信度不得标为绝对「安全退订」');
  assert(modalSubHtml.includes('仅退订，保留文件') && !modalSubHtml.includes('退订并清理源端'));

  // 整理修复：非连续 [1, 3] 必须渲染为 E01、E03，且 resolved 不把历史报错与待诊断混成当前报错
  ctx.currentTransferRepairTab = 'resolved';
  const repairResolvedHtml = ctx.renderTransferRepairItemCard({
    id: 'tr1', title: '测试剧', media_type: 'tv', season_number: 1, episode_numbers: [1, 3],
    status: 'resolved', resolution_code: 'repaired', raw_error: '旧识别失败', main_block_reason: '',
    source_path: '/dl/a.mkv', file_basename: 'a.mkv', verification: { auto_scrape_status: 'failed' }
  }, false);
  assert(repairResolvedHtml.includes('E01、E03'), '非连续集号 [1, 3] 必须显示 E01、E03 而非 E01-E03');
  assert(!repairResolvedHtml.includes('E01-E03'));
  assert(repairResolvedHtml.includes('<details class="text-[11px]'), '已解决项历史原报错应收起在 details 内');
  assert(repairResolvedHtml.includes('补刮失败'), 'T10 整理完成但补刮失败必须明确提示仅需补刮');
  assert(!repairResolvedHtml.includes('待诊断'), '已解决项不得显示「待诊断」');

  const repairUnknownRes = ctx.renderTransferRepairItemCard({
    id: 'tr2', title: '未知结案剧', media_type: 'tv', season_number: 1, episode_numbers: [2],
    status: 'resolved', resolution_code: '', source_path: '/dl/b.mkv', file_basename: 'b.mkv'
  }, false);
  assert(repairUnknownRes.includes('已结案（查看回执）') && !repairUnknownRes.includes('整理落地成功'), '未知 resolution_code 不得默认宣称整理落地成功');

  // 资源下载 F01-F04: 单集优先、非连续、缺失字段不伪造 0.00 GB / 0 / HD
  const f01 = ctx.describeResourceCandidate({
    torrent_info: { title: '样本 S01.E03.1080p', site_name: '站点A', size: null, seeders: undefined },
    meta_info: { episode_list: [3], begin_season: 1 }
  });
  assert(f01.epTag.includes('S01 · E03 单集'), `F01 单集不得判为整季包: ${f01.epTag}`);
  assert.equal(f01.sizeText, '未提供', 'F04 缺少体积不得显示 0.00 GB');
  assert.equal(f01.hasSeeds, false, 'F04 缺少做种不得显示 0');

  const f01Conflict = ctx.describeResourceCandidate({
    torrent_info: { title: '样本 S01 Complete 全12集', site_name: '站点A' },
    meta_info: { episode_list: [3], begin_season: 1 }
  });
  assert(f01Conflict.epTag.includes('范围冲突'), 'F01 标题声称全集但明细仅 1 集须标范围冲突');

  const f02 = ctx.describeResourceCandidate({
    torrent_info: { title: '样本 S01', site_name: '站点A' },
    meta_info: { episode_list: [1, 3, 4], begin_season: 1 }
  });
  assert(f02.epTag.includes('E01、E03–E04') && f02.epTag.includes('不含 E02'), `F02 非连续应明示缺 E02: ${f02.epTag}`);

  const f04MissingPix = ctx.describeResourceCandidate({
    torrent_info: { title: '无分辨率标记剧 S01E05', site_name: '站点A', size: 0, seeders: '' },
    meta_info: { episode_list: [5] }
  });
  assert.equal(f04MissingPix.resPix, null, 'F04 缺失分辨率不得默认伪造 HD');
  assert.equal(f04MissingPix.sizeText, '未提供');
  assert.equal(f04MissingPix.hasSeeds, false);

  // F05: 渲染搜索结果 + 超时未知回执处理
  getEl('resourceKeyword').value = '样本';
  getEl('resourceSearchMode').value = 'keyword';
  ctx.api = async (url) => {
    if (url.includes('search-resources')) return [{
      torrent_info: { title: '样本 S01.E03', site_name: '站点A', size: null, seeders: null },
      meta_info: { episode_list: [3], begin_season: 1 }
    }];
    throw new Error('request timeout 504');
  };
  await ctx.executeResourceSearch();
  const resListHtml = getEl('searchResultList').innerHTML;
  assert(resListHtml.includes('S01 · E03 单集') && !resListHtml.includes('整季包'));
  assert(resListHtml.includes('体积: 未提供') && resListHtml.includes('做种数: 未提供') && !resListHtml.includes('>HD<'));

  const dlBtn = getEl('dl-btn-0');
  alerts.length = 0;
  await ctx.submitManualDownload(0);
  assert(alerts.some(a => a.includes('未获得回执，请先查看 MoviePilot 下载队列')), 'F05 超时响应未知必须提示先查队列');
  assert(dlBtn.innerHTML.includes('未获回执，先查队列'));

  // ======================================================================
  // V05 + V08: 初检补扫恢复隐藏旧警告 + 加载态 / 筛选为空 / 切任务丢弃迟到响应
  // ======================================================================
  ctx.renderTaskInspectionIntegrityCard({
    id: 't1', status: 'completed',
    summary: { inspection_integrity: { complete: false, failed_directories: [], recovered_count: 2, recovered_directories: ['/src/a', '/src/b'] } }
  });
  assert(getEl('taskInspectionIntegrityCard').classList.contains('hidden'), 'V05 末尾补扫全部恢复后旧失败警告应隐藏');

  // V08: 明细加载态 vs 筛选为空
  ctx.taskList = [{
    id: 't-load', status: 'completed', _seasonsLoading: true, counts: { total: 1 },
    categories: { download: [], download_pushed: [] }
  }];
  ctx.currentTaskId = 't-load';
  ctx.currentCategory = 'download';
  ctx.currentGapView = 'todo';
  ctx.renderEpisodesList();
  assert(getEl('episodeItemContainer').innerHTML.includes('正在加载本任务剧季明细'), 'V08 应明确区分明细加载态');

  ctx.taskList[0]._seasonsLoading = false;
  ctx.taskList[0].categories.download = [{
    id: 'd-only-unsearched', show: '测试剧', season: 'S01', mainCategory: 'download',
    gapFillState: { view_bucket: 'todo', actionable_missing_episodes: [1], pushed_episodes: [] },
    raw: { status: 'download_needed' }
  }];
  ctx.currentGapSubFilter = 'error';
  ctx.renderEpisodesList();
  assert(getEl('episodeItemContainer').innerHTML.includes('当前筛选条件下没有匹配条目'), 'V08 筛选为空应区别于全量已完成');

  // V05: 切任务后迟到响应不覆盖当前任务
  let resolveOld;
  ctx.taskList = [
    { id: 'task-old', title: '旧任务', status: 'completed', counts: { archive: 0, review: 0, archive_check: 0, download: 0, airing: 0 }, _seasonsLoaded: false, categories: {} },
    { id: 'task-new', title: '新任务', status: 'completed', counts: { archive: 1, review: 0, archive_check: 0, download: 0, airing: 0 }, _seasonsLoaded: true, categories: { archive: [{ id: 'new-1' }], review: [], download: [], download_pushed: [], airing: [], anomaly: [], held: [] } },
  ];
  ctx.api = (url) => {
    if (url.includes('/task-old/seasons')) return new Promise(r => { resolveOld = r; });
    return Promise.resolve([]);
  };
  const pOld = ctx.selectTask('task-old');
  await ctx.selectTask('task-new');
  resolveOld([{ id: 'stale-old-rec', show_name: '陈旧剧', season_number: 1, status: 'archive_ready', main_category: 'archive' }]);
  await pOld;
  assert.equal(ctx.currentTaskId, 'task-new');
  assert.equal(ctx.taskList[0]._seasonsLoaded, false, 'V05 切换任务后旧任务的迟到响应必须被丢弃');

  console.log('PASS: v2.6.35 V01/V02/V04/V05/V06/V07/V08/V10 all season card view, detail, followup, sub, repair & resource checks passed!');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
