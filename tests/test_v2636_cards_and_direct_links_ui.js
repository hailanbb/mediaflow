/**
 * v2.6.36 综艺排期观察、平铺操作、9 主题内联子卡、双端直达与关联模块前端全面验收 (B01-B06, C04, D01-D07)
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

function makeEl(id = '', tag = 'DIV') {
  const listeners = new Map();
  const attrs = {};
  return {
    id,
    tagName: tag,
    innerHTML: '',
    textContent: '',
    className: '',
    value: '',
    checked: false,
    disabled: false,
    open: false,
    isConnected: true,
    style: {},
    dataset: {},
    attrs,
    classList: {
      _set: new Set(),
      add(...c) { c.forEach(x => this._set.add(x)); },
      remove(...c) { c.forEach(x => this._set.delete(x)); },
      toggle(x, force) {
        if (force === undefined) { if (this._set.has(x)) this._set.delete(x); else this._set.add(x); }
        else if (force) this._set.add(x); else this._set.delete(x);
      },
      contains(x) { return this._set.has(x); },
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'disabled') this.disabled = true; },
    removeAttribute(k) { delete attrs[k]; if (k === 'disabled') this.disabled = false; },
    getAttribute(k) { return attrs[k] ?? null; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(fn); },
    dispatchEvent(ev) { for (const fn of (listeners.get(ev.type) || [])) fn(ev); },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    showModal() { this.open = true; },
    close() { this.open = false; this.dispatchEvent({ type: 'close' }); },
    focusCalled: 0,
    focus() { this.focusCalled += 1; },
  };
}

const els = new Map();
const getEl = (id) => { if (!els.has(id)) els.set(id, makeEl(id)); return els.get(id); };
const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const escJs = s => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '&quot;');

const apiCalls = [];
const alerts = [];
const confirms = [];
let confirmResult = false;
const subpanelMap = new Map();
const cardMap = new Map();

const ctx = {
  console,
  window: {},
  navigator: { clipboard: { writeText: async () => {} } },
  document: {
    body: makeEl('body'),
    activeElement: null,
    getElementById: getEl,
    querySelector: (sel) => {
      const mSub = sel.match(/\[data-subpanel-for="([^"]+)"\]/);
      if (mSub) return subpanelMap.get(mSub[1]) || null;
      const mCard = sel.match(/\[data-season-card-id="([^"]+)"\]/);
      if (mCard) return cardMap.get(mCard[1]) || null;
      return null;
    },
    querySelectorAll: () => [],
    addEventListener() {},
  },
  CSS: { escape: (x) => String(x) },
  requestAnimationFrame: (fn) => fn(),
  setTimeout: (fn) => 1,
  clearTimeout: () => {},
  alert: (msg) => alerts.push(String(msg)),
  showToast: (msg, type) => { if (type === 'error') throw new Error(`showToast error: ${msg}`); alerts.push(String(msg)); },
  confirm: (msg) => { confirms.push(String(msg)); return confirmResult; },
  escapeHtml: esc,
  escapeJsAttr: escJs,
  currentTaskId: 't1',
  currentCategory: 'airing',
  currentGapView: 'todo',
  currentGapSubFilter: 'all',
  currentGapPushedSubFilter: 'all',
  currentAiringSubFilter: 'all',
  activeAnomalyTab: 'all',
  configRoots: {
    source_root: '/115/Library_incs/nas',
    archive_root: '/115/Library_incs/nas.finish',
    cd2_url: 'http://192.168.1.10:19798',
    gap_fill_min_seeders: 2,
  },
  taskList: [],
  _lastArchiveBatchByTask: {},
  _archiveFollowupBusy: false,
  _archiveModalContext: { taskId: 't1', requestedIds: [], singleTitle: '', forceArchive: false },
  archivePreviewSequence: 0,
  currentSubAuditData: null,
  currentSubAuditTab: 'downloadable',
  auditSelectedDownloadIds: new Set(),
  auditSelectedUnsubIds: new Set(),
  currentRepairDetailItem: null,
  formatRepairBytes: (b) => `${(b / 1048576).toFixed(1)} MB`,
  _subPosterUrl: () => '',
  formatSubscriptionSeason: (s) => (s === 0 ? 'S00' : (s ? `S${String(s).padStart(2, '0')}` : '季号待核实')),
  _classifyCd2Path: (p) => ({ kind: p.includes('nas.finish') ? 'archive' : 'source', label: p.includes('nas.finish') ? '归档' : '源端', relPath: p }),
  updateGapFillSitesToolbarBadge() {},
  renderDirectoryGroupsPanel() {},
  updateSelection() {},
  openModal() {},
  loadTasks: async () => {},
  selectTask: async () => {},
  findItemByRecordId: () => null,
  getReviewSingleSeasonItems: (t) => (t?.categories?.review || []),
  api: async (url, opts) => { apiCalls.push({ url, opts }); return { ok: true, message: 'ok' }; },
};
vm.createContext(ctx);

const fnNames = [
  'cleanSeasonStatusNote',
  'isOuterRootFollowupItem',
  'formatEpisodeRangeList',
  'formatShortDiffPath',
  'formatShortCalendarDate',
  'formatShortCardTime',
  'getSeasonUnitWord',
  'getSeasonCoverageBreakdown',
  'extractSeasonCountsBySource',
  'resolveDetailTopicFromLabel',
  'buildSeasonCardView',
  'normalizeCd2DirPath',
  'getCd2ParentDir',
  'buildCd2WebUrl',
  'isCd2SubpathOrEqual',
  'resolveCd2SeasonJumpTargets',
  'buildSeasonLocations',
  'copyCd2PathText',
  'renderSeasonCardPathsBar',
  'renderCd2DirJumpBtn',
  'getCleanRedundantBlockInfo',
  'getGapFillLists',
  'gapFillCountLabel',
  'renderEpisodesList',
  'reconcileSourceCard',
  'seasonDecisionSummary',
  'readableLookupReason',
  'renderDoubanLookup',
  'renderNeodbLookup',
  'closeSeasonSubpanel',
  'renderSeasonTopicPanelHtml',
  'toggleSeasonSubpanel',
  'openGapFillDetail',
  'openArchivePreviewModal',
  '_renderSubCd2PathsHtml',
  'renderSubBatchAuditResults',
  'openRepairDetailModal',
  'describeResourceCandidate',
];

// Also pull module-level state Map used by subpanel controller
vm.runInContext('const _openSeasonSubpanelState = new Map(); const _seasonRecheckJobs = new Map();', ctx);
for (const name of fnNames) {
  const m = html.match(new RegExp(`(?:async )?function ${name}\\([^]*?\\r?\\n    \\}`));
  assert(m, `Missing function ${name}`);
  vm.runInContext(m[0], ctx);
}

// ======================================================================
// 1. S08 排期待更新卡片 + 内联子卡 + 键盘焦点返回 + 零“更多”菜单
// ======================================================================
const s08Item = {
  id: 's08-id',
  show: '花儿与少年',
  season: 'S08',
  tmdbId: '106621',
  mainCategory: 'airing',
  totalEpisodes: 13,
  pathA: '/115/Library_incs/nas/综艺/花儿与少年 (2014) [tmdbid=106621]/Season 8',
  pathB: '/115/Library_incs/nas.finish/综艺/花儿与少年 (2014) [tmdbid=106621]/Season 8',
  scheduleWatch: { active: true, last_aired_on: '2026-10-22', known_aired_episodes: [1, 2, 3], undated_episodes: [4,5,6,7,8,9,10,11,12,13], days_since_last_aired: 3 },
  airingView: {
    status: 'evidence_pending',
    schedule_verified: false,
    schedule_watch_active: true,
    badge_text: '排期待更新',
    aired_episodes: [1, 2, 3],
    undated_episodes: [4,5,6,7,8,9,10,11,12,13],
    last_aired_on: '2026-10-22',
    aired_date_by_ep: { '1': '2026-10-08', '2': '2026-10-15', '3': '2026-10-22' },
    source_episodes: [3],
    archived_episodes: [1, 2],
    physical_covered_episodes: [1, 2, 3],
    emby_only_episodes: [],
    fetched_at: '2026-10-25T15:24:00+00:00',
  },
  evidence: {
    source_only_episodes: [3],
    dual_archive_info: {
      primary_path: '/115/Library_incs/nas.finish/综艺/花儿与少年 (2014) [tmdbid=106621]/Season 8',
      archived_episodes: [1, 2],
    },
    broadcast_evidence: { status: 'evidence_pending', schedule_verified: false, last_aired_on: '2026-10-22' },
    schedule_watch: { active: true, last_aired_on: '2026-10-22', known_aired_episodes: [1,2,3], undated_episodes: [4,5,6,7,8,9,10,11,12,13] },
  },
  raw: {
    id: 's08-id',
    show_name: '花儿与少年',
    season_number: 8,
    status: 'period_review',
    main_category: 'airing',
    card_reason_code: 'airing_schedule_watch',
    airing_protected: true,
    total_episodes: 13,
    recognized_episodes: [1, 2, 3],
  },
};

const s08Vm = ctx.buildSeasonCardView(s08Item, { category: 'airing', task: { id: 't1', status: 'completed', directoryGroups: [] } });
assert.equal(s08Vm.reason_code, 'airing_schedule_watch');
assert.equal(s08Vm.state_label, '排期待更新');
assert(s08Vm.headline.includes('有播出日期的 3 个编号都找到了'), `S08 headline=${s08Vm.headline}`);
assert(s08Vm.explanation.includes('E04–E13'), `S08 explanation=${s08Vm.explanation}`);
assert.equal(s08Vm.primary, null, '连载卡片不能有主执行按钮');
assert.equal(s08Vm.more_actions.length, 0, '不能残留 more_actions');
assert.equal(s08Vm.risk_actions.length, 0, '排期观察不能有高风险动作');
const s08ActLabels = s08Vm.actions.map(a => a.label);
assert(s08ActLabels.includes('查看排期') && s08ActLabels.includes('核对本季') && s08ActLabels.includes('确认播期') && s08ActLabels.includes('资料来源'), `S08 actions=${s08ActLabels}`);

// 渲染卡片检查零“更多”菜单 + 固定双端直达
ctx.taskList = [{ id: 't1', status: 'completed', counts: { total: 1 }, categories: { airing: [s08Item], archive: [], review: [], download: [], download_pushed: [], anomaly: [], held: [] } }];
ctx.currentCategory = 'airing';
ctx.renderEpisodesList();
const airingHtml = getEl('episodeItemContainer').innerHTML;
assert(!airingHtml.includes('season-card__more'), '严禁渲染「更多」菜单');
assert(!airingHtml.includes('>更多<'), '严禁出现「更多」文案');
assert(airingHtml.includes('season-card__paths'), '卡片底部必须保留固定路径直达栏');
assert(airingHtml.includes('源端'), '卡片必须保留源端直达');
assert(airingHtml.includes('归档目标'), '卡片必须保留归档目标直达');

// 内联子卡展开与焦点返回
const subEl = makeEl('sub-s08');
subEl.setAttribute('hidden', '');
const h3El = makeEl('h3-s08', 'H3');
subEl.querySelector = (s) => (s === 'h3' ? h3El : null);
const cardEl = makeEl('card-s08');
const trigBtn = makeEl('trig-s08', 'BUTTON');
trigBtn.setAttribute('data-subpanel-topic', 'schedule');
cardEl.querySelectorAll = () => [trigBtn];
subpanelMap.set('s08-id', subEl);
cardMap.set('s08-id', cardEl);
ctx.findItemByRecordId = (id) => (id === 's08-id' ? s08Item : null);
ctx.toggleSeasonSubpanel('s08-id', 'schedule', trigBtn);
assert(!subEl.hasAttribute('hidden'), '点击查看排期应展开内联子卡');
assert(subEl.innerHTML.includes('已知播出') && subEl.innerHTML.includes('E04–E13'), '排期子卡必须展示已知播出与无日期尾段');
assert.equal(h3El.focusCalled, 1, '子卡展开应把焦点移到标题 h3');
assert.equal(trigBtn.getAttribute('aria-expanded'), 'true');
ctx.closeSeasonSubpanel('s08-id', true);
assert(subEl.hasAttribute('hidden'), '关闭后子卡应隐藏');
assert.equal(trigBtn.focusCalled, 1, '关闭后焦点必须返回原触发按钮');

// ======================================================================
// 2. B01-B06: S06 文件归属与分段优先 + 具名来源 + 全局对比集数 + 非下载不报 23 集可补
// ======================================================================
const s06Item = {
  id: 's06-id',
  show: '花儿与少年',
  season: 'S06',
  tmdbId: '121876',
  mainCategory: 'anomaly',
  totalEpisodes: 23,
  pathA: '/115/Library_incs/nas/综艺/花儿与少年 (2024) [tmdbid=121876]/Season 6',
  pathB: '/115/Library_incs/nas.finish/综艺/花儿与少年 (2024) [tmdbid=121876]/Season 6',
  countsBySource: [
    { provider: 'tmdb', label: 'TMDB', id: '121876', value: 23, unit: 'episode', adopted: true, fetched_at: '2026-10-25T15:24:00+00:00' },
    { provider: 'douban', label: '豆瓣', id: '37019052', value: 13, unit: 'episode', adopted: false, fetched_at: '2026-10-25T15:24:00+00:00' },
  ],
  countDecision: { comparison_total: 23, business_total: 23, unit: 'episode', disputed_range: 'E14–E23' },
  gapFillState: { episodes: Array.from({ length: 23 }, (_, i) => ({ episode: i + 1, state: 'missing' })), submittable_missing_episodes: [] },
  evidence: {
    video_file_count: 1,
    raw_tmdb_total: 23,
    douban_total: 13,
    source_total_conflict: { tmdb_total: 23, douban_total: 13 },
    source_fusion: { douban_id: '37019052' },
    segment_integrity: { incomplete_episodes: { '1': { present_parts: [1], sample_files: ['花儿与少年·好友记.S06E01-Part1.mp4'] } } },
    release_evidence: { dominant_release_title: '花儿与少年·好友记', sample_files: ['花儿与少年·好友记.S06E01-Part1.mp4'] },
    dual_archive_info: { primary_path: '', archived_episodes: [] },
  },
  raw: {
    id: 's06-id',
    show_name: '花儿与少年',
    season_number: 6,
    status: 'period_review',
    main_category: 'anomaly',
    card_reason_code: 'file_identity_and_segment_review',
    total_episodes: 23,
    recognized_episodes: [],
    local_episode_count: 0,
  },
};

const s06Vm = ctx.buildSeasonCardView(s06Item, { category: 'anomaly', task: { id: 't1', status: 'completed', directoryGroups: [] } });
assert.equal(s06Vm.reason_code, 'file_identity_and_segment_review');
assert(s06Vm.headline.includes('1 个分段') && s06Vm.headline.includes('好友记'), `S06 headline=${s06Vm.headline}`);
assert(s06Vm.explanation.includes('S06E01-Part1'), `S06 explanation=${s06Vm.explanation}`);
const s06FactText = s06Vm.facts.map(f => `${f.label}${f.value}`).join(' | ');
assert(s06FactText.includes('TMDB 23 集') && s06FactText.includes('豆瓣 13 集') && s06FactText.includes('识别到 1 个视频') && s06FactText.includes('完整计入 0 集'), `S06 facts=${s06FactText}`);
assert(!s06FactText.includes('另一来源') && !s06Vm.headline.includes('另一来源'), '严禁出现「另一来源」');

// B02: 对比集数无论补缺列表有 23 条还是 0 条都必须直接展示两行来源，且不出现“仍待补”可补 23 集
const s06CountsWith23 = ctx.renderSeasonTopicPanelHtml(s06Item, 'counts', { mode: 'inline', vm: s06Vm });
assert(s06CountsWith23.includes('23 集') && s06CountsWith23.includes('13 集') && s06CountsWith23.includes('尚不能据此发起补缺'));
const s06ZeroGap = { ...s06Item, gapFillState: { episodes: [] } };
const s06CountsWith0 = ctx.renderSeasonTopicPanelHtml(s06ZeroGap, 'counts', { mode: 'inline', vm: s06Vm });
assert(s06CountsWith0.includes('23 集') && s06CountsWith0.includes('13 集'), '0 条补缺时对比集数不得消失');

// 打开弹窗时非缺集异常记录不得渲染 23 集可补列表
ctx.currentCategory = 'anomaly';
ctx.findItemByRecordId = () => s06Item;
ctx.openGapFillDetail('s06-id', 'counts');
const s06ModalHtml = getEl('gapFillDetailBody').innerHTML;
assert(!s06ModalHtml.includes('本次可补:'), 'S06 异常记录不得显示为可补列表');
assert(s06ModalHtml.includes('归档目标') && s06ModalHtml.includes('打开归档分类目录'), 'S06 弹窗必须包含双端直达与未定位回退');

// B03: TMDB 20 集合为 10 期，保留原数且标明换算依据
const seg20 = ctx.extractSeasonCountsBySource({
  totalEpisodes: 10,
  raw: { status: 'period_ready', total_episodes: 10, evidence: { raw_tmdb_total: 20, period_evidence: { is_segmented: true }, metadata_binding_verified: true } },
});
assert(seg20.summaryFacts[0].value.includes('TMDB 20 集 → 按分段合为 10 期'), `seg20=${seg20.summaryFacts[0].value}`);

// B04: 旧记录缺来源不猜 TMDB
const legacyUnknown = ctx.extractSeasonCountsBySource({
  totalEpisodes: 13,
  raw: { status: 'review_needed', total_episodes: 13, evidence: { metadata_binding_verified: false } },
});
assert(legacyUnknown.summaryFacts[0].value.includes('历史记录为 13（来源未保留）'), `legacy=${legacyUnknown.summaryFacts[0].value}`);

// B06: 全 5 模块存在跨源差异时均具备「对比集数」按钮
for (const mod of ['review', 'anomaly', 'download', 'archive', 'airing']) {
  const rec = {
    id: `conf-${mod}`, show: '冲突测试', season: 'S01', mainCategory: mod, totalEpisodes: 12,
    evidence: { raw_tmdb_total: 12, douban_total: 10, source_total_conflict: { tmdb_total: 12, douban_total: 10 }, broadcast_evidence: { status: mod === 'airing' ? 'airing' : 'finished' } },
    raw: { id: `conf-${mod}`, season_number: 1, main_category: mod, status: mod === 'archive' ? 'archive_ready' : (mod === 'download' ? 'download_needed' : (mod === 'airing' ? 'airing' : 'review_needed')), total_episodes: 12, recognized_episodes: [1,2,3,4,5,6,7,8,9,10] },
  };
  const vmMod = ctx.buildSeasonCardView(rec, { category: mod, task: { id: 't1', status: 'completed', directoryGroups: [] } });
  assert(vmMod.actions.some(a => a.label === '对比集数' && a.topic === 'counts'), `${mod} 模块跨源差异必须有「对比集数」`);
}

// ======================================================================
// 3. C04: 纯日期不补时分，UTC ISO 转本地一致
// ======================================================================
assert.equal(ctx.formatShortCardTime('2026-10-22'), '2026-10-22');
const utcFormatted = ctx.formatShortCardTime('2026-12-16T15:24:00+00:00');
assert(utcFormatted.includes(':') && !utcFormatted.includes('T'), `UTC ISO should format cleanly: ${utcFormatted}`);

// ======================================================================
// 4. D02 + D05 + D07 异步断言收口（待回执取消零请求、归档预检失败禁点+31/21项展开、整理修复详情）
// ======================================================================
(async () => {
  // D02: 待回执页「源端已删核对」取消后零请求（修复 activeGapTab 未定义缺陷）
  apiCalls.length = 0;
  confirms.length = 0;
  confirmResult = false;
  ctx.currentCategory = 'download';
  ctx.currentGapView = 'pushed_pending';
  ctx.findItemByRecordId = () => ({ id: 'gap-p1', pathA: '/src/剧A/Season 1', gapFillState: { view_bucket: 'pushed_pending', pushed_episodes: [3] }, totalDirCount: 1 });
  await ctx.reconcileSourceCard('gap-p1', makeEl('btn-rec'));
  assert.equal(confirms.length, 1, '待回执页点击「源端已删核对」必须先弹窗确认范围');
  assert.equal(apiCalls.length, 0, '取消确认后必须是零请求');

  // D05: 归档预检异常时确认按钮必须保持禁用并显示重新预检；31 项迁入 + 21 项清理末项可核实
  ctx.api = async () => { throw new Error('CD2 preview timeout'); };
  await ctx.openArchivePreviewModal(['s1'], '测试归档', false);
  assert.equal(getEl('archiveModalConfirmBtn').disabled, true, '预检接口异常时确认按钮必须保持禁用');
  assert(!getEl('archiveModalRetryBtn').classList.contains('hidden'), '预检失败必须展示重新预检按钮');

  ctx.api = async () => ({
    ok: true,
    executable_count: 1,
    blocked_count: 0,
    items: [{
      season_record_id: 's1', show_name: '长列表剧', season_number: 1, executable: true, can_archive: true,
      source_path: '/115/Library_incs/nas/剧/Season 1',
      target_path: '/115/Library_incs/nas.finish/剧/Season 1',
      summary_lines: ['✓ 可归档 31 项'],
      regular_files_to_move: Array.from({ length: 31 }, (_, i) => ({ name: `ep_${i + 1}.mkv`, target_path: `/tgt/ep_${i + 1}.mkv` })),
      special_files_to_move: [],
      redundant_files_to_clean: Array.from({ length: 21 }, (_, i) => ({ name: `dup_${i + 1}.mkv` })),
    }],
  });
  await ctx.openArchivePreviewModal(['s1'], '长列表剧', false);
  const prevHtml = getEl('archiveModalBody').innerHTML;
  assert(prevHtml.includes('已展示 30 / 31') && prevHtml.includes('ep_31.mkv'), '第 31 个迁入文件必须可展开核实');
  assert(prevHtml.includes('已展示 20 / 21') && prevHtml.includes('dup_21.mkv'), '第 21 个清理文件必须可展开核实');

  // D07: 整理修复详情：离散 [1, 3] -> E01、E03（严禁 E01-E03），已解决原报错折叠进历史
  ctx.api = async () => ({
    id: 10, title: '离散测试', media_type: 'tv', season_number: 1, episode_numbers: [1, 3],
    status: 'resolved', raw_error: '历史超时报错', source_path: '/115/Library_incs/nas/剧/S01E01.mkv',
    target_path: '/115/Library_incs/nas.finish/剧/Season 1/S01E01.mkv', plan_hash: 'abc123',
    evidence: {}, preview: {}, verification: { stages: { target_landed: true } },
  });
  await ctx.openRepairDetailModal(10);
  const repHtml = getEl('repairDetailBody').innerHTML;
  assert(repHtml.includes('E01、E03') && !repHtml.includes('E01-E03'), '整理修复离散集号不得用连字符误并 E02');
  assert(repHtml.includes('历史原报错记录（已解决）'), '已解决项原报错须折叠进历史');

  console.log('ALL v2.6.36 UI & DIRECT-LINK ASSERTIONS PASSED!');
})().catch((err) => { console.error(err); process.exit(1); });

// ======================================================================
// 5. D04: 39 项旧入口映射 + 无自我重开按钮 + 非连载中性标题「播期与覆盖」
// ======================================================================
const legacy39 = [
  '查看详情','查看依据','查看原问题','查看回执','查看修正回执','查看剩余项','查看复核进度','查看提交记录','查看本季进度','查看进度',
  '查看目录差异','查看层级','核对两端','对比目录','对比两端','对比三处记录','对比文件','查看保留依据','对照冲突文件','查看文件清单',
  '查看文件','查看分段','对照记录','查看线索','查看来源','查看诊断','查看已保存事实','查看候选','查看冲突依据','对比集序',
  '查看集序依据','对比集数依据','查看上次记录','查看核查记录','查看排除原因','查看原因','查看分集','查看排期','查看排期依据'
];
const validTopics = new Set(['progress','directory','file','source','counts','history','episodes','schedule','held']);
for (const lbl of legacy39) {
  const tp = ctx.resolveDetailTopicFromLabel(lbl);
  assert(validTopics.has(tp), `旧入口 "${lbl}" 必须映射到 9 主题之一，实际=${tp}`);
}
// 自我重开检查：inspect_correction / inspect_partial / verify_archive
for (const [st, expectedLbl] of [['correction_incomplete', '查看修正回执'], ['partial_archived', '查看剩余项'], ['archive_unverified', '对比两端']]) {
  const rec = { id: `self-${st}`, show: '测试', season: 'S01', mainCategory: 'anomaly', raw: { id: `self-${st}`, season_number: 1, status: st, main_category: 'anomaly' } };
  const vSelf = ctx.buildSeasonCardView(rec, { category: 'anomaly', task: { id: 't1', status: 'completed', directoryGroups: [] } });
  const panelHtml = ctx.renderSeasonTopicPanelHtml(rec, vSelf.detail_topic, { mode: 'inline', vm: vSelf });
  assert(!panelHtml.includes(`>${expectedLbl}<`), `${st} 子卡内部不得再次渲染自我重开按钮「${expectedLbl}」`);
}
// 非连载模块 schedule 主题使用中性标题「播期与覆盖」且无已播日期时报「暂无法判断已播缺口」
const nonAiringSched = { id: 'na-1', show: '普通剧', season: 'S01', mainCategory: 'anomaly', raw: { id: 'na-1', season_number: 1, status: 'period_review', main_category: 'anomaly' }, evidence: { broadcast_evidence: { status: 'evidence_pending', aired_episodes: [] } } };
const naHtml = ctx.renderSeasonTopicPanelHtml(nonAiringSched, 'schedule', { mode: 'inline' });
assert(naHtml.includes('播期与覆盖') && !naHtml.includes('连载留源 · 季级播期'), '非连载卡片须用中性标题「播期与覆盖」');
assert(naHtml.includes('暂无法判断已播缺口') && !naHtml.includes('已知已播均找到'), '缺少已播日期时不得宣称已知已播均找到');

// ======================================================================
// 6. D06: 双端直达编码、分段边界回退、多目录、未配置 CD2 降级
// ======================================================================
const specialPath = '/115/Library_incs/nas/综艺/测试 #1 & +50% [tmdbid=1]/Season 0/';
const urlEncoded = ctx.buildCd2WebUrl(specialPath);
assert(urlEncoded.startsWith('http://192.168.1.10:19798/?page=files&path='), '保留 /?page=files&path= 结构');
assert(urlEncoded.includes('%23') && urlEncoded.includes('%26') && urlEncoded.includes('%2B') && urlEncoded.includes('%25'), '必须单次编码 # & + %');
assert(!urlEncoded.endsWith('%2F'), '规范化应去除尾斜杠');
// 分段前缀检查：/115/Library_incs/nas.finish2 不是 /115/Library_incs/nas.finish 的子路径
assert.equal(ctx.isCd2SubpathOrEqual('/115/Library_incs/nas.finish2/Show', '/115/Library_incs/nas.finish'), false, '根边界必须按路径段检查');
assert.equal(ctx.isCd2SubpathOrEqual('/115/Library_incs/nas.finish/Show', '/115/Library_incs/nas.finish'), true);

// S06 未定位归档 -> 源端直达 + 归档目标·打开分类
const s06Jump = ctx.resolveCd2SeasonJumpTargets(s06Item, s06Item.evidence);
assert.equal(s06Jump.srcCardLabel, '源端');
assert.equal(s06Jump.arcCardLabel, '归档目标 · 打开分类');
assert.equal(s06Jump.arcPath, '/115/Library_incs/nas.finish/综艺');
// 源已移走 -> 打开源分类
const goneJump = ctx.resolveCd2SeasonJumpTargets({ pathA: '/115/Library_incs/nas/综艺/剧A/Season 1', raw: { status: 'source_absent', show_path: '/115/Library_incs/nas/综艺/剧A' } }, {});
assert.equal(goneJump.srcCardLabel, '打开源分类');
assert.equal(goneJump.srcPath, '/115/Library_incs/nas/综艺');
// CD2 未配置时不拼空 href，提供复制路径
const origCd2Url = ctx.configRoots.cd2_url;
ctx.configRoots.cd2_url = '';
const noCd2Bar = ctx.renderSeasonCardPathsBar(s08Item, s08Item.evidence);
assert(!noCd2Bar.includes('href=""') && noCd2Bar.includes('复制路径') && noCd2Bar.includes('未配置 CD2 地址'));
ctx.configRoots.cd2_url = origCd2Url;

// ======================================================================
// 7. D07: 订阅 5 路径 + 11 集可展开 + 整理修复离散集号 + 资源目标覆盖对比
// ======================================================================
const fivePaths = [1,2,3,4,5].map(i => `/115/Library_incs/nas/综艺/剧${i}/Season 1`);
const subPathsHtml = ctx._renderSubCd2PathsHtml(fivePaths);
assert(subPathsHtml.includes('展开其余 2 个目录') && subPathsHtml.includes('剧5') && subPathsHtml.includes('打开 ↗'), '订阅 5 个路径全部可展开直达与复制');

ctx.currentSubAuditData = {
  status: 'completed',
  bucket: 'stalled_tv',
  downloadable_items: [{
    id: 99, name: '测试剧', year: 2025, media_type: 'tv', season: 1,
    missing_episodes: [1,2,3,4,5,6,7,8,9,10,11],
    selected_torrents: [{ site_name: 'PT', seeders: 5, size_display: '10 GB', title: 'S01E01-E11', covered_episodes: [1,2,3,4,5,6,7,8,9,10,11] }],
  }],
};
ctx.renderSubBatchAuditResults();
const auditHtml = getEl('subAuditResultList').innerHTML;
assert(auditHtml.includes('共 11 集，展开全部') && auditHtml.includes('E11'), '筛查超过 8 集必须支持展开查全');

// 资源候选：目标缺集 [3, 5]，候选仅含 E03 + 未知大小/做种不补零
const candDesc = ctx.describeResourceCandidate(
  { torrent_info: { title: 'Test.Show.S01E03.1080p', site_name: 'CHD', size: null, seeders: null }, meta_info: { episode_list: [3] } },
  [3, 5]
);
assert(candDesc.targetMatchNote.includes('要补 E03、E05，此资源只覆盖 E03'), `targetMatchNote=${candDesc.targetMatchNote}`);
assert.equal(candDesc.sizeText, '未提供');
assert.equal(candDesc.seeds, null);
