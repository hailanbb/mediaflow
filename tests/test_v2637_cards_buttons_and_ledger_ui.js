/**
 * v2.6.37 单季核对弹性恢复、卡片动作概率排序与双入口实盘目录审计前端全面验收
 * 覆盖 Section 9 验收矩阵: R03-R07, U01-U06, L01-L08, P01-P07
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
    getBoundingClientRect() { return { left: 0, right: 100, top: 0, bottom: 100 }; },
    showModal() { this.open = true; },
    close() { this.open = false; this.dispatchEvent({ type: 'close' }); },
    focus() {},
  };
}

const els = new Map();
const getEl = (id) => { if (!els.has(id)) els.set(id, makeEl(id)); return els.get(id); };
const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const escJs = s => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '&quot;');

const recheckBars = new Map();
let checkboxNodes = [];
let confirmResult = true;
const confirmLog = [];
const apiCalls = [];

const ctx = {
  console,
  window: { __MF_RECHECK_POLL_DELAY_MS: 0, __MF_RECHECK_MAX_POLLS: 90, _mediaflowCardActionStats: null },
  HTMLDialogElement: { prototype: { closedBy: 'any' } },
  HTMLElement: { prototype: { focusGroup: '' } },
  navigator: { clipboard: { writeText: async () => {} } },
  sessionStorage: { _m: new Map(), setItem(k, v) { this._m.set(k, v); }, getItem(k) { return this._m.get(k) || null; }, removeItem(k) { this._m.delete(k); } },
  document: {
    body: makeEl('body'),
    activeElement: null,
    visibilityState: 'visible',
    getElementById: getEl,
    querySelector: (sel) => {
      const mBar = sel.match(/\[data-recheck-bar="([^"]+)"\]/);
      if (mBar) {
        if (!recheckBars.has(mBar[1])) recheckBars.set(mBar[1], makeEl(`bar-${mBar[1]}`));
        return recheckBars.get(mBar[1]);
      }
      return null;
    },
    querySelectorAll: (sel) => (sel.includes('itemCheck') ? checkboxNodes : []),
    addEventListener() {},
  },
  CSS: { escape: (x) => String(x) },
  URLSearchParams,
  requestAnimationFrame: (fn) => fn(),
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  alert: () => {},
  showToast: () => {},
  confirm: (msg) => { confirmLog.push(String(msg)); return confirmResult; },
  escapeHtml: esc,
  escapeJsAttr: escJs,
  currentTaskId: 't1',
  currentCategory: 'anomaly',
  currentGapView: 'todo',
  currentGapSubFilter: 'all',
  currentGapPushedSubFilter: 'all',
  currentAiringSubFilter: 'all',
  activeAnomalyTab: 'all',
  configRoots: { source_root: '/115/Library_incs/nas', archive_root: '/115/Library_incs/nas.finish', cd2_url: 'http://192.168.1.10:19798' },
  taskList: [],
  _lastArchiveBatchByTask: {},
  updateGapFillSitesToolbarBadge() {},
  renderDirectoryGroupsPanel() {},
  renderTaskDirectoryReconcileBar() {},
  updateTaskDetailHeader() {},
  loadTasks: async () => {},
  selectTask: async () => {},
  locateSeasonInCategory: () => {},
  getReviewSingleSeasonItems: (t) => (t?.categories?.review || []),
  seasonCategory: (st) => (st === 'archive_ready' ? 'archive' : (st === 'airing' ? 'airing' : (st === 'download_needed' ? 'download' : 'anomaly'))),
  renderCd2DirJumpBtn: (p, lbl) => `<a href="cd2://${p}">${lbl}</a>`,
  api: async (url, opts) => { apiCalls.push({ url, opts }); return { ok: true }; },
};
vm.createContext(ctx);

// 提取所需核心函数和常量块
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
  'extractFileIdentityClue',
  'localizeSecondaryReasons',
  'getCardActionMatchKey',
  'resolveCardActionScenarioKey',
  'rankCardActions',
  'buildSeasonCardView',
  'normalizeCd2DirPath',
  'getCd2ParentDir',
  'buildCd2WebUrl',
  'isCd2SubpathOrEqual',
  'resolveCd2SeasonJumpTargets',
  'buildSeasonLocations',
  'renderSeasonCardPathsBar',
  'getCleanRedundantBlockInfo',
  'formatReviewCategoryCount',
  'getGapFillLists',
  'gapFillCountLabel',
  'mapRawSeasonToCardItem',
  '_syncTaskCategoryCountsDom',
  'renderEpisodesList',
  'updateSelection',
  '_persistActiveRecheckJobs',
  '_formatRecheckDiagHtml',
  '_updateCardRecheckBar',
  '_syncSummaryCountsIntoTask',
  '_applyTargetedSeasonRecheckResult',
  'reloadSavedSeasonCard',
  '_pollSeasonRecheckJob',
  'resumeSeasonRecheckJob',
  'startSeasonRecheck',
];

// 先注入 v2.6.37 模块级常量与状态集合
const constBlock = html.match(/const _recheckedRecordIds = new Set\(\);[\s\S]*?function resolveCardActionScenarioKey/);
assert(constBlock, 'Missing v2.6.37 card ranking constants block');
vm.runInContext(
  html.slice(
    html.indexOf('const _recheckedRecordIds = new Set();'),
    html.indexOf('function extractFileIdentityClue')
  ) + '\n' + html.slice(
    html.indexOf('const CARD_REASON_CODE_LABELS ='),
    html.indexOf('function localizeSecondaryReasons')
  ) + '\n' + html.slice(
    html.indexOf('const HIGH_IMPACT_ACTION_KINDS ='),
    html.indexOf('function getCardActionMatchKey')
  ) + '\nconst _seasonRecheckJobs = new Map(); const _RECHECK_STORAGE_KEY = "test_recheck";',
  ctx
);

for (const name of fnNames) {
  const m = html.match(new RegExp(`(?:async )?function ${name}\\([^]*?\\r?\\n    \\}`));
  assert(m, `Missing function ${name}`);
  vm.runInContext(m[0], ctx);
}

// 同时加载 Section 14 独立外层收尾控制器（原实盘账本已于 v2.6.40 下线）
const s14Start = html.indexOf('// ── 14. 独立「外层收尾」');
const s14End = html.indexOf('// ── 15. 系统配置中心控制器');
assert(s14Start > 0 && s14End > s14Start, 'Missing Section 14 standalone show-root cleanup controller');
vm.runInContext(html.slice(s14Start, s14End) + '\nthis.__getShowRootState = () => _showRootCleanupState;', ctx);
const getShowRootState = () => ctx.__getShowRootState();

ctx.findItemByRecordId = (id) => {
  const t = ctx.taskList.find(x => x.id === ctx.currentTaskId);
  if (!t || !t.categories) return null;
  for (const bk of Object.keys(t.categories)) {
    const found = (t.categories[bk] || []).find(x => String(x.id) === String(id));
    if (found) return found;
  }
  return null;
};

// ======================================================================
// 1. U02: S06 方括号中文副标题提取（拒绝 Divas）+ 原因码汉化与去重
// ======================================================================
assert.equal(
  ctx.extractFileIdentityClue(['[花儿与少年 好友记] Divas Hit the Road Good Friends.S06E01-Part1.mp4'], '花儿与少年'),
  '好友记',
  '应优先提取方括号内中文副标题「好友记」，不得取 Divas'
);
assert.equal(
  ctx.extractFileIdentityClue(['Divas Hit the Road S06E01-Part1.mp4'], '花儿与少年'),
  '',
  '纯英文发行名无中文副标题时返回空串，绝不强凑 Divas'
);

const s06Real = {
  id: 's06-real', show: '花儿与少年', season: 'S06', tmdbId: '121876', mainCategory: 'anomaly', totalEpisodes: 23,
  pathA: '/115/Library_incs/nas/电视剧/综艺/花儿与少年 (2014) [tmdbid=121876]/Season 6',
  pathB: '',
  countsBySource: [
    { provider: 'tmdb', label: 'TMDB', value: 23, unit: 'episode', adopted: true },
    { provider: 'douban', label: '豆瓣', value: 13, unit: 'episode', adopted: false },
  ],
  secondaryReasons: ['source_total_conflict', 'unknown_backend_flag'],
  evidence: {
    video_file_count: 1,
    raw_tmdb_total: 23,
    douban_total: 13,
    source_total_conflict: { tmdb_total: 23, douban_total: 13 },
    segment_integrity: { incomplete_episodes: { '1': { present_parts: [1], sample_files: ['[花儿与少年 好友记] Divas Hit the Road Good Friends.S06E01-Part1.mp4'] } } },
    release_evidence: { dominant_release_title: '[花儿与少年 好友记] Divas Hit the Road Good Friends', sample_files: ['[花儿与少年 好友记] Divas Hit the Road Good Friends.S06E01-Part1.mp4'] },
    dual_archive_info: { primary_path: '', archived_episodes: [] },
  },
  raw: { id: 's06-real', show_name: '花儿与少年', season_number: 6, status: 'archive_check', main_category: 'anomaly', card_reason_code: 'file_identity_and_segment_review', total_episodes: 23, recognized_episodes: [], local_episode_count: 1 },
};
const vmS06Pre = ctx.buildSeasonCardView(s06Real, { category: 'anomaly' });
assert(vmS06Pre.headline.includes('好友记') && !vmS06Pre.headline.includes('Divas'), `S06 headline=${vmS06Pre.headline}`);
assert(!vmS06Pre.secondary_reasons.includes('source_total_conflict'), '主卡已有双源集数时不应重复裸露 source_total_conflict');
assert(!vmS06Pre.secondary_reasons.includes('unknown_backend_flag'), '未知蛇形原因码不得直接给用户看');
assert(vmS06Pre.secondary_reasons.includes('归档季尚未定位'), '应补充归档季尚未定位');
assert(vmS06Pre.secondary_reasons.includes('有一项资料待核实'), '未知原因码应映射为有一项资料待核实');

// ======================================================================
// 2. U01 / U05 / U06: 10 场景预设顺序 + 概率实色门槛严格验收 + 无百分比
// ======================================================================
// 2a. S06 核对前 vs 核对后顺序切换
assert.deepEqual(
  Array.from(vmS06Pre.actions, a => a.label),
  ['核对本季', '核对文件', '对比集数', '确认归属'],
  `S06 核对前预设顺序错误: ${vmS06Pre.actions.map(a => a.label)}`
);
assert.equal(vmS06Pre.accent_action_key, null, '无统计样本时全部普通按钮应保持描边');

const vmS06Post = ctx.buildSeasonCardView(s06Real, { category: 'anomaly', justRechecked: true });
assert.deepEqual(
  Array.from(vmS06Post.actions, a => a.label),
  ['核对文件', '对比集数', '核对本季', '确认归属'],
  `S06 核对后预设顺序错误: ${vmS06Post.actions.map(a => a.label)}`
);

// 2b. U05: 模拟 100 次查看 — 52 vs 23 实色；36 vs 34 描边；24 vs 9 + 60 无操作 描边
const s06ClearLead = ctx.buildSeasonCardView(s06Real, {
  category: 'anomaly', justRechecked: true,
  actionStats: { s06_post_recheck: { views: 100, actions: { 'detail:season:file:': 52, 'detail_counts:season:counts:': 23 }, noAction: 14 } },
});
assert.equal(s06ClearLead.accent_action_key, 'detail:season:file:', '52 vs 23 (100 views, 14 noAction) 应仅强调首位');
assert.equal(s06ClearLead.actions.filter(a => a.isEmphasized).length, 1);

const s06Close = ctx.buildSeasonCardView(s06Real, {
  category: 'anomaly', justRechecked: true,
  actionStats: { s06_post_recheck: { views: 100, actions: { 'detail:season:file:': 36, 'detail_counts:season:counts:': 34 }, noAction: 15 } },
});
assert.equal(s06Close.accent_action_key, null, '36 vs 34 概率接近不得强推实色');
assert.equal(s06Close.actions.filter(a => a.isEmphasized).length, 0);

const s08WatchRec = {
  id: 's08-w', show: '令人心动的offer', season: 'S08', mainCategory: 'airing', totalEpisodes: 13,
  airingView: { schedule_watch_active: true, aired_episodes: [1, 2, 3], undated_episodes: [4, 5, 6] },
  raw: { id: 's08-w', season_number: 8, main_category: 'airing', card_reason_code: 'airing_schedule_watch', total_episodes: 13, recognized_episodes: [1, 2, 3] },
};
const s08NoActDom = ctx.buildSeasonCardView(s08WatchRec, {
  category: 'airing',
  actionStats: { s08_schedule_watch: { views: 100, actions: { 'detail:season:schedule:': 24, 'recheck_evidence:season::': 9 }, noAction: 60 } },
});
assert.deepEqual(Array.from(s08NoActDom.actions, a => a.label), ['查看排期', '核对本季', '资料来源', '确认播期']);
assert.equal(s08NoActDom.accent_action_key, null, '60 次无操作 > 24 次查看排期，即使排第一也必须保持描边');

// 2c. U06: 不足 50 次、仅剩 1 个低频动作、首项禁用、重试膨胀 -> 均不得着实色，且不递补第二名
const smallSample = ctx.rankCardActions(
  [{ kind: 'detail', scope: 'season', topic: 'file', label: '核对文件' }, { kind: 'recheck_evidence', scope: 'season', label: '核对本季' }],
  's06_post_recheck',
  { views: 49, actions: { 'detail:season:file:': 40, 'recheck_evidence:season::': 2 }, noAction: 5 }
);
assert.equal(smallSample.accent_action_key, null, '不足 50 次可比样本不得实色');

const loneLowFreq = ctx.rankCardActions(
  [{ kind: 'detail', scope: 'season', topic: 'schedule', label: '查看排期' }],
  's08_schedule_watch',
  { views: 100, actions: { 'detail:season:schedule:': 25 }, noAction: 75 }
);
assert.equal(loneLowFreq.accent_action_key, null, '仅剩 1 个低频动作不得因无竞争项而高亮');

const disabledTop = ctx.rankCardActions(
  [{ kind: 'detail', scope: 'season', topic: 'file', label: '核对文件', disabled: true }, { kind: 'detail_counts', scope: 'season', topic: 'counts', label: '对比集数' }],
  's06_post_recheck',
  { views: 100, actions: { 'detail:season:file:': 60, 'detail_counts:season:counts:': 30 }, noAction: 10 }
);
assert.equal(disabledTop.accent_action_key, null, '首项被禁用不得递补第二名');

const retryInflated = ctx.rankCardActions(
  [{ kind: 'recheck_evidence', scope: 'season', label: '核对本季' }, { kind: 'detail', scope: 'season', topic: 'file', label: '核对文件' }],
  's06_pre_recheck',
  { views: 100, actions: { 'recheck_evidence:season::': 70, 'detail:season:file:': 10 }, noAction: 10, topInflationFromRetry: true }
);
assert.equal(retryInflated.accent_action_key, null, '反复失败重试造成的点击增长不得高亮');

// 2d. 待复核清理多版本：预览清理单列到 risk_actions，不借首位获得实色，业务 vm.primary 语义保留
const dupRec = {
  id: 'dup-1', show: '多版本剧', season: 'S01', mainCategory: 'review', totalEpisodes: 10, duplicates: [3],
  raw: { id: 'dup-1', season_number: 1, main_category: 'review', status: 'review_needed', total_episodes: 10, recognized_episodes: [1,2,3,4,5,6,7,8,9,10], duplicate_episodes: [3] },
};
const vmDup = ctx.buildSeasonCardView(dupRec, { category: 'review' });
assert(vmDup.primary && vmDup.primary.kind === 'clean_preview', '保留业务主动作语义');
assert.deepEqual(Array.from(vmDup.actions.slice(0, 3), a => a.label), ['对比文件', '刷新文件', '查看保留依据']);
assert(vmDup.risk_actions.some(a => a.kind === 'clean_preview'), '预览清理必须单列到 risk_actions');

// 2e. 渲染卡片绝不显示百分比且遵守单实色样式类
ctx.taskList = [{ id: 't1', status: 'completed', counts: { anomaly: 1 }, categories: { anomaly: [s06Real], airing: [], archive: [], review: [], download: [], download_pushed: [], held: [] } }];
ctx.currentCategory = 'anomaly';
ctx.window._mediaflowCardActionStats = { s06_pre_recheck: { views: 100, actions: { 'recheck_evidence:season::': 55, 'detail:season:file:': 20 }, noAction: 15 } };
ctx.renderEpisodesList();
const cardHtml = getEl('episodeItemContainer').innerHTML;
assert.equal((cardHtml.match(/season-card__btn-solid/g) || []).length, 1, '每张卡最多 1 个实色主题按钮');
assert(!cardHtml.includes('55%'), '日常卡片不得显示百分比');
ctx.window._mediaflowCardActionStats = null;

// ======================================================================
// 3. U04: 选 0 项禁用、选 2 项启用、切换筛选自动清零禁用
// ======================================================================
checkboxNodes = [
  { disabled: false, checked: false, value: 'a1' },
  { disabled: false, checked: false, value: 'a2' },
];
ctx.updateSelection();
assert.equal(getEl('batchAnomalyRecheckBtn').disabled, true, '0 项勾选时异常批量按钮必须禁用');
assert.equal(getEl('batchAnomalyReviewQueueBtn').disabled, true);
assert.equal(getEl('batchAnomalyHoldBtn').disabled, true);
checkboxNodes[0].checked = true;
checkboxNodes[1].checked = true;
ctx.updateSelection();
assert.equal(getEl('batchAnomalyRecheckBtn').disabled, false, '选中 2 项后异常批量按钮启用');
checkboxNodes = [];
ctx.updateSelection();
assert.equal(getEl('batchAnomalyRecheckBtn').disabled, true, '筛选隐藏后无隐形待执行对象');

// ======================================================================
// 4. R03-R07 & L01-L08 & P01-P07 异步流程全量验收
// ======================================================================
(async () => {
  // 4a. R05: 连续 90 次 checking 达到上限 -> 严禁删除原卡、提示可离开、点击续查后完成且零重复 POST
  ctx.taskList = [{
    id: 't1', status: 'completed', _seasonsLoaded: true,
    counts: { archive: 0, review: 0, download: 0, download_pushed: 0, airing: 0, archive_check: 1 },
    categories: { anomaly: [s06Real], airing: [], archive: [], review: [], download: [], download_pushed: [], held: [] },
  }];
  ctx.currentTaskId = 't1';
  ctx.currentCategory = 'anomaly';
  let postCount = 0;
  let pollCount = 0;
  ctx.api = async (url, opts) => {
    if (url.endsWith('/season-rechecks') && opts?.method === 'POST') {
      postCount++;
      return { job_id: 'job-slow-90', status: 'checking' };
    }
    if (url.includes('/season-rechecks/job-slow-90')) {
      pollCount++;
      if (pollCount <= 91) return { job_id: 'job-slow-90', status: 'checking', commit_state: 'not_committed', view_state: 'pending' };
      return {
        job_id: 'job-slow-90', status: 'completed', commit_state: 'saved', view_state: 'ready',
        record_disposition: 'updated', primary_record_id: 's06-new-primary',
        summary: { archive_ready: 0, review_needed: 0, download_needed: 0, airing: 1, archive_check: 0 },
        updated_record: {
          id: 's06-new-primary', show_name: '花儿与少年', season_number: 6, status: 'period_review',
          main_category: 'airing', card_reason_code: 'airing_schedule_watch',
          participating_record_ids: ['s06-real', 's06-new-primary'],
          season_path: '/src/new', archive_target_path: '', tmdb_id: '',
          evidence: {},
        },
      };
    }
    return { ok: true };
  };
  await ctx.startSeasonRecheck('s06-real', 'standard', null);
  assert.equal(ctx.taskList[0].categories.anomaly.length, 1, 'R05: 90 次仍 checking 时原卡绝不能被移除');
  assert(recheckBars.get('s06-real').innerHTML.includes('后台仍在核对，可离开此页'));
  assert(recheckBars.get('s06-real').innerHTML.includes('继续查询进度'));
  assert.equal(postCount, 1);

  // 按 jobId 续查 -> 完成移入连载留源、主 ID 换为 s06-new-primary、顶栏同步且无二次 POST (R05 + R07)
  await ctx.resumeSeasonRecheckJob('t1', 's06-real', 'job-slow-90', null);
  assert.equal(postCount, 1, '续查不得重新发起 POST 核对');
  assert.equal(ctx.taskList[0].categories.anomaly.length, 0);
  assert.equal(ctx.taskList[0].categories.airing.length, 1);
  assert.equal(ctx.taskList[0].categories.airing[0].id, 's06-new-primary', '换主记录后应以新主 ID 落位');
  assert.equal(ctx.taskList[0].categories.airing[0].pathB, '', '统一映射必须允许清空失效路径而不回填旧值');
  assert(recheckBars.get('s06-real').innerHTML.includes('查看新位置') && recheckBars.get('s06-real').innerHTML.includes('s06-new-primary'));

  // 4b. R03: commit_state=saved + view_state=reload_required -> 只读加载卡片，POST 仍为 1，禁用重复核对
  ctx.taskList[0].categories.anomaly = [s06Real];
  ctx.taskList[0].categories.airing = [];
  ctx.window.__MF_SKIP_AUTO_CARD_RELOAD = true;
  let r03Posts = 0;
  let r03CardGets = 0;
  ctx.api = async (url, opts) => {
    if (url.endsWith('/season-rechecks') && opts?.method === 'POST') {
      r03Posts++;
      return {
        job_id: 'job-r03', status: 'completed', commit_state: 'saved', view_state: 'reload_required',
        record_disposition: 'reload_required', failed_step: 'serialize_card', error_code: 'card_build_error',
        diagnostic: { diag_id: 'diag-r03', failed_step: 'serialize_card', error_code: 'card_build_error', advice: '请点击重新加载卡片' },
        summary: { archive_check: 1 },
      };
    }
    if (url.includes('/seasons/card?')) {
      r03CardGets++;
      return {
        ok: true, disposition: 'updated', primary_record_id: 's06-real',
        updated_record: { ...s06Real.raw, status_detail: '已通过只读重载恢复' },
        summary: { archive_check: 1 },
      };
    }
    return { ok: true };
  };
  await ctx.startSeasonRecheck('s06-real', 'standard', null);
  assert.equal(r03Posts, 1);
  assert(recheckBars.get('s06-real').innerHTML.includes('本季核对结果已保存，卡片未能更新。无需再次核对。'));
  assert(recheckBars.get('s06-real').innerHTML.includes('重新加载卡片'));
  // reloadRequired 期间原卡重复核对按钮必须禁用且撤掉实色
  const vmReloadReq = ctx.buildSeasonCardView(s06Real, { category: 'anomaly' });
  assert.equal(vmReloadReq.accent_action_key, null);
  assert.equal(vmReloadReq.actions.find(a => a.kind === 'recheck_evidence').disabled, true);
  // 点击只读重载 -> 恢复卡片且 POST 计数仍为 1
  await ctx.reloadSavedSeasonCard('t1', 's06-real', null);
  assert.equal(r03CardGets, 1);
  assert.equal(r03Posts, 1, 'R03: 重载已保存卡片绝对不能再发起 POST 核对');
  ctx.window.__MF_SKIP_AUTO_CARD_RELOAD = false;

  // 4c. v2.6.40 下线验证与独立外层收尾：预览 A 成功 -> 预览 B 失败必须作废旧计划且不得恢复；慢请求失败不得覆盖新预览
  assert(!html.includes('id="directoryLedgerDialog"'), 'v2.6.40 应移除旧实盘账本弹窗');
  assert(!html.includes('/api/tasks/audit/directory-ledger'), 'v2.6.40 不得再调用旧实盘账本端点');

  ctx.api = async (url) => {
    if (url === '/api/archive/show-root-cleanup/preview') {
      return {
        ok: true,
        plan_id: 'sr-plan-A',
        executable_count: 1,
        items: [{ show_name: '剧A', source_show_path: '/src/showA', target_show_path: '/dst/showA', executable: true }],
      };
    }
    return { ok: true };
  };
  await ctx.openShowRootCleanupFromCard('rec-A');
  assert.equal(getShowRootState().plan.plan_id, 'sr-plan-A');
  assert.equal(getEl('showRootCleanupExecBtn').disabled, false);

  ctx.api = async (url) => {
    if (url === '/api/archive/show-root-cleanup/preview') throw new Error('preview B network failed');
    return { ok: true };
  };
  await ctx.openShowRootCleanupFromCard('rec-B');
  assert.equal(getShowRootState().plan, null, '预览 B 失败后旧预览 A 必须作废');
  assert.equal(getEl('showRootCleanupExecBtn').disabled, true, '预览失败后确认按钮必须禁用');

  // 慢预览 A 失败晚于快预览 B 成功 -> 必须被 revision 丢弃，不得覆盖 B
  let rejectSlowA;
  ctx.api = (url, opts) => {
    const body = JSON.parse(opts.body || '{}');
    if (body.season_record_ids?.[0] === 'rec-slow-A') {
      return new Promise((_, rej) => { rejectSlowA = rej; });
    }
    return Promise.resolve({
      ok: true,
      plan_id: 'sr-plan-fast-B',
      executable_count: 1,
      items: [{ show_name: '快速外层剧B', source_show_path: '/src/fastB', target_show_path: '/dst/fastB', executable: true }],
    });
  };
  const pSlowA = ctx.openShowRootCleanupFromCard('rec-slow-A');
  await ctx.openShowRootCleanupFromCard('rec-fast-B');
  rejectSlowA(new Error('slow A timeout'));
  await pSlowA;
  assert.equal(getShowRootState().plan.plan_id, 'sr-plan-fast-B');
  assert(getEl('showRootCleanupBody').innerHTML.includes('快速外层剧B'), '慢请求 A 失败绝不能覆盖已成功的预览 B');

  const fmt422Ctx = {
    console: { error() {} },
    location: { origin: 'http://127.0.0.1:18080' },
    fetch: async () => ({
      ok: false,
      status: 422,
      statusText: 'Unprocessable Entity',
      json: async () => ({ detail: [{ type: 'string_type', loc: ['body', 'scope_root'], msg: 'Input should be a valid string' }] }),
    }),
  };
  vm.createContext(fmt422Ctx);
  const apiMatch = html.match(/async function api\([^]*?\r?\n    \}/);
  assert(apiMatch, 'Missing async function api');
  vm.runInContext(apiMatch[0], fmt422Ctx);
  let err422 = null;
  try { await fmt422Ctx.api('/api/test', { method: 'POST', body: '{}' }); } catch (e) { err422 = e; }
  assert(err422 && !String(err422.message).includes('[object Object]') && String(err422.message).includes('scope_root'), `422 数组报错必须格式化为可读文案: ${err422 && err422.message}`);
  fmt422Ctx.fetch = async () => ({
    ok: false,
    status: 400,
    statusText: 'Bad Request',
    json: async () => ({ detail: { message: '预览计划已失效' } }),
  });
  let errObj = null;
  try { await fmt422Ctx.api('/api/test', { method: 'POST', body: '{}' }); } catch (e) { errObj = e; }
  assert.strictEqual(errObj && errObj.message, '预览计划已失效');

  console.log('ALL v2.6.37 CARDS, BUTTONS, RECHECK & LEDGER UI ACCEPTANCE TESTS PASSED!');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
