/**
 * v2.6.12 -> v2.6.40 弹窗滚动穿透防护与独立外层收尾（含同ID嵌套/差异零覆盖）前端契约测试
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 语法完整性检查：所有内联 script 必须零语法错误通过 VM 编译
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

// 2. 原生 <dialog> 样式隔离与实盘账本/对账条彻底下线校验
assert.match(html, /<dialog\s+id="showRootCleanupDialog"\s+closedby="any"\s+aria-labelledby="showRootCleanupTitle"/);
assert.match(html, /dialog:modal\s*\{\s*overscroll-behavior:\s*contain;/);
assert.match(html, /dialog::backdrop\s*\{[^}]*overflow:\s*hidden;[^}]*overscroll-behavior:\s*contain;/);
assert(!html.includes('id="directoryLedgerDialog"'), 'v2.6.40 应移除旧实盘目录账本弹窗');
assert(!html.includes('id="taskDirectoryReconcileBar"'), 'v2.6.40 应移除旧任务对账条');
assert(!html.includes('function renderTaskDirectoryReconcileBar'), 'v2.6.40 应移除 renderTaskDirectoryReconcileBar');
assert.match(html, /正片在内层目录，外层还有附件/);

// 3. 验证独立外层收尾弹窗展示同 ID 嵌套层级与同名附件零覆盖差异
const elements = new Map();
function getElementById(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      innerHTML: '',
      textContent: '',
      className: '',
      open: false,
      disabled: false,
      classList: { add() {}, remove() {}, toggle() {} },
      showModal() { this.open = true; },
      close() { this.open = false; },
    });
  }
  return elements.get(id);
}

const ctx = {
  document: { getElementById },
  currentTaskId: 't-nested',
  taskList: [],
  confirm: () => true,
  escapeHtml: (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  escapeJsAttr: (s) => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
  api: async (url) => {
    if (url === '/api/archive/show-root-cleanup/preview') {
      return {
        ok: true,
        plan_id: 'plan-nested-1',
        executable_count: 1,
        items: [{
          show_name: '同ID嵌套剧 (2025)',
          source_show_path: '/src/outer',
          target_show_path: '/dst/outer',
          executable: true,
          is_nested_same_id: true,
          cleanup_layers: [{ path: '/src/outer/inner' }, { path: '/src/outer' }],
          archived_season_videos: { 'Season 1': 12 },
          assets_to_migrate: [{ name: 'fanart.jpg' }],
          duplicate_assets_to_clean: [{ name: 'poster.jpg' }],
          attachment_diffs: [{ name: 'tvshow.nfo', primary_size: 400, secondary_size: 800, resolution: '保留较大文件' }],
        }],
      };
    }
    return { ok: true };
  },
};
vm.createContext(ctx);
const s14Start = html.indexOf('// ── 14. 独立「外层收尾」');
const s14End = html.indexOf('// ── 15. 系统配置中心控制器');
assert(s14Start > 0 && s14End > s14Start);
vm.runInContext(html.slice(s14Start, s14End), ctx);

(async () => {
  await ctx.openShowRootCleanupFromCard('rec-nested');
  const bodyHtml = getElementById('showRootCleanupBody').innerHTML;
  assert(bodyHtml.includes('同ID嵌套由内到外顺序：/src/outer/inner → /src/outer'));
  assert(bodyHtml.includes('同名附件差异零覆盖保护'));
  assert(bodyHtml.includes('fanart.jpg'));
  console.log('PASS: v2.6.12 -> v2.6.40 native dialog containment & standalone show-root nested cleanup UI verified');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
