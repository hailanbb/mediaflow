// v2.6.46 系统配置 → 接口状态 → 工单核处。使用独立内存 DOM 与模拟接口。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');
const nodes = new Map();
const document = {
  getElementById(id) {
    assert(html.includes(`id="${id}"`), '缺少元素 ' + id);
    if (!nodes.has(id)) nodes.set(id, {
      innerHTML: '', textContent: '', value: '', open: false,
      setAttribute() {}, removeAttribute() {},
      showModal() { this.open = true; }, close() { this.open = false; },
    });
    return nodes.get(id);
  },
};
const el = id => document.getElementById(id);
const item = {
  issue_id: 'iss_001', storage_zone: 'archive_root', season_number: 0,
  season_path: '/剧集/A/Season 0', diagnosis: ['副本待查'],
  symptom: { summary: '<script>未核实</script>', episodes: [2, 3] },
};
let apiCalls = [];
let handle;
const context = vm.createContext({
  document,
  api(url, options) { apiCalls.push([url, options]); return handle(url, options); },
  renderCd2DirJumpBtn: p => p ? '直达' : '',
  escapeHtml: str => String(str).replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
  setSysCfgGlobalStatus() {}, loadSystemApiStatus() {},
});
const start = html.indexOf('const issueDesk =');
const end = html.indexOf('// ── 15.4', start);
assert(start > 0 && end > start);
vm.runInContext(html.slice(start, end), context);

(async () => {
  let resolveSlow;
  handle = () => new Promise(done => { resolveSlow = done; });
  const stale = context.loadPendingIssues(1);
  handle = async () => ({ total: 15, items: [item] });
  await context.loadPendingIssues(2);
  resolveSlow({ total: 0, items: [] });
  await stale;
  const cards = el('pendingIssueList').innerHTML;
  assert(cards.includes('归档库') && cards.includes('S00') && cards.includes('直达'));
  assert(cards.includes('&lt;script&gt;') && !cards.includes('<script>'));
  assert(el('pendingIssueStatus').textContent.includes('2 / 2'));
  assert(cards.includes('上一页'));
  context.openIssueDecision(0);
  const dialog = el('issueDecisionDialog');
  const event = { preventDefault() {} };
  const submit = () => context.submitIssueDecision(event);
  const choice = el('issueDecisionChoice');
  const summary = el('issueDecisionSummary');
  assert(dialog.open && !choice.value && !summary.value);
  context.cancelIssueDecision();
  assert(!dialog.open);
  context.openIssueDecision(0);
  apiCalls = [];
  choice.value = 'rejected';
  summary.value = '   ';
  await submit();
  assert.equal(apiCalls.length, 0);
  summary.value = '目录与记录不匹配';
  handle = async () => { throw Error('工单已结案'); };
  await submit();
  assert(dialog.open && el('issueDecisionError').textContent.includes('工单已结案'));
  assert.equal(summary.value, '目录与记录不匹配');
  assert(!el('issueDecisionSubmit').disabled);
  apiCalls = [];
  handle = async (url, opts) => opts ? { ok: true } : { items: [], total: 0 };
  await Promise.all([submit(), submit()]);
  const posts = apiCalls.filter(([, opts]) => opts?.method === 'POST');
  assert.equal(posts.length, 1);
  assert.equal(posts[0][0], '/api/tasks/external-issues/iss_001/close');
  assert.deepEqual(JSON.parse(posts[0][1].body), { decision: 'rejected', summary: summary.value });
  assert(!dialog.open && el('pendingIssueStatus').textContent.includes('暂无'));
  assert.equal(apiCalls.at(-1)[0], '/api/tasks/external-issues/pending?page=1&page_size=10');
  console.log('PASS: 工单核处分页、过期响应、文本转义、说明校验、重复提交和并发冲突');
})().catch(err => { console.error(err); process.exitCode = 1; });
