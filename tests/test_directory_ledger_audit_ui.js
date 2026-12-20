/**
 * v2.6.40 侧边栏「系统配置」入口替换、网盘实盘治理下线与独立「外层收尾」弹窗前端契约测试
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 语法完整性检查
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

// 2. 侧边栏独立分组顺序：初检任务列表 -> MoviePilot 运维 -> 系统配置（原「网盘实盘治理」已彻底移除）
const mpIdx = html.indexOf('MoviePilot 运维');
const sysIdx = html.indexOf('id="nav-system-settings"');
assert(mpIdx > 0 && sysIdx > mpIdx, '系统配置入口应位于 MoviePilot 运维下方');
assert.match(html, /id="nav-system-settings-badge"/);
assert(!html.includes('网盘实盘治理'), '不应再包含已下线的「网盘实盘治理」侧栏分组');
assert(!html.includes('id="nav-directory-ledger"'), '不应再包含旧侧栏账本入口');
assert(!html.includes('id="directoryLedgerDialog"'), '不应再包含旧实盘目录账本弹窗');
assert(!html.includes('id="taskDirectoryReconcileBar"'), '不应再包含旧任务对账条');
assert(!html.includes('/api/tasks/audit/directory-ledger'), '前端源码不得再请求已下线的内部账本接口');
assert.match(html, /<dialog\s+id="showRootCleanupDialog"\s+closedby="any"\s+aria-labelledby="showRootCleanupTitle"/);

// 3. 验证独立「外层收尾」预览、勾选、执行、失败作废与断网防重发机制
const elements = new Map();
function makeEl(id) {
  return {
    id,
    value: '',
    innerHTML: '',
    textContent: '',
    className: '',
    open: false,
    disabled: false,
    classList: {
      _s: new Set(),
      add(...xs) { xs.forEach(x => this._s.add(x)); },
      remove(...xs) { xs.forEach(x => this._s.delete(x)); },
      contains(x) { return this._s.has(x); },
    },
    showModal() { this.open = true; },
    close() { this.open = false; },
    setAttribute() {},
    removeAttribute() {},
    addEventListener() {},
    querySelectorAll() { return []; },
  };
}
function getElementById(id) {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
}

const apiCalls = [];
let mockHandler = null;
const ctx = {
  document: { getElementById, addEventListener() {}, visibilityState: 'visible' },
  window: { addEventListener() {} },
  currentTaskId: 'task-1',
  taskList: [{ id: 'task-1', title: '剧集任务' }],
  loadTasks: async () => {},
  selectTask: async () => {},
  escapeHtml: (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  escapeJsAttr: (s) => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
  confirm: () => true,
  api: async (url, opts) => {
    apiCalls.push({ url, opts });
    return mockHandler ? mockHandler(url, opts) : { ok: true };
  },
};
vm.createContext(ctx);

const s14Start = html.indexOf('// ── 14. 独立「外层收尾」');
const s14End = html.indexOf('// ── 15. 系统配置中心控制器');
assert(s14Start > 0 && s14End > s14Start, 'standalone show-root cleanup controller must exist');
vm.runInContext(html.slice(s14Start, s14End), ctx);

(async () => {
  mockHandler = async (url, opts) => {
    if (url === '/api/archive/show-root-cleanup/preview') {
      const body = JSON.parse(opts.body);
      assert.deepEqual(body.season_record_ids, ['rec-101']);
      return {
        ok: true,
        plan_id: 'sr-plan-1',
        executable_count: 1,
        items: [{
          show_name: '测试剧集',
          source_show_path: '/src/ShowA',
          target_show_path: '/dst/ShowA',
          executable: true,
          archived_season_videos: { 'Season 1': 12 },
          assets_to_migrate: [{ name: 'poster.jpg' }],
          duplicate_assets_to_clean: [{ name: 'tvshow.nfo' }],
          attachment_diffs: [],
        }],
      };
    }
    if (url === '/api/archive/show-root-cleanup/execute') {
      return {
        ok: true,
        message: '已清理 1 个源剧集外层',
        results: [{ source_show_path: '/src/ShowA', status: 'cleaned', ok: true, message: '收尾完成' }],
      };
    }
    throw new Error('Unexpected URL: ' + url);
  };

  await ctx.openShowRootCleanupFromCard('rec-101');
  assert.equal(getElementById('showRootCleanupDialog').open, true);
  assert.equal(getElementById('showRootCleanupExecBtn').disabled, false);
  assert(getElementById('showRootCleanupBody').innerHTML.includes('测试剧集'));

  // 取消全部勾选 -> 执行按钮禁用
  ctx.toggleShowRootCleanupItem('/src/ShowA', false);
  assert.equal(getElementById('showRootCleanupExecBtn').disabled, true);
  ctx.toggleShowRootCleanupItem('/src/ShowA', true);
  assert.equal(getElementById('showRootCleanupExecBtn').disabled, false);

  // 执行成功 -> 回执展示且旧计划失效不可重复执行
  await ctx.executeStandaloneShowRootCleanup();
  assert.equal(getElementById('showRootCleanupExecBtn').disabled, true);
  assert(getElementById('showRootCleanupBody').innerHTML.includes('已清理 1 个源剧集外层'));
  const execCallsBefore = apiCalls.filter(c => c.url.includes('/execute')).length;
  await ctx.executeStandaloneShowRootCleanup();
  assert.equal(apiCalls.filter(c => c.url.includes('/execute')).length, execCallsBefore, '完成后再次点击不得重复执行');

  // 执行阶段断网失败 -> 旧计划作废、不自动重试、提示重新预览核对
  mockHandler = async (url) => {
    if (url.includes('/preview')) {
      return {
        ok: true,
        plan_id: 'sr-plan-2',
        executable_count: 1,
        items: [{ show_name: '断网剧', source_show_path: '/src/ShowB', target_show_path: '/dst/ShowB', executable: true }],
      };
    }
    throw new Error('Failed to fetch');
  };
  await ctx.openShowRootCleanupFromCard('rec-102');
  const callsBeforeDisconnect = apiCalls.length;
  await ctx.executeStandaloneShowRootCleanup();
  assert.equal(apiCalls.length, callsBeforeDisconnect + 1, '断网时严禁自动重发');
  assert.equal(getElementById('showRootCleanupExecBtn').disabled, true);
  assert(getElementById('showRootCleanupStatusBar').innerHTML.includes('重新预览核对'));

  console.log('PASS: system settings sidebar replacement & standalone show-root cleanup UI verified');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
