// v2.6.47 整剧异常工单工作台、只读重查、版本并发保护与开放 Key 工单策略前端验收。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 静态 DOM 契约校验（含原生 <dialog> 与策略弹窗）
for (const reqId of [
  'pendingIssueScopeFilter',
  'pendingIssueZoneFilter',
  'issueDecisionRemaining',
  'openKeyIssuePolicyDialog',
  'openKeyPolicyMode',
  'openKeyPolicyPrefixes',
  'openKeyPolicyZoneSource',
  'openKeyPolicyZoneArchive',
]) {
  assert(html.includes(`id="${reqId}"`), `缺少必需 DOM 元素: ${reqId}`);
}

function makeNode(id) {
  const classes = new Set();
  return {
    id,
    innerHTML: '',
    textContent: '',
    value: '',
    checked: false,
    disabled: false,
    open: false,
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, f) { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
    },
    setAttribute() {},
    removeAttribute() {},
    showModal() { this.open = true; },
    close() { this.open = false; },
  };
}

// ── 第一部分：整剧工单工作台（分季展示、重查、双端路径、409 草稿保留）──
const nodes = new Map();
const document = {
  getElementById(id) {
    assert(html.includes(`id="${id}"`), '缺少元素 ' + id);
    if (!nodes.has(id)) nodes.set(id, makeNode(id));
    return nodes.get(id);
  },
};
const el = id => document.getElementById(id);

const showTreeItem = {
  issue_id: 'iss_st_001',
  external_issue_id: 'cd2s-001',
  requested_scope: 'show_tree',
  state_version: 3,
  storage_zone: 'archive_root',
  show_path: '/arc/TV/示例剧 (2025) [tmdbid=301]',
  season_path: '',
  season_number: null,
  updated_at: '2026-12-29T02:30:00Z',
  symptom: { summary: '<img onerror=x>S02 缺 E02', episodes: [] },
  diagnosis: ['存在集号断档或已播缺集'],
  show_tree_summary: {
    mode: 'show_tree_compat',
    rules_version: 'emby-v1.2',
    read_only: true,
    remaining_text: '已核查剧根和 2/2 季。待处理：存在集号断档（1 项）；单集缺少同名 .nfo（1 项）。',
    finding_counts: { total: 2, open: 2, resolved: 0 },
    coverage: { seasons_checked: 2, seasons_discovered: 2, aux_dirs_checked: 1, illegal_dirs_checked: 0, uncovered_branches: [] },
    linked_source_path: '',
    linked_archive_path: '/arc/TV/示例剧 (2025) [tmdbid=301]',
    action_receipts: [],
    has_unverified_write: false,
    last_inspected_at: '2026-12-29T02:29:59Z',
    recommended_next_action: 'recheck',
    season_groups: [
      {
        relative_path: 'Season 1',
        target_path: '/arc/TV/示例剧 (2025) [tmdbid=301]/Season 1',
        season_number: 1,
        season_label: '第 1 季 (S01)',
        status: 'issues_found',
        missing_episodes: [],
        duplicate_episodes: [],
        missing_nfos: ['Show.S01E09.nfo'],
        findings: [{ rule_code: 'R-20', detail: '视频缺少同名 NFO', object_key: 'Season 1/Show.S01E09.mkv' }],
      },
      {
        relative_path: 'Season 2',
        target_path: '/arc/TV/示例剧 (2025) [tmdbid=301]/Season 2',
        season_number: 2,
        season_label: '第 2 季 (S02)',
        status: 'issues_found',
        missing_episodes: [2],
        duplicate_episodes: [],
        missing_nfos: [],
        findings: [{ rule_code: 'R-27', detail: '正片集号断档，缺少第 [2] 集', object_key: 'Season 2/continuity' }],
      },
    ],
  },
};

let apiCalls = [];
let handle;
let statusNotices = [];
const context = vm.createContext({
  document,
  api(url, options) { apiCalls.push([url, options]); return handle(url, options); },
  renderCd2DirJumpBtn: (p, label) => p ? `[CD2:${label || '打开'}]` : '',
  escapeHtml: str => String(str).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
  setSysCfgGlobalStatus(msg, tone) { statusNotices.push([msg, tone]); },
  loadSystemApiStatus() {},
});
const start = html.indexOf('const issueDesk =');
const end = html.indexOf('// ── 15.4', start);
assert(start > 0 && end > start);
vm.runInContext(html.slice(start, end), context);

// ── 第二部分：开放 API Key 整剧策略弹窗 ──
const keyNodes = new Map();
const keyDoc = {
  getElementById(id) {
    assert(html.includes(`id="${id}"`), '缺少策略元素 ' + id);
    if (!keyNodes.has(id)) keyNodes.set(id, makeNode(id));
    return keyNodes.get(id);
  },
};
const keyApiCalls = [];
const keyCtx = vm.createContext({
  document: keyDoc,
  _sysCfgState: {
    openKeysData: {
      version: 'rev_2647',
      keys: [{
        key_id: 'mfk_cd2s',
        name: 'cd2spect',
        scopes: ['issue:submit'],
        issue_policy: { mode: 'legacy', allowed_prefixes: [], allowed_zones: ['source_root', 'archive_root'], rules_version: 'emby-v1.2' },
      }],
    },
  },
  api: async (url, opts) => { keyApiCalls.push([url, opts]); return { ok: true }; },
  setSysCfgGlobalStatus() {},
  loadSystemOpenKeys: async () => {},
});
const polStart = html.indexOf('function openEditOpenKeyIssuePolicyDialog(');
const polEnd = html.indexOf('function openDeleteOpenKeyDialog(', polStart);
assert(polStart > 0 && polEnd > polStart);
vm.runInContext(html.slice(polStart, polEnd), keyCtx);

(async () => {
  // 1. 筛选参数传递与整剧卡片渲染
  el('pendingIssueScopeFilter').value = 'show_tree';
  el('pendingIssueZoneFilter').value = 'archive_root';
  handle = async () => ({ total: 1, items: [showTreeItem] });
  await context.loadPendingIssues(1);
  assert.equal(apiCalls[0][0], '/api/tasks/external-issues/pending?page=1&page_size=10&scope=show_tree&storage_zone=archive_root');
  const cards = el('pendingIssueList').innerHTML;
  assert(cards.includes('整剧兼容') && cards.includes('只读核查'));
  assert(cards.includes('第 1 季 (S01)') && cards.includes('第 2 季 (S02)'));
  assert(cards.includes('Show.S01E09.nfo') && cards.includes('缺集：2'));
  assert(cards.includes('源端：未关联'), '无关联源端不得猜测链接');
  assert(cards.includes('[CD2:归档目标]'));
  assert(cards.includes('&lt;img onerror=x&gt;') && !cards.includes('<img onerror=x>'));
  assert(cards.includes('重新核查'));

  // 2. 点击「重新核查」走只读 POST /recheck
  apiCalls = [];
  handle = async (url, opts) => {
    if (opts?.method === 'POST') return { ok: true, issue: { status: 'resolved' } };
    return { total: 0, items: [] };
  };
  await context.recheckPendingIssue(0);
  assert.equal(apiCalls[0][0], '/api/tasks/external-issues/iss_st_001/recheck');
  assert.equal(apiCalls[0][1].method, 'POST');
  assert(statusNotices.at(-1)[0].includes('未修改媒体文件'));

  // 3. 登记结论展示剩余未处理项、附带 expected_version、409 时保留草稿
  handle = async () => ({ total: 1, items: [showTreeItem] });
  await context.loadPendingIssues(1);
  context.openIssueDecision(0);
  assert(el('issueDecisionRemaining').textContent.includes('2 项'));
  el('issueDecisionChoice').value = 'resolved';
  el('issueDecisionSummary').value = '已补齐 S02E02 及单集 NFO';
  apiCalls = [];
  handle = async () => { throw new Error('版本已变化 (409)'); };
  await context.submitIssueDecision({ preventDefault() {} });
  assert(el('issueDecisionDialog').open, '409 时保留弹窗');
  assert.equal(el('issueDecisionSummary').value, '已补齐 S02E02 及单集 NFO', '409 时保留草稿');
  assert.deepEqual(JSON.parse(apiCalls[0][1].body), {
    decision: 'resolved',
    summary: '已补齐 S02E02 及单集 NFO',
    expected_version: 3,
  });

  // 4. 开放 API Key 工单策略弹窗：无前缀拦截 -> 填前缀后 PATCH 成功
  keyCtx.openEditOpenKeyIssuePolicyDialog('mfk_cd2s');
  assert(keyDoc.getElementById('openKeyIssuePolicyDialog').open);
  assert(keyDoc.getElementById('openKeyPolicyScopeFields').classList.contains('hidden'));
  keyDoc.getElementById('openKeyPolicyMode').value = 'show_tree_compat';
  keyCtx.onOpenKeyPolicyModeChange();
  assert(!keyDoc.getElementById('openKeyPolicyScopeFields').classList.contains('hidden'));
  await keyCtx.submitOpenKeyIssuePolicyForm({ preventDefault() {} });
  assert.equal(keyApiCalls.length, 0, '缺少前缀不得提交');
  keyDoc.getElementById('openKeyPolicyPrefixes').value = '/src/TV\n/arc/TV';
  await keyCtx.submitOpenKeyIssuePolicyForm({ preventDefault() {} });
  assert.equal(keyApiCalls.length, 1);
  assert.equal(keyApiCalls[0][0], '/api/system/settings/open-keys/mfk_cd2s/issue-policy');
  const sent = JSON.parse(keyApiCalls[0][1].body);
  assert.equal(sent.issue_policy.mode, 'show_tree_compat');
  assert.deepEqual(sent.issue_policy.allowed_prefixes, ['/src/TV', '/arc/TV']);
  assert.equal(sent.issue_policy.allow_archive_scrape, false);
  assert.equal(sent.expected_version, 'rev_2647');

  console.log('PASS: v2.6.47 整剧工单工作台、只读重查、乐观并发与开放 Key 工单策略前端验收全部通过');
})().catch(err => { console.error(err); process.exitCode = 1; });
