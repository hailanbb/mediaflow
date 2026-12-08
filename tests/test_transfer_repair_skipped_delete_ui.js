const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

const elements = new Map();
function makeEl(id) {
  const classes = new Set();
  return {
    id,
    value: '',
    checked: false,
    disabled: false,
    textContent: '',
    innerHTML: '',
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
      contains: c => classes.has(c),
    },
  };
}
function getElementById(id) {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
}

const apiCalls = [];
const toasts = [];
let reloadCount = 0;
let confirmResult = true;

const ctx = vm.createContext({
  document: { getElementById },
  window: {},
  confirm() { return confirmResult; },
  showToast(msg, type) { toasts.push({ msg, type }); },
  loadTransferRepairData() { reloadCount += 1; },
  currentSkippedRepairItems: [],
  currentSkippedRepairTotal: 0,
  selectedSkippedRepairIds: new Set(),
  api: async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    apiCalls.push({ url, method: opts.method || 'GET', body });
    if (url === '/api/moviepilot/transfer-repair/delete-batch') {
      const cnt = body && body.item_ids ? body.item_ids.length : 70;
      return { ok: true, deleted: cnt, message: `已删除 ${cnt} 条本地记录` };
    }
    return { ok: true };
  },
});

const fnNames = [
  'escapeHtml',
  'renderRulesAndRecords',
  'updateSkippedRepairSelectionUI',
  'toggleSkippedRepairSelect',
  'toggleSelectAllSkippedRepairs',
  'deleteSelectedSkippedRepairs',
  'deleteAllSkippedRepairs',
];
for (const name of fnNames) {
  const m = html.match(new RegExp('(async )?function ' + name + '\\([^]*?\\n    \\}'));
  assert.ok(m, `Missing function ${name} in frontend/index.html`);
  vm.runInContext(m[0], ctx);
}

(async () => {
  // 1. 渲染跳过与搁置记录：显示总条数、原生 checkbox + for/id、全选与清空按钮
  const container = makeEl('transferQueueContainer');
  const items = [
    { id: 's-1', file_basename: 'Dasher.2026.mkv', raw_error: '/video/downloads/电影/Dasher.2026.mkv 不存在', skip_reason: 'source_missing', is_protected: false },
    { id: 's-2', file_basename: 'The.Bride.2026.mkv', raw_error: '手动搁置', skip_reason: null, is_protected: true },
  ];
  ctx.currentSkippedRepairItems = items;
  ctx.currentSkippedRepairTotal = 70;
  ctx.renderRulesAndRecords(container, [], items, 70);

  assert.ok(container.innerHTML.includes('跳过与搁置记录 (共 70 条 · 当前显示 2 条)'), '总数超过当前展示数时应明确标出总数与当前数');
  assert.ok(container.innerHTML.includes('id="trSkipChk-s-1"'), '每行应渲染唯一 checkbox id');
  assert.ok(container.innerHTML.includes('for="trSkipChk-s-1"'), 'checkbox 应通过显式 label for/id 关联');
  assert.ok(container.innerHTML.includes('toggleSelectAllSkippedRepairs()'), '应提供全选当前按钮');
  assert.ok(container.innerHTML.includes('deleteSelectedSkippedRepairs()'), '应提供批量删除所选按钮');
  assert.ok(container.innerHTML.includes('deleteAllSkippedRepairs()'), '应提供清空全部按钮');
  assert.ok(container.innerHTML.includes('清空全部 (70)'), '清空全部按钮应显示真实总数');

  // 2. 勾选单条与全选切换
  getElementById('trDeleteSelectedSkippedBtn').classList.add('hidden');
  ctx.toggleSkippedRepairSelect('s-1', true);
  assert.equal(ctx.selectedSkippedRepairIds.size, 1);
  assert.equal(getElementById('trDeleteSelectedSkippedBtn').classList.contains('hidden'), false);
  assert.ok(getElementById('trDeleteSelectedSkippedBtn').innerHTML.includes('批量删除所选 (1)'));

  ctx.toggleSelectAllSkippedRepairs();
  assert.equal(ctx.selectedSkippedRepairIds.size, 2);
  assert.equal(getElementById('trSkipChk-s-1').checked, true);
  assert.equal(getElementById('trSkipChk-s-2').checked, true);
  assert.equal(getElementById('trSelectAllSkippedBtn').textContent, '取消全选');

  // 3. 批量删除所选：取消确认不发请求，确认后提交 item_ids 并清空勾选与刷新
  confirmResult = false;
  await ctx.deleteSelectedSkippedRepairs();
  assert.equal(apiCalls.length, 0);

  confirmResult = true;
  await ctx.deleteSelectedSkippedRepairs();
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0].url, '/api/moviepilot/transfer-repair/delete-batch');
  assert.deepEqual(apiCalls[0].body, { item_ids: ['s-1', 's-2'] });
  assert.equal(ctx.selectedSkippedRepairIds.size, 0);
  assert.equal(reloadCount, 1);
  assert.ok(toasts.some(t => t.type === 'success'));

  // 4. 清空全部：确认后提交 scope='skipped_and_protected'
  await ctx.deleteAllSkippedRepairs();
  assert.equal(apiCalls.length, 2);
  assert.deepEqual(apiCalls[1].body, { scope: 'skipped_and_protected' });
  assert.equal(reloadCount, 2);

  console.log('ALL SKIPPED BATCH DELETE UI CHECKS PASSED!');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
