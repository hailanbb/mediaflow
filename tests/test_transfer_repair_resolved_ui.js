const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

const elements = new Map();
function makeEl(id) {
  const classes = new Set();
  const attrs = new Map();
  return {
    id,
    value: '',
    checked: false,
    disabled: false,
    textContent: '',
    innerHTML: '',
    dataset: {},
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
      contains: c => classes.has(c),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: k => attrs.get(k) || null,
    querySelectorAll: () => [],
    addEventListener: () => {},
  };
}
function getElementById(id) {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
}

const apiCalls = [];
const toasts = [];
let reloadDataCount = 0;
let reloadItemsCount = 0;
let confirmResult = true;

const ctx = vm.createContext({
  document: {
    getElementById,
    querySelectorAll: () => [],
    activeElement: null,
  },
  window: {},
  HTMLElement: { prototype: {} },
  getComputedStyle: () => ({ direction: 'ltr' }),
  confirm() { return confirmResult; },
  showToast(msg, type) { toasts.push({ msg, type }); },
  loadTransferRepairData() { reloadDataCount += 1; },
  loadTransferRepairItems() { reloadItemsCount += 1; },
  formatRepairBytes: b => `${b} B`,
  currentTransferRepairTab: 'resolved',
  currentTransferRepairGroupBy: 'work',
  currentResolvedDays: 0,
  currentTransferRepairSummary: {
    counts: { resolved_total: 120, resolved_3d: 5, resolved_7d: 18, resolved_30d: 64 },
  },
  currentTransferRepairItems: [],
  currentResolvedRepairTotal: 120,
  selectedTransferRepairIds: new Set(),
  selectedResolvedRepairIds: new Set(),
  api: async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    apiCalls.push({ url, method: opts.method || 'GET', body });
    if (url === '/api/moviepilot/transfer-repair/delete-batch') {
      const cnt = body && body.item_ids ? body.item_ids.length : (body && body.days ? 18 : 120);
      return { ok: true, deleted: cnt, message: `已清除 ${cnt} 条本地记录` };
    }
    return { ok: true };
  },
});

const fnNames = [
  'escapeHtml',
  'formatRepairShortTime',
  '_ensureResolvedToolbarRovingFocus',
  'renderResolvedRepairToolbar',
  'setResolvedRepairDaysFilter',
  'updateResolvedRepairSelectionUI',
  'toggleResolvedRepairSelect',
  'toggleResolvedRepairGroupSelect',
  'toggleSelectAllResolvedRepairs',
  'deleteSelectedResolvedRepairs',
  'deleteAllResolvedRepairs',
  'renderTransferRepairGroupCard',
  'renderTransferRepairItemCard',
];
for (const name of fnNames) {
  const m = html.match(new RegExp('(async )?function ' + name + '\\([^]*?\\n    \\}'));
  assert.ok(m, `Missing function ${name} in frontend/index.html`);
  vm.runInContext(m[0], ctx);
}

(async () => {
  const resolvedItems = [
    {
      id: 'res-1',
      title: '密室大逃脱',
      media_type: 'tv',
      season_number: 7,
      episode_numbers: [1],
      file_basename: 'Show.S07E01.mp4',
      source_path: '/src/Show.S07E01.mp4',
      target_path: '/dst/Season 7/密室大逃脱 - S07E01.mp4',
      file_size: 2048,
      latest_history_id: 3001,
      status: 'resolved',
      resolution_code: 'repaired',
      resolved_at: '2026-12-08T12:00:00+00:00',
      main_block_reason: '已完成整理并经存储实查核验目标视频落地',
      verification: { auto_scrape_status: 'completed', scraped_at: '2026-12-08T12:00:10+00:00', nfo_count: 2, image_count: 3 },
    },
    {
      id: 'res-2',
      title: '密室大逃脱',
      media_type: 'tv',
      season_number: 7,
      episode_numbers: [2],
      file_basename: 'Show.S07E02.mp4',
      source_path: '/src/Show.S07E02.mp4',
      target_path: '/dst/Season 7/密室大逃脱 - S07E02.mp4',
      file_size: 2048,
      latest_history_id: 3002,
      status: 'resolved',
      resolution_code: 'repaired',
      resolved_at: '2026-12-08T12:01:00+00:00',
      main_block_reason: '已完成整理并经存储实查核验目标视频落地',
      verification: { auto_scrape_status: 'completed', scraped_at: '2026-12-08T12:01:10+00:00', nfo_count: 2, image_count: 3 },
    },
  ];
  ctx.currentTransferRepairItems = resolvedItems;

  // 1. 工具栏语义、时间范围筛选（全部/近3天/7天/30天）与全部清除按钮
  ctx.renderResolvedRepairToolbar();
  const wrapHtml = getElementById('trResolvedToolbarWrap').innerHTML;
  assert.ok(wrapHtml.includes('role="toolbar"'), '工具栏需具备 role="toolbar"');
  assert.ok(wrapHtml.includes('focusgroup="toolbar wrap"'), '工具栏需支持 focusgroup="toolbar wrap"');
  assert.ok(wrapHtml.includes('role="separator"'), '工具栏分组需使用 role="separator"');
  assert.ok(wrapHtml.includes('role="status"'), '工具栏外需提供 role="status" 状态行');
  assert.ok(wrapHtml.includes('近 3 天') && wrapHtml.includes('近 7 天') && wrapHtml.includes('近 30 天'), '应提供近 3/7/30 天筛选按钮');
  assert.ok(wrapHtml.includes('data-resolved-days="0" aria-pressed="true"'), '默认应选中全部');
  assert.ok(wrapHtml.includes('全部清除 (120)'), '全部清除按钮应展示总条数');

  // 2. 分组卡片与单条卡片：自动补刮削状态展示 + 显式 label for/id 复选框
  const groupHtml = ctx.renderTransferRepairGroupCard(
    { label: '密室大逃脱 · S07', title: '密室大逃脱', tmdb_id: 89861, items: resolvedItems },
    0
  );
  assert.ok(groupHtml.includes('已自动补刮削 · NFO 2 / 图 3'), '已自动补刮削的组应展示绿色状态徽章');
  assert.ok(groupHtml.includes('id="trResGrpChk-0"') && groupHtml.includes('for="trResGrpChk-0"'), '组级勾选框应显式 for/id 绑定');
  assert.ok(groupHtml.includes('id="trResChk-res-1"') && groupHtml.includes('for="trResChk-res-1"'), '单行勾选框应显式 for/id 绑定');
  assert.ok(groupHtml.includes('已自动补刮'), '单行应展示自动补刮微型状态');

  // 3. 切换近 7 天筛选
  ctx.setResolvedRepairDaysFilter(7);
  assert.equal(ctx.currentResolvedDays, 7);
  assert.equal(reloadItemsCount, 1);
  ctx.currentResolvedRepairTotal = 18;
  ctx.renderResolvedRepairToolbar();
  const wrap7Html = getElementById('trResolvedToolbarWrap').innerHTML;
  assert.ok(wrap7Html.includes('data-resolved-days="7" aria-pressed="true"'), '近 7 天按钮应置 aria-pressed="true"');
  assert.ok(wrap7Html.includes('清除近 7 天 (18)'), '筛选模式下应提供清除当前时间范围按钮');
  assert.ok(wrap7Html.includes('全部清除 (120)'), '筛选模式下也应保留全部清除按钮');

  // 4. 勾选所选删除 & 取消确认保护
  getElementById('trDeleteSelectedResolvedBtn').classList.add('hidden');
  ctx.toggleResolvedRepairSelect('res-1', true);
  assert.equal(ctx.selectedResolvedRepairIds.size, 1);
  assert.equal(getElementById('trDeleteSelectedResolvedBtn').classList.contains('hidden'), false);
  ctx.toggleSelectAllResolvedRepairs();
  assert.equal(ctx.selectedResolvedRepairIds.size, 2);

  confirmResult = false;
  await ctx.deleteSelectedResolvedRepairs();
  assert.equal(apiCalls.length, 0);

  confirmResult = true;
  await ctx.deleteSelectedResolvedRepairs();
  assert.equal(apiCalls.length, 1);
  assert.deepEqual(apiCalls[0].body, { scope: 'resolved_selected', item_ids: ['res-1', 'res-2'] });
  assert.equal(ctx.selectedResolvedRepairIds.size, 0);
  assert.equal(reloadDataCount, 1);

  // 5. 清除近 7 天 vs 全部清除
  await ctx.deleteAllResolvedRepairs(7);
  assert.deepEqual(apiCalls[1].body, { scope: 'resolved_all', days: 7 });

  await ctx.deleteAllResolvedRepairs(0);
  assert.deepEqual(apiCalls[2].body, { scope: 'resolved_all' });
  assert.equal(reloadDataCount, 3);
  assert.ok(toasts.some(t => t.type === 'success'));

  console.log('ALL RESOLVED AUTO-SCRAPE & CLEANUP UI CHECKS PASSED!');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
