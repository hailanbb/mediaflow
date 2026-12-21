const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const htmlPath = path.resolve(__dirname, '..', 'frontend', 'index.html');
const html = fs.readFileSync(htmlPath, 'utf8');

// 1. 静态 DOM 检查：差异核对面板与“仅核对差异”按钮
assert(html.includes('id="cleanPreviewDiffPanel"'), '缺少差异诊断展示容器 cleanPreviewDiffPanel');
assert(html.includes('id="cleanPreviewCheckBtn"'), '缺少只读“仅核对差异”按钮 cleanPreviewCheckBtn');
assert(html.includes('onclick="checkCleanPlanDiffFromPreview()"'), '缺少仅核对差异点击处理');

// 2. 提取前端清理预览、差异核对、关闭与提交函数
const scriptBlocks = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/gi)].map(m => m[1]);
const mainScript = scriptBlocks.find(s => s.includes('function renderCleanSeasonPreview('));
assert(mainScript, '未找到主脚本块');

const sliceMatch = mainScript.match(
  /let cleanPreviewSequence = 0;[\s\S]*?async function reopenCleanPreviewAfterDiff\([\s\S]*?\n    \}/
);
assert(sliceMatch, '未提取到 v2.6.43 清理预览与差异核对函数段');

const confirmMatch = mainScript.match(/async function confirmCleanFromPreview\([\s\S]*?\n    \}/);
assert(confirmMatch, '未提取到 confirmCleanFromPreview');

const closeMatch = mainScript.match(/function closeModal\([\s\S]*?\n    \}/);
assert(closeMatch, '未提取到 closeModal');

const elements = {};
function makeEl(id) {
  if (!elements[id]) {
    const classes = new Set();
    elements[id] = {
      id,
      textContent: '',
      innerHTML: '',
      disabled: false,
      checked: false,
      attrs: {},
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
    };
  }
  return elements[id];
}

const pendingTimers = new Map();
let nextTimerId = 1;
const clearedTimerIds = [];
const apiCalls = [];
let apiHandler = null;
const pipelineLogs = [];

const sandbox = {
  console,
  setTimeout: (fn, delay) => {
    const id = nextTimerId++;
    pendingTimers.set(id, { fn, delay });
    return id;
  },
  clearTimeout: (id) => {
    clearedTimerIds.push(id);
    pendingTimers.delete(id);
  },
  currentTaskId: 'task-s02',
  taskList: [{ id: 'task-s02', _seasonsLoaded: true }],
  document: { getElementById: (id) => makeEl(id) },
  escapeHtml: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
  escapeJsAttr: (s) => String(s ?? '').replace(/'/g, "\\'"),
  findShowDisplayName: (id) => `剧季-${id}`,
  renderCd2DirJumpBtn: (p, lbl) => `<a data-cd2-dir="${p}">${lbl}</a>`,
  getNowTimestamp: () => '17:41:55',
  openModal: () => {},
  loadTasks: async () => {},
  selectTask: async () => {},
  alert: (msg) => { sandbox._lastAlert = msg; },
  api: async (url, opts) => {
    const body = JSON.parse(opts.body || '{}');
    apiCalls.push({ url, body });
    return apiHandler(url, body);
  },
  runBatchPipeline: async (options) => {
    pipelineLogs.length = 0;
    for (const item of options.items) {
      await options.processItem(item, 0, options.items.length, (msg) => pipelineLogs.push(msg), undefined);
    }
  },
};

vm.createContext(sandbox);
vm.runInContext(sliceMatch[0] + '\n' + confirmMatch[0] + '\n' + closeMatch[0], sandbox);

function makeS02Preview(overrides = {}) {
  return {
    season_record_id: 'rec-s02',
    show_name: '小镇杀机',
    season_number: 2,
    can_clean: true,
    plan_id: 'plan-s02-v1',
    strategy: 'consistency_first',
    total_episodes: 10,
    recognized_count: 10,
    duplicate_group_count: 6,
    to_delete_video_count: 6,
    to_delete_companion_count: 0,
    source_path: '/115/Library_incs/nas/电视剧/欧美剧集/小镇杀机/Season 2',
    archive_target_path: '/115/Library_incs/nas.finish/电视剧/欧美剧集/小镇杀机/Season 2',
    version_note: '保留正片普通版完整一致版本：1080p · WEB-DL · AVC · CHDWEB',
    to_keep: Array.from({ length: 10 }, (_, i) => ({ name: `Demo.S02E${String(i + 1).padStart(2, '0')}.mkv`, keep_reason: '一致保留' })),
    to_delete: [2, 3, 4, 5, 6, 10].map(e => ({ name: `Demo.S02E${String(e).padStart(2, '0')}(1).mkv`, reason: '冗余副本' })),
    decision_groups: [
      {
        group_id: 'ep:2|seg:none|kind:regular|ver:standard',
        episodes: [2],
        episode_label: '第 02 集',
        content_label: '正片·普通版',
        candidates: [
          { file_id: 'A2', file_id_short: 'A2', select_token: 'A2', name: 'Demo.S02E02.mkv', size: 1073741824, modified: '2026-12-21T11:30:00', selected_action: 'keep', recommended_keep: true, companions: [] },
          { file_id: 'B2', file_id_short: 'B2', select_token: 'B2', name: 'Demo.S02E02(1).mkv', size: 1073741824, modified: '2026-12-21T11:30:00', selected_action: 'delete', recommended_keep: false, companions: [] },
        ],
      },
      {
        group_id: 'ep:3|seg:none|kind:regular|ver:standard',
        episodes: [3],
        episode_label: '第 03 集',
        content_label: '正片·普通版',
        candidates: [
          { file_id: 'A3', file_id_short: 'A3', select_token: 'A3', name: 'Demo.S02E03.mkv', size: 1073741824, modified: '2026-12-21T11:30:00', selected_action: 'keep', recommended_keep: true, companions: [] },
          { file_id: 'B3', file_id_short: 'B3', select_token: 'B3', name: 'Demo.S02E03(1).mkv', size: 1073741824, modified: '2026-12-21T11:30:00', selected_action: 'delete', recommended_keep: false, companions: [] },
        ],
      },
    ],
    ...overrides,
  };
}

(async () => {
  // 测试 1：单季 S02 标题、视伴分计、按钮文案与源端/归档目标直达
  apiHandler = async () => ({ ok: true, previews: [makeS02Preview()] });
  await sandbox.openCleanPreview('rec-s02', '');
  assert.equal(elements['cleanPreviewTitle'].textContent, '《小镇杀机》S02 · 10 集已齐 · 6 集有多个版本');
  assert.equal(elements['cleanPreviewConfirmBtn'].textContent, '确认清理 S02 的副本');
  assert.equal(elements['cleanPreviewConfirmBtn'].disabled, false);
  assert.equal(elements['cleanPreviewCheckBtn'].disabled, false);
  const body1 = elements['cleanPreviewBody'].innerHTML;
  assert(body1.includes('6 个视频 · 0 个伴生'), '待删计数应区分视频与伴生');
  assert(body1.includes('源端') && body1.includes('归档目标') && body1.includes('复制源端路径'), '缺少源端/归档目标直达与复制路径入口');

  // 测试 2：多季混选按钮明确显示“确认清理所选 3 个剧季”且另列同步状态
  apiHandler = async () => ({
    ok: true,
    previews: [
      makeS02Preview({ season_record_id: 'r1', season_number: 1, plan_id: 'p1' }),
      makeS02Preview({ season_record_id: 'r2', season_number: 2, plan_id: 'p2' }),
      makeS02Preview({ season_record_id: 'r3', season_number: 3, plan_id: 'p3' }),
      makeS02Preview({ season_record_id: 'r4', season_number: 4, plan_id: '', can_clean: false, already_resolved_on_disk: true, to_delete: [], to_delete_video_count: 0 }),
    ],
  });
  await sandbox.openCleanPreview(['r1', 'r2', 'r3', 'r4']);
  assert.equal(elements['cleanPreviewConfirmBtn'].textContent, '确认清理所选 3 个剧季（另同步 1 季状态）');

  // 测试 3：快速勾选竞态防护 — 旧请求 A 在 220ms 防抖等待期间晚到，绝对不能重新激活提交按钮
  let resolveReqA;
  let resolveReqB;
  apiHandler = async (url, body) => {
    const ov = body.manual_keep_overrides && body.manual_keep_overrides['rec-s02'];
    if (ov && ov['ep:2|seg:none|kind:regular|ver:standard'] && ov['ep:2|seg:none|kind:regular|ver:standard'][0] === 'A2') {
      return new Promise(r => { resolveReqA = r; });
    }
    if (ov && ov['ep:2|seg:none|kind:regular|ver:standard'] && ov['ep:2|seg:none|kind:regular|ver:standard'][0] === 'B2') {
      return new Promise(r => { resolveReqB = r; });
    }
    return { ok: true, previews: [makeS02Preview()] };
  };
  await sandbox.openCleanPreview('rec-s02');
  // 改选 A（触发防抖并立即执行发出请求 A）
  sandbox.keepOnlyCleanCandidate('rec-s02', 'ep:2|seg:none|kind:regular|ver:standard', 'A2');
  assert.equal(elements['cleanPreviewConfirmBtn'].disabled, true, '勾选瞬间必须立即禁用提交');
  const timerA = [...pendingTimers.entries()][0];
  pendingTimers.delete(timerA[0]);
  const reqAPromise = timerA[1].fn(); // 发起请求 A，此时挂起

  // 用户在请求 A 未返回前立刻改选 B（处于 220ms 防抖等待期）
  sandbox.keepOnlyCleanCandidate('rec-s02', 'ep:2|seg:none|kind:regular|ver:standard', 'B2');
  assert.equal(elements['cleanPreviewConfirmBtn'].disabled, true);
  assert.equal(elements['cleanPreviewCheckBtn'].disabled, true);

  // 此时旧请求 A 晚到返回！必须被直接丢弃，按钮保持禁用
  resolveReqA({ ok: true, previews: [makeS02Preview({ plan_id: 'plan-stale-A' })] });
  await new Promise(r => setImmediate(r));
  assert.equal(elements['cleanPreviewConfirmBtn'].disabled, true, '晚到的旧响应 A 绝对不能重新启用提交按钮');

  // 防抖到期发出请求 B 并返回 -> 只有最后一次选择 B 生效
  const timerB = [...pendingTimers.entries()][0];
  pendingTimers.delete(timerB[0]);
  timerB[1].fn();
  resolveReqB({ ok: true, previews: [makeS02Preview({ plan_id: 'plan-latest-B' })] });
  await new Promise(r => setImmediate(r));
  assert.equal(elements['cleanPreviewConfirmBtn'].disabled, false);

  // 测试 4：关闭弹窗取消挂起的防抖计时器
  sandbox.keepOnlyCleanCandidate('rec-s02', 'ep:3|seg:none|kind:regular|ver:standard', 'B3');
  const pendingBeforeClose = [...pendingTimers.keys()];
  assert.equal(pendingBeforeClose.length, 1);
  sandbox.closeModal('cleanPreviewModal');
  assert(clearedTimerIds.includes(pendingBeforeClose[0]), '关闭弹窗必须取消挂起的防抖计时器');
  assert.equal(pendingTimers.size, 0);

  // 测试 5：只读“仅核对差异” + 选择性回填未变化组人工选择
  apiHandler = async (url, body) => {
    if (url === '/api/archive/clean-preview') {
      return { ok: true, previews: [makeS02Preview({ plan_id: 'plan-chk-1' })] };
    }
    if (url === '/api/archive/clean-check') {
      return {
        ok: false,
        outcome: 'skipped',
        stage: 'before_delete',
        reason_code: 'selection_flipped',
        show_name: '小镇杀机',
        season_number: 2,
        season_record_id: 'rec-s02',
        deleted_videos: 0,
        deleted_companions: 0,
        source_path: '/115/src/S02',
        archive_target_path: '/115/dst/S02',
        message: '小镇杀机 S02 E02 的同名序号变化导致去留翻转，本次未删除文件。',
        changes: [{
          episodes: [2],
          episode_label: 'E02',
          kind: 'video',
          object_label: 'A2',
          file_id_short: 'A2',
          confirmed_role: 'keep',
          recomputed_role: 'delete',
          confirmed_name: 'Demo.S02E02.mkv',
          current_name: 'Demo.S02E02(1).mkv',
          confirmed_size: 1073741824,
          current_size: 1073741824,
          confirmed_modified: '2026-12-21T11:30:00',
          current_modified: '2026-12-21T11:30:00',
          detail: '同名序号变化导致去留角色翻转',
        }],
      };
    }
    return { ok: true };
  };
  await sandbox.openCleanPreview('rec-s02');
  // 人工修改 E02 和 E03，随后对 E02 出现差异 -> 重新预览时仅回填未变化的 E03，不回填发生变化的 E02
  sandbox.keepOnlyCleanCandidate('rec-s02', 'ep:2|seg:none|kind:regular|ver:standard', 'B2');
  sandbox.keepOnlyCleanCandidate('rec-s02', 'ep:3|seg:none|kind:regular|ver:standard', 'B3');
  const tFlush = [...pendingTimers.entries()][0];
  pendingTimers.delete(tFlush[0]);
  tFlush[1].fn();
  await new Promise(r => setImmediate(r));

  await sandbox.checkCleanPlanDiffFromPreview();
  const diffHtml = elements['cleanPreviewDiffPanel'].innerHTML;
  assert(diffHtml.includes('本次未删除文件'), '零删除拦截应明确展示“本次未删除文件”');
  assert(diffHtml.includes('E02 · 1 项差异需要核对'), '应默认展开差异集 E02');
  assert(diffHtml.includes('刚才确认') && diffHtml.includes('当前复核'), '应展示前后对照');
  assert.equal(elements['cleanPreviewConfirmBtn'].disabled, true, '核对出差异后必须禁用旧计划提交');

  await sandbox.reopenCleanPreviewAfterDiff('rec-s02', true);
  const lastPreview = apiCalls.filter(c => c.url === '/api/archive/clean-preview').pop();
  assert(lastPreview.body.manual_keep_overrides['rec-s02']['ep:3|seg:none|kind:regular|ver:standard'], '未变化且具稳定 ID 的 E03 人工选择应回填');
  assert.equal(lastPreview.body.manual_keep_overrides['rec-s02']['ep:2|seg:none|kind:regular|ver:standard'], undefined, '发生差异的 E02 不得自动回填旧人工选择');

  // 测试 6：部分执行诚实回执（严禁显示“未删除”，必须展示“核对剩余文件”）
  apiHandler = async (url) => {
    if (url === '/api/archive/clean-preview') return { ok: true, previews: [makeS02Preview({ plan_id: 'plan-part' })] };
    return {
      ok: false,
      outcome: 'partial',
      stage: 'during_delete',
      show_name: '小镇杀机',
      season_number: 2,
      season_record_id: 'rec-s02',
      deleted_videos: 2,
      deleted_companions: 1,
      target_missing_count: 1,
      failed_count: 1,
      remaining_count: 3,
      message: '部分执行，仍需核对。已确认删除 2 个视频、1 个伴生文件，1 项已不在目录中，1 项失败，3 项未开始',
      warnings: ['并发写入停止'],
    };
  };
  await sandbox.openCleanPreview('rec-s02');
  await sandbox.confirmCleanFromPreview();
  const joinedLogs = pipelineLogs.join('\n');
  assert(joinedLogs.includes('部分执行，仍需核对剩余文件'), '部分执行应展示明确标题');
  assert(joinedLogs.includes('已确认删除：2 视频 / 1 伴生'), '部分执行应展示已确认删除统计');
  assert(joinedLogs.includes('未开始：3'), '部分执行应展示未开始数量');
  assert(joinedLogs.includes('核对剩余文件'), '部分执行应提供“核对剩余文件”入口');
  assert(!joinedLogs.includes('本次未删除文件'), '部分执行严禁描述成“未删除”');

  // 测试 7：身份未核实预览（缺 ID）-> 零删除保护横幅 + 禁用提交
  apiHandler = async () => ({
    ok: true,
    previews: [makeS02Preview({
      can_clean: false,
      plan_id: '',
      identity_unverified: true,
      reason_code: 'identity_unverified',
      reason: 'E02 有 2 份同名视频缺少稳定文件 ID，禁止自动删除',
      identity_issues: [{ episode_label: 'E02', reason: 'E02 有 2 份同名视频缺少稳定文件 ID', missing_fields: ['id'] }],
      to_delete: [],
      to_delete_video_count: 0,
    })],
  });
  await sandbox.openCleanPreview('rec-s02');
  assert.equal(elements['cleanPreviewConfirmBtn'].disabled, true, '身份未核实必须禁用提交');
  assert.equal(elements['cleanPreviewCheckBtn'].disabled, true, '身份未核实无可执行计划时禁用核对');
  assert(elements['cleanPreviewBody'].innerHTML.includes('对象身份未核实 · 已禁止自动删除'), '应展示零删除身份保护横幅');

  console.log('✅ v2.6.43 前端待复核清理竞态防护、只读差异核对与诚实部分回执验收全部通过！');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
