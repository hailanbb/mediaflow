const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const htmlPath = path.resolve(__dirname, '..', 'frontend', 'index.html');
const html = fs.readFileSync(htmlPath, 'utf8');

// 1. 静态 DOM 与无障碍语义检查（forms & accessibility）
assert(html.includes('id="cleanPreviewStrategyBar"'), '缺少策略切换 fieldset 容器');
assert(html.includes('name="cleanPreviewStrategy"'), '缺少策略切换 radio 组');
assert(html.includes('id="cleanStrategyConsistency"'), '缺少 consistency_first 单选框');
assert(html.includes('id="cleanStrategyQuality"'), '缺少 quality_first 单选框');
assert(html.includes('id="cleanPreviewStatusLive" role="status" aria-live="polite"'), '缺少清理预览 live status 播报区');
assert(html.includes('<dialog id="overflowSpecialDialog" closedby="any" aria-labelledby="overflowSpecialTitle"'), '缺少原生 overflowSpecialDialog');
assert(html.includes("refreshModifiedSeason('${escapeJsAttr(item.id)}', this)"), '待复核清理卡片缺少重新核查目录按钮');
assert(html.includes('重新核查本季目录'), '详情弹窗缺少重新核查本季目录按钮');

// 2. 提取前端清理预览与手工干预函数并在沙箱中验证交互行为
const scriptBlocks = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/gi)].map(m => m[1]);
const mainScript = scriptBlocks.find(s => s.includes('function renderCleanSeasonPreview('));
assert(mainScript, '未找到主脚本块');

const fnSliceMatch = mainScript.match(/let cleanPreviewSequence = 0;[\s\S]*?async function openCleanPreview\([\s\S]*?\n    \}/);
assert(fnSliceMatch, '未提取到清理预览函数段');

const confirmMatch = mainScript.match(/async function confirmCleanFromPreview\([\s\S]*?\n    \}/);
assert(confirmMatch, '未提取到 confirmCleanFromPreview');

const apiCalls = [];
const elements = {};
function makeEl(id) {
  if (!elements[id]) {
    elements[id] = {
      id,
      textContent: '',
      innerHTML: '',
      disabled: false,
      checked: false,
      attrs: {},
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
    };
  }
  return elements[id];
}

const sandbox = {
  console,
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  currentTaskId: 'task-1',
  taskList: [{ id: 'task-1', _seasonsLoaded: true }],
  document: { getElementById: (id) => makeEl(id) },
  escapeHtml: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
  escapeJsAttr: (s) => String(s ?? '').replace(/'/g, "\\'"),
  findShowDisplayName: (id) => `Show-${id}`,
  openModal: () => {},
  closeModal: () => {},
  loadTasks: async () => {},
  selectTask: async () => {},
  alert: (msg) => { sandbox._lastAlert = msg; },
  api: async (url, opts) => {
    apiCalls.push({ url, body: JSON.parse(opts.body || '{}') });
    if (url === '/api/archive/clean-preview') {
      const b = JSON.parse(opts.body || '{}');
      if (b.season_record_ids.includes('rec-resolved')) {
        return {
          ok: true,
          previews: [{
            season_record_id: 'rec-resolved',
            show_name: '已手清剧集',
            season_number: 1,
            can_clean: false,
            already_resolved_on_disk: true,
            resolved_summary: '网盘实盘已无可清理的重复副本，无需删除文件。',
            version_note: '全剧已就绪，无需清理任何文件',
            to_keep: [{ name: 'Show.S01E01.mkv', keep_reason: '优选保留' }],
            to_delete: [],
            decision_groups: [],
          }],
        };
      }
      const isOverride = Boolean(b.manual_keep_overrides && b.manual_keep_overrides['rec-1']);
      return {
        ok: true,
        previews: [{
          season_record_id: 'rec-1',
          show_name: '无职转生',
          season_number: 1,
          can_clean: true,
          plan_id: isOverride ? 'plan_manual_2' : (b.strategy === 'quality_first' ? 'plan_qual_1' : 'plan_cons_1'),
          strategy: b.strategy || 'consistency_first',
          season_consensus_summary: '本季基准：1080p · BDRip · HEVC（其余 23 集一致）',
          version_note: '保留正片普通版完整一致版本',
          reclaimable_bytes: 1205978032,
          to_keep: [
            { name: '无职转生 - S01E05 - BDRIP.mkv', keep_reason: '与本季完整版本一致' },
            { name: '无职转生 - S01E24 - BDRIP.mkv', keep_reason: '超范围集号，默认保留（另行处置）', is_out_of_range: true },
          ],
          to_delete: [{ name: '无职转生 - S01E05 - ADWeb.mkv', reason: '零散不完整残卷版本' }],
          decision_groups: [{
            group_id: 'ep:5|seg:none|kind:regular|ver:standard',
            episode_label: '第 05 集',
            content_label: '正片·普通版',
            is_manual_override: isOverride,
            candidates: [
              { file_id: 'bd_5', select_token: 'bd_5', name: '无职转生 - S01E05 - BDRIP.mkv', size: 1395687400, profile_summary: '1080p · BDRip · HEVC', matches_season_consensus: true, consensus_match_count: 23, recommended_keep: true, selected_action: isOverride ? 'delete' : 'keep', companions: ['bd.nfo', 'bd.jpg'] },
              { file_id: 'ad_5', select_token: 'ad_5', name: '无职转生 - S01E05 - ADWeb.mkv', size: 1205978032, profile_summary: '1080p · WEB-DL · AVC · ADWeb', matches_season_consensus: false, consensus_match_count: 0, recommended_keep: false, selected_action: isOverride ? 'keep' : 'delete', companions: ['ad.nfo', 'ad.jpg'] },
            ],
          }],
        }],
      };
    }
    if (url.endsWith('/refresh-modified')) {
      return { ok: true, message: '已刷新外部修改范围：成功更新 1 季' };
    }
    return { ok: true };
  },
};

vm.createContext(sandbox);
vm.runInContext(fnSliceMatch[0] + '\n' + confirmMatch[0], sandbox);

(async () => {
  // 测试 1：打开预览 -> 渲染一致性基准、decision_groups、超范围保留项标注
  await sandbox.openCleanPreview('rec-1', '副本清理预览');
  const bodyHtml = elements['cleanPreviewBody'].innerHTML;
  assert(bodyHtml.includes('本季基准：1080p · BDRip · HEVC'), '未渲染本季基准摘要');
  assert(bodyHtml.includes('data-decision-group="ep:5|seg:none|kind:regular|ver:standard"'), '未渲染可交互决策组');
  assert(bodyHtml.includes('只保留此版'), '未渲染只保留此版快捷按钮');
  assert(bodyHtml.includes('超范围，另行处置'), '未渲染超范围保留项标注');
  assert.strictEqual(elements['cleanPreviewConfirmBtn'].disabled, false);

  // 测试 2：一键切换为只保留 ADWeb -> 触发带 manual_keep_overrides 的二次预览并更新 plan_id
  sandbox.keepOnlyCleanCandidate('rec-1', 'ep:5|seg:none|kind:regular|ver:standard', 'ad_5');
  await new Promise(r => setTimeout(r, 10));
  const lastPreviewReq = apiCalls.filter(c => c.url === '/api/archive/clean-preview').pop();
  assert.deepStrictEqual(lastPreviewReq.body.manual_keep_overrides['rec-1']['ep:5|seg:none|kind:regular|ver:standard'], ['ad_5']);
  assert(elements['cleanPreviewBody'].innerHTML.includes('已手工修改'), '手工修改后未标记已手工修改');

  // 测试 3：试图取消组内最后一个已勾选保留项 -> 拦截并恢复勾选
  const fakeBox = {
    checked: false,
    attrs: { 'data-cand-token': 'ad_5' },
    getAttribute(k) { return this.attrs[k]; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    closest: () => ({ querySelectorAll: () => [fakeBox] }),
  };
  sandbox.toggleCleanCandidateKeep('rec-1', 'ep:5|seg:none|kind:regular|ver:standard', 'ad_5', fakeBox);
  assert.strictEqual(fakeBox.checked, true, '必须拦截取消最后一个保留项');
  assert(elements['cleanPreviewStatusLive'].textContent.includes('至少保留 1 个有效视频'));

  // 测试 4：切换策略为 quality_first -> 清空手工覆盖并重算
  sandbox.onCleanStrategyChange('quality_first');
  await new Promise(r => setTimeout(r, 10));
  const qualReq = apiCalls.filter(c => c.url === '/api/archive/clean-preview').pop();
  assert.strictEqual(qualReq.body.strategy, 'quality_first');
  assert.strictEqual(qualReq.body.manual_keep_overrides, undefined);

  // 测试 5：外部手动处理后点清理预览 -> 按钮切换为「同步最新状态 (1 季)」且点击调用 refresh-modified
  await sandbox.openCleanPreview('rec-resolved', '已处理预览');
  assert.strictEqual(elements['cleanPreviewConfirmBtn'].disabled, false);
  assert.strictEqual(elements['cleanPreviewConfirmBtn'].textContent, '同步最新状态 (1 季)');
  await sandbox.confirmCleanFromPreview();
  const refreshCall = apiCalls.find(c => c.url === '/api/tasks/task-1/refresh-modified');
  assert(refreshCall, '未调用 refresh-modified 同步状态');
  assert.deepStrictEqual(refreshCall.body.record_ids, ['rec-resolved']);

  console.log('✅ v2.6.25 前端副本手工干预、策略切换与状态同步契约测试全部通过！');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
