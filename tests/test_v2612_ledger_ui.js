const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 语法完整性检查：所有内联 script 必须零语法错误通过 VM 编译
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

// 2. 原生 <dialog> 实盘账本结构与 Modern Web Guidance 规范审计
assert.match(html, /<dialog\s+id="directoryLedgerDialog"\s+closedby="any"\s+aria-labelledby="directoryLedgerTitle"/);
assert.match(html, /dialog:modal\s*\{\s*overscroll-behavior:\s*contain;/);
assert.match(html, /dialog::backdrop\s*\{[^}]*overflow:\s*hidden;[^}]*overscroll-behavior:\s*contain;/);
assert.match(html, /季已归档，外层待收尾/);
assert.match(html, /同ID目录嵌套/);
assert.match(html, /真实顶层：/);
assert.match(html, /嵌套内层：/);
assert.match(html, /待办为 0 不代表网盘已清空/);

// 3. 验证 renderTaskDirectoryReconcileBar 严格分离顶层物理目录数与五模块季数
const elements = new Map();
function getElementById(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      innerHTML: '',
      textContent: '',
      className: '',
      classList: { add() {}, remove() {}, toggle() {} },
    });
  }
  return elements.get(id);
}
const ctx = {
  document: { getElementById },
  renderTaskInspectionIntegrityCard() {},
  getReviewSingleSeasonItems: (t) => (t.categories?.review || []),
};
vm.createContext(ctx);
const barFn = html.match(/function renderTaskDirectoryReconcileBar\(task\)\s*\{[^]*?\n    \}/);
assert(barFn, 'renderTaskDirectoryReconcileBar must exist');
vm.runInContext(barFn[0], ctx);

ctx.renderTaskDirectoryReconcileBar({
  summary: {
    source_dir_count: 228,
    top_level_dir_count: 228,
    physical_season_dir_count: 248,
    total_file_count: 10554,
    video_file_count: 3054,
    attachment_shell_count: 16,
    archive_matched_shell_count: 15,
    unmatched_shell_count: 1,
    nested_same_id_count: 1,
    season_attachment_only_count: 1,
    total_seasons: 210,
    review_needed: 0,
    archive_check: 0,
    download_needed: 0,
    archive_ready: 0,
    airing: 210,
  },
});

const barHtml = getElementById('taskDirectoryReconcileBar').innerHTML;
assert(barHtml.includes('实盘顶层目录 <b>228</b> 个'));
assert(barHtml.includes('物理季目录 <b>248</b> 个'));
assert(barHtml.includes('纯附件外壳 16（归档匹配 15 / 未匹配 1）'));
assert(barHtml.includes('同ID嵌套 1'));
assert(barHtml.includes('季仅附件 1'));
assert(barHtml.includes('五模块已分类 210 季'));
assert(barHtml.includes('待办为 0 不代表网盘已清空（实盘仍有 228 个顶层目录）'));
assert.match(html, /同名同大小不单独代表内容相同；同名大小不同默认保留双方不删源/);
assert.match(html, /updateShowRootCleanupPolicy\('conflictPolicy'/);

console.log('PASS: v2.6.13 directory ledger dialog, root attachment policy preview, and zero-todo guard verified');
