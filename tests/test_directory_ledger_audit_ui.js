const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 语法完整性检查
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

// 2. 侧边栏独立分组顺序：初检任务列表 -> MoviePilot 运维 -> 网盘实盘治理（不再嵌套在 MoviePilot 运维内部）
const mpIdx = html.indexOf('MoviePilot 运维');
const govIdx = html.indexOf('网盘实盘治理');
const navLedgerIdx = html.indexOf('id="nav-directory-ledger"');
assert(govIdx > 0 && mpIdx > 0 && navLedgerIdx > 0, 'sidebar sections must exist');
assert(mpIdx < govIdx && govIdx < navLedgerIdx, '网盘实盘治理应位于 MoviePilot 运维下方且包含实盘目录与清理审计入口');
assert.match(html, /id="nav-directory-ledger-badge"/);
assert.match(html, /id="ledgerActionStatus"[^>]*role="status"[^>]*class="mf-sr-only"/);

// 3. 验证全局打开不填总根、有异常默认定位 actionable、渲染范围切换/查看内容/预览清残壳/直达 CD2/清除已完成回执
const elements = new Map();
function makeEl(id) {
  const el = {
    id,
    value: '',
    innerHTML: '',
    textContent: '',
    className: '',
    open: false,
    disabled: false,
    showModal() { this.open = true; },
    close() { this.open = false; },
    addEventListener() {},
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { left: 0, right: 100, top: 0, bottom: 100 }; },
  };
  return el;
}
function getElementById(id) {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
}

const apiCalls = [];
const mockLedgerPayload = {
  scope_root: '',
  source_root: '/115/Library_incs/nas',
  checked_at: '2026-12-05T03:21:42',
  actionable_count: 2,
  pending_root_audit_count: 0,
  total_actionable_count: 2,
  counts: {
    top_level_dir_count: 3,
    physical_season_dir_count: 3,
    total_file_count: 50,
    video_file_count: 12,
    managed_with_video_count: 1,
    attachment_shell_count: 0,
    archive_matched_shell_count: 0,
    nested_same_id_count: 0,
    season_attachment_only_count: 1,
    empty_dir_count: 1,
    read_failed_count: 0,
  },
  available_scopes: [
    { scope_root: '/115/Library_incs/nas/动漫/日韩动漫', label: '动漫/日韩动漫', total_dirs: 2, actionable_count: 1 },
    { scope_root: '/115/Library_incs/nas/电视剧/纪录片', label: '电视剧/纪录片', total_dirs: 1, actionable_count: 1 },
  ],
  items: [
    {
      path: '/115/Library_incs/nas/动漫/日韩动漫/正常番 (2025) [tmdbid=1]',
      name: '正常番 (2025) [tmdbid=1]',
      scope_root: '/115/Library_incs/nas/动漫/日韩动漫',
      ledger_status: 'managed',
      physical_season_count: 1,
      video_file_count: 12,
      total_file_count: 30,
    },
    {
      path: '/115/Library_incs/nas/动漫/日韩动漫/笨拙至极的前辈 (2025) [tmdbid=284433]',
      name: '笨拙至极的前辈 (2025) [tmdbid=284433]',
      scope_root: '/115/Library_incs/nas/动漫/日韩动漫',
      ledger_status: 'season_attachment_only',
      physical_season_count: 1,
      video_file_count: 0,
      total_file_count: 20,
    },
    {
      path: '/115/Library_incs/nas/电视剧/纪录片/马修派瑞 (2026) [tmdbid=333533]',
      name: '马修派瑞 (2026) [tmdbid=333533]',
      scope_root: '/115/Library_incs/nas/电视剧/纪录片',
      ledger_status: 'empty_dir',
      physical_season_count: 0,
      video_file_count: 0,
      total_file_count: 0,
    },
  ],
  audits: [
    {
      id: 'a1',
      source_show_path: '/115/Library_incs/nas/电视剧/纪录片/进化',
      show_name: '进化',
      action: 'clean_source_redundant',
      root_state: 'root_cleaned',
      last_verified_at: '2026-12-08T03:35:46',
    },
  ],
};

const ctx = {
  document: { getElementById },
  HTMLDialogElement: { prototype: { closedBy: 'any' } },
  HTMLElement: { prototype: { focusGroup: '' } },
  currentTaskId: null,
  taskList: [],
  configRoots: { source_root: '/115/Library_incs/nas', cd2_url: 'http://192.168.1.2:19798' },
  escapeHtml: (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  escapeJsAttr: (s) => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
  renderCd2DirJumpBtn: (p, lbl) => `<a href="cd2://${p}">${lbl}</a>`,
  showToast() {},
  confirm: () => true,
  api: async (url, opts) => {
    apiCalls.push({ url, opts });
    if (url.startsWith('/api/tasks/audit/directory-ledger')) return mockLedgerPayload;
    return { ok: true };
  },
};
vm.createContext(ctx);

const startMarker = '// ── 14. 独立实盘物理目录账本';
const endMarker = '// ── v2.6.25 超范围尾集迁入 Season 0';
const startIdx = html.indexOf(startMarker);
const endIdx = html.indexOf(endMarker);
assert(startIdx > 0 && endIdx > startIdx, 'ledger controller block must exist');
vm.runInContext(html.slice(startIdx, endIdx), ctx);

(async () => {
  await ctx.openDirectoryLedgerDialog(true);
  assert.equal(apiCalls[0].url, '/api/tasks/audit/directory-ledger', '全局打开不应强塞总根做等值过滤');
  assert.equal(getElementById('ledgerScopeInput').value, '');
  assert.equal(getElementById('nav-directory-ledger-badge').textContent, '2项待处理');

  const bodyHtml = getElementById('directoryLedgerBody').innerHTML;
  assert(bodyHtml.includes('role="toolbar"'), '应包含无障碍 toolbar');
  assert(bodyHtml.includes('focusgroup="toolbar wrap"'), '应启用 focusgroup 导航');
  assert(bodyHtml.includes('待处理异常'), '应提供待处理异常一键筛选');
  assert(bodyHtml.includes('纯空目录'), '应提供纯空目录筛选');
  assert(bodyHtml.includes('动漫/日韩动漫'), '应展示已盘点范围快捷切换');
  assert(bodyHtml.includes('笨拙至极的前辈'), '默认异常视图应直接命中季仅附件残壳');
  assert(bodyHtml.includes('马修派瑞'), '默认异常视图应直接命中纯空目录');
  assert(!bodyHtml.includes('正常番 (2025)'), '有异常时默认切 actionable 隐藏正常在管剧集');
  assert(bodyHtml.includes('查看内容'), '行内应提供实时查看目录内容按钮');
  assert(bodyHtml.includes('预览清残壳'), '残壳/空目录行内应提供预览清残壳按钮');
  assert(bodyHtml.includes('直达 CD2'), '行内应提供直达 CD2 链接');
  assert(bodyHtml.includes('上次盘点：'), '应明确展示账本来源与上次盘点时间');
  assert(bodyHtml.includes('清除已完成历史回执'), '审计回执区应提供清理已完成历史回执能力');

  // 4. 验证对齐五大模块的 resolveCd2LedgerJumpTargets 智能降级与归档直达
  const tAlive = ctx.resolveCd2LedgerJumpTargets({
    path: '/115/Library_incs/nas/电视剧/纪录片/马修派瑞 (2026) [tmdbid=333533]',
    scope_root: '/115/Library_incs/nas/电视剧/纪录片',
    ledger_status: 'season_attachment_only',
    archive_matched: true,
    archive_show_path: '/115/Library_incs/nas.finish/电视剧/纪录片/马修派瑞 (2026) [tmdbid=333533]',
  });
  assert.equal(tAlive.srcPath, '/115/Library_incs/nas/电视剧/纪录片/马修派瑞 (2026) [tmdbid=333533]');
  assert.equal(tAlive.srcLabel, '直达 CD2');
  assert.equal(tAlive.arcPath, '/115/Library_incs/nas.finish/电视剧/纪录片/马修派瑞 (2026) [tmdbid=333533]');
  assert.equal(tAlive.arcLabel, '直达归档目录');

  const tGone = ctx.resolveCd2LedgerJumpTargets(
    {
      path: '/115/Library_incs/nas/动漫/日韩动漫/笨拙至极的前辈 (2025) [tmdbid=284433]',
      scope_root: '/115/Library_incs/nas/动漫/日韩动漫',
      ledger_status: 'season_attachment_only',
    },
    { error: 'find by path: not found' }
  );
  assert.equal(tGone.srcPath, '/115/Library_incs/nas/动漫/日韩动漫');
  assert.equal(tGone.srcLabel, '打开源分类目录');

  console.log('PASS: directory ledger audit upgrade UI verified');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
