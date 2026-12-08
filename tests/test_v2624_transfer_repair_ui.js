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
    style: {},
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
let closedModal = '';
let openedModal = '';
let confirmResult = true;

const thisRunRadio = { value: 'this_run', checked: true };
const pkgRadio = { value: 'this_package', checked: false };

const ctx = vm.createContext({
  document: {
    getElementById,
    querySelector(sel) {
      if (sel === 'input[name="repairChoiceScopeRadio"][value="this_run"]') return thisRunRadio;
      if (sel === 'input[name="repairChoiceScopeRadio"]:checked') {
        return pkgRadio.checked ? pkgRadio : thisRunRadio;
      }
      return null;
    },
  },
  window: {},
  confirm() { return confirmResult; },
  openModal(id) { openedModal = id; },
  closeModal(id) { closedModal = id; },
  showToast(msg, type) { toasts.push({ msg, type }); },
  loadTransferRepairData() { reloadCount += 1; },
  formatRepairBytes(b) { return `${b} B`; },
  currentTransferRepairTab: 'pending',
  selectedTransferRepairIds: new Set(),
  currentRepairDetailItem: null,
  api: async (url, opts = {}) => {
    apiCalls.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
    if (url === '/api/moviepilot/transfer-repair/items/movie-1') {
      return {
        id: 'movie-1',
        title: '逃出布迪秀',
        mp_title: '逃出布迪秀',
        media_type: 'movie',
        tmdb_id: 1514026,
        season_number: null,
        episode_numbers: [],
        status: 'ready',
        is_protected: false,
        source_path: '/video/downloads/电影/Buddy.2026/Buddy.2026.mkv',
        file_basename: 'Buddy.2026.mkv',
        file_size: 15219389233,
        evidence: {
          storage_probe: {
            storage_healthy: true,
            source_exists: true,
            expected_target_path: '/video/link/电影/外语电影/逃出布迪秀 (2026)/逃出布迪秀 (2026).mkv',
          },
        },
        plan: {},
      };
    }
    if (url === '/api/moviepilot/transfer-repair/items/movie-1/preview') {
      return {
        ok: true,
        resolved: true,
        status: 'resolved',
        message: '目标视频已核实存在且大小有效，MediaFlow 已核实结案',
        preview: { target_path: '/video/link/电影/外语电影/逃出布迪秀 (2026)/逃出布迪秀 (2026).mkv' },
      };
    }
    if (url === '/api/moviepilot/transfer-repair/items/movie-1/plan') {
      return { ok: true, status: 'ready', message: '选择已更新并生成计划' };
    }
    if (url === '/api/moviepilot/transfer-repair/items/movie-1/protect') {
      return { ok: true, is_protected: true, status: 'protected' };
    }
    return { ok: true };
  },
});

const fnNames = [
  'escapeHtml',
  'renderTransferRepairItemCard',
  'previewSingleRepair',
  'protectRepairItemWithConfirm',
  'openRepairDetailModal',
  'protectRepairFromDetail',
  'syncRepairChoiceFormByMediaType',
  'protectRepairFromChoiceModal',
  'openRepairChoiceModal',
  'submitRepairChoice',
];
for (const name of fnNames) {
  const m = html.match(new RegExp('(async )?function ' + name + '\\([^]*?\\n    \\}'));
  assert.ok(m, `Missing function ${name} in frontend/index.html`);
  vm.runInContext(m[0], ctx);
}

(async () => {
  // 1. ready 卡片包含「整理 / 预览 / 重新核实 / 修改参数 / 详情」，不含易误触一键搁置
  const readyHtml = ctx.renderTransferRepairItemCard({
    id: 'movie-1',
    title: '逃出布迪秀',
    media_type: 'movie',
    status: 'ready',
    source_path: '/video/downloads/电影/Buddy.2026/Buddy.2026.mkv',
    file_basename: 'Buddy.2026.mkv',
    file_size: 15219389233,
    latest_history_id: 110203,
    main_block_reason: '已核实电影《逃出布迪秀》（无季集参数），源稳定可读，待预览并整理',
  });
  assert.ok(readyHtml.includes('executeSingleRepair(\'movie-1\')'), 'ready 卡片应包含整理按钮');
  assert.ok(readyHtml.includes('previewSingleRepair(\'movie-1\')'), 'ready 卡片应包含预览按钮');
  assert.ok(readyHtml.includes('recheckSingleRepair(\'movie-1\')'), 'ready 卡片应包含重新核实按钮');
  assert.ok(readyHtml.includes('修改参数'), 'ready 卡片参数按钮应展示修改参数');
  assert.ok(!readyHtml.includes('protectRepairItemWithConfirm'), '卡片行尾严禁直接放一键搁置按钮');

  // needs_confirmation 卡片突出「补充选择」与「重新核实」
  const needHtml = ctx.renderTransferRepairItemCard({
    id: 'tv-1',
    title: '测试剧',
    media_type: 'tv',
    status: 'needs_confirmation',
    source_path: '/video/downloads/Show.E01.mkv',
    file_basename: 'Show.E01.mkv',
  });
  assert.ok(needHtml.includes('补充选择'));
  assert.ok(needHtml.includes('recheckSingleRepair(\'tv-1\')'));

  // 2. 电影打开参数修改弹窗：自动隐藏并禁用全部季集/特辑/复用作用域字段，显示电影提示，季号不强填 1
  pkgRadio.checked = true;
  thisRunRadio.checked = false;
  await ctx.openRepairChoiceModal('movie-1');
  assert.equal(openedModal, 'repairChoiceModal');
  assert.equal(getElementById('repairChoiceSeason').value, '');
  assert.equal(getElementById('repairChoiceSeason').disabled, true);
  assert.equal(getElementById('repairChoiceEpisodes').disabled, true);
  assert.ok(getElementById('repairChoiceSeasonField').classList.contains('hidden'));
  assert.ok(getElementById('repairChoiceOffsetField').classList.contains('hidden'));
  assert.ok(getElementById('repairChoiceTvDetailRow').classList.contains('hidden'));
  assert.ok(getElementById('repairChoiceSpecialField').classList.contains('hidden'));
  assert.ok(getElementById('repairChoiceScopeField').classList.contains('hidden'));
  assert.ok(!getElementById('repairChoiceMovieHint').classList.contains('hidden'));
  assert.equal(thisRunRadio.checked, true);

  // 提交电影参数时不携带季集和规则复用
  await ctx.submitRepairChoice(false);
  const planReq = apiCalls.find(c => c.url.endsWith('/plan'));
  assert.ok(planReq);
  assert.equal(planReq.body.media_type, 'movie');
  assert.equal(planReq.body.season_number, null);
  assert.deepEqual(planReq.body.episode_numbers, []);
  assert.equal(planReq.body.remember_scope, 'this_run');

  // 切回 tv 类型后恢复全部季集字段与启用态
  ctx.syncRepairChoiceFormByMediaType('tv');
  assert.equal(getElementById('repairChoiceSeason').disabled, false);
  assert.ok(!getElementById('repairChoiceSeasonField').classList.contains('hidden'));
  assert.ok(getElementById('repairChoiceMovieHint').classList.contains('hidden'));

  // 3. 卡片「预览」命中已落盘自动结案时弹 success Toast 并刷新
  await ctx.previewSingleRepair('movie-1');
  assert.ok(toasts.some(t => t.type === 'success' && t.msg.includes('已核实结案')));

  // 4. 详情弹窗优先展示 expected_target_path 并展示搁置按钮；确认后调用 /protect
  await ctx.openRepairDetailModal('movie-1');
  assert.ok(getElementById('repairDetailBody').innerHTML.includes('逃出布迪秀 (2026).mkv'));
  assert.ok(!getElementById('repairDetailProtectBtn').classList.contains('hidden'));
  await ctx.protectRepairFromDetail();
  assert.ok(apiCalls.some(c => c.url === '/api/moviepilot/transfer-repair/items/movie-1/protect'));
  assert.equal(closedModal, 'repairDetailModal');
  assert.ok(reloadCount >= 3);

  console.log('v2.6.24 电影参数弹窗动态显隐、卡片预览/核实与防误触搁置契约通过');
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
